from collections import Counter
from contextlib import nullcontext
from datetime import datetime, time

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from access.models import Doors, Interlock
from profile.models import BillingGroup, LegacyEmailDecision, Profile

from .mapping import BLOCKING_EMAIL_ISSUES, map_profile, resolve_emails
from .source import fetch_snapshot


User = get_user_model()


class LegacySyncError(RuntimeError):
    pass


def _new_report(dry_run):
    return {
        "dry_run": dry_run,
        "counts": Counter(),
        "issues": [],
        "changes": [],
    }


def _issue(report, code, **details):
    report["issues"].append({"code": code, **details})


def _change(report, code, **details):
    report["changes"].append({"code": code, **details})
    report["counts"][code] += 1


def _selected_phone(snapshot, member_id):
    rows = snapshot.phones.get(member_id, [])
    return rows[0]["PhoneNum"] if rows else None


def _selected_fob(report, snapshot, member_id):
    rows = snapshot.fobs.get(member_id, [])
    if len(rows) > 1:
        _issue(
            report,
            "multiple_fobs",
            legacy_member_id=member_id,
            fob_count=len(rows),
        )
        return None, False
    if not rows:
        return None, False
    value = rows[0]["FobScanID"]
    value = str(value).strip() if value is not None else ""
    if not value:
        _issue(report, "invalid_fob", legacy_member_id=member_id, reason="blank")
        return None, False
    return value, True


def _find_unlinked_user(email):
    matches = list(User.objects.filter(email__iexact=email).select_related("profile"))
    matches = [
        user
        for user in matches
        if hasattr(user, "profile") and user.profile.legacy_member_id is None
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise LegacySyncError(
            f"Multiple unlinked users have email {email!r}; resolve manually"
        )
    return None


def _backfill_identities(
    report,
    snapshot,
    selected_emails,
    dry_run,
    *,
    members_to_sync,
    report_unmatched=False,
):
    linked_profiles = {}
    linked_groups = {}
    profiles_by_legacy_id = {
        profile.legacy_member_id: profile
        for profile in Profile.objects.exclude(legacy_member_id=None)
    }
    for member in members_to_sync:
        member_id = member["MemberID"]
        if member_id in profiles_by_legacy_id:
            report["counts"]["already_linked_members"] += 1
            continue
        user = _find_unlinked_user(selected_emails[member_id])
        if user is None:
            if report_unmatched:
                report["counts"]["unmatched_member_identities"] += 1
            continue
        _change(
            report,
            "member_identity_linked",
            legacy_member_id=member_id,
            user_id=user.pk,
        )
        if not dry_run:
            user.profile.legacy_member_id = member_id
            user.profile.save(update_fields=["legacy_member_id"])
        else:
            user.profile.legacy_member_id = member_id
        profiles_by_legacy_id[member_id] = user.profile
        linked_profiles[member_id] = user.profile

    expected_group_names = {
        f"Household {house_id}": house_id for house_id in snapshot.households
    }
    for group in BillingGroup.objects.filter(legacy_house_id=None):
        house_id = expected_group_names.get(group.name)
        if house_id is None:
            continue
        if (
            BillingGroup.objects.filter(legacy_house_id=house_id)
            .exclude(pk=group.pk)
            .exists()
        ):
            _issue(
                report,
                "duplicate_legacy_house_id",
                legacy_house_id=house_id,
                billing_group_id=group.pk,
            )
            continue
        _change(
            report,
            "household_identity_linked",
            legacy_house_id=house_id,
            billing_group_id=group.pk,
        )
        if not dry_run:
            group.legacy_house_id = house_id
            group.save(update_fields=["legacy_house_id"])
        else:
            group.legacy_house_id = house_id
        linked_groups[house_id] = group
    return linked_profiles, linked_groups


def _profile_updates(profile, mapped_profile):
    return {
        field: value
        for field, value in mapped_profile.items()
        if getattr(profile, field) != value
    }


def _safe_existing_email_email(
    profile, source_email, source_candidates, source_synthetic
):
    user = profile.user
    source_email = source_email.lower()
    if source_synthetic and not user.email_is_synthetic:
        return user.email, user.email_is_synthetic, False
    if (
        not user.email_is_synthetic
        and user.email.lower() in source_candidates
        and user.email.lower() != source_email
    ):
        return user.email, user.email_is_synthetic, False
    return source_email, source_synthetic, user.email.lower() != source_email


def _reconcile_members(
    report,
    snapshot,
    selected_emails,
    source_candidates,
    synthetic_member_ids,
    dry_run,
    *,
    members_to_sync,
    sync_members=True,
    sync_fobs=True,
    linked_profiles=None,
    new_only=False,
):
    profiles = {
        profile.legacy_member_id: profile
        for profile in Profile.objects.exclude(legacy_member_id=None).select_related(
            "user"
        )
    }
    profiles.update(linked_profiles or {})
    users_by_email = {
        user.email.lower(): user
        for user in User.objects.exclude(email="").select_related("profile")
    }
    rfid_owners = {
        profile.rfid: profile
        for profile in Profile.objects.exclude(rfid=None).exclude(rfid="")
    }

    for member in members_to_sync:
        member_id = member["MemberID"]
        selected_email = selected_emails[member_id]
        source_synthetic = member_id in synthetic_member_ids
        member_with_phone = dict(member)
        member_with_phone["Phone"] = _selected_phone(snapshot, member_id)
        profile = profiles.get(member_id)
        if new_only and profile is not None:
            report["counts"]["member_skipped_existing"] += 1
            continue
        if new_only and not source_candidates.get(member_id):
            _issue(report, "new_member_missing_email", legacy_member_id=member_id)
            continue
        if sync_fobs:
            rfid, rfid_authoritative = _selected_fob(report, snapshot, member_id)
        else:
            rfid = getattr(profile, "rfid", None)
            rfid_authoritative = False
        if rfid and len(rfid) > Profile._meta.get_field("rfid").max_length:
            _issue(
                report,
                "rfid_too_long",
                legacy_member_id=member_id,
                length=len(rfid),
            )
            rfid = getattr(profile, "rfid", None)
            rfid_authoritative = False

        if profile is None:
            if not sync_members:
                _issue(
                    report,
                    "member_not_linked",
                    legacy_member_id=member_id,
                )
                continue
            unlinked = users_by_email.get(selected_email.lower())
            if (
                unlinked
                and hasattr(unlinked, "profile")
                and unlinked.profile.legacy_member_id is None
            ):
                profile = unlinked.profile
            elif unlinked:
                _issue(
                    report,
                    "email_owned_by_other_member",
                    legacy_member_id=member_id,
                    email=selected_email,
                    user_id=unlinked.pk,
                )
                continue

        if profile and not source_synthetic:
            final_email, final_synthetic, email_changed = _safe_existing_email_email(
                profile,
                selected_email,
                source_candidates.get(member_id, []),
                source_synthetic,
            )
        elif profile and source_synthetic:
            final_email = profile.user.email
            final_synthetic = profile.user.email_is_synthetic
            email_changed = False
            if not profile.user.email_is_synthetic:
                _issue(
                    report,
                    "synthetic_email_not_applied",
                    legacy_member_id=member_id,
                    reason="preserved_existing_real_email",
                )
        else:
            final_email = selected_email
            final_synthetic = source_synthetic
            email_changed = False

        rfid_owner = rfid_owners.get(rfid) if rfid else None
        if rfid_owner and profile and rfid_owner.pk != profile.pk:
            _issue(
                report,
                "rfid_owned_by_other_member",
                legacy_member_id=member_id,
                rfid=rfid,
                owner_profile_id=rfid_owner.pk,
            )
            rfid = getattr(profile, "rfid", None)
            rfid_authoritative = False
        elif rfid_owner and profile is None:
            _issue(
                report,
                "rfid_owned_by_other_member",
                legacy_member_id=member_id,
                rfid=rfid,
                owner_profile_id=rfid_owner.pk,
            )
            rfid = getattr(profile, "rfid", None)
            rfid_authoritative = False

        if sync_members:
            mapped = map_profile(member_with_phone, final_email, rfid)["profile"]
            if not rfid_authoritative and profile is not None:
                mapped["rfid"] = profile.rfid
        else:
            mapped = {
                "rfid": (rfid if rfid_authoritative else getattr(profile, "rfid", None))
            }
        if profile is None:
            _change(
                report,
                "member_created",
                legacy_member_id=member_id,
                synthetic_email=final_synthetic,
            )
            if dry_run:
                continue
            with transaction.atomic():
                user = User.objects.create_user(
                    email=final_email,
                    password=None,
                )
                user.set_unusable_password()
                user.email_verified = True
                user.email_is_synthetic = final_synthetic
                user.save(
                    update_fields=[
                        "password",
                        "email_verified",
                        "email_is_synthetic",
                    ]
                )
                profile = Profile.objects.create(
                    user=user,
                    legacy_member_id=member_id,
                    digital_id_token_expire=timezone.now(),
                    **mapped,
                )
                if member.get("InitialJoinDate"):
                    legacy_created = timezone.make_aware(
                        datetime.combine(
                            member["InitialJoinDate"],
                            time.min,
                        )
                    )
                    Profile.objects.filter(pk=profile.pk).update(created=legacy_created)
                if profile.state == "active":
                    profile.doors.set(Doors.objects.filter(all_members=True))
                    profile.interlocks.set(Interlock.objects.filter(all_members=True))
                    transaction.on_commit(profile.sync_access)
            profiles[member_id] = profile
            users_by_email[final_email.lower()] = user
            if rfid:
                rfid_owners[rfid] = profile
            continue

        user_updates = {}
        if sync_members and email_changed:
            existing = users_by_email.get(final_email.lower())
            if existing and existing.pk != profile.user_id:
                _issue(
                    report,
                    "email_owned_by_other_member",
                    legacy_member_id=member_id,
                    email=final_email,
                    user_id=existing.pk,
                )
            else:
                user_updates["email"] = final_email
        if (
            sync_members
            and profile.user.email_is_synthetic != final_synthetic
            and (not email_changed or "email" in user_updates)
        ):
            user_updates["email_is_synthetic"] = final_synthetic

        profile_updates = _profile_updates(profile, mapped)
        if profile.legacy_member_id is None:
            profile_updates["legacy_member_id"] = member_id

        if user_updates or profile_updates:
            _change(
                report,
                "member_updated",
                legacy_member_id=member_id,
                user_fields=sorted(user_updates),
                profile_fields=sorted(profile_updates),
            )
            if not dry_run:
                with transaction.atomic():
                    if user_updates:
                        for field, value in user_updates.items():
                            setattr(profile.user, field, value)
                        profile.user.save(update_fields=list(user_updates))
                    if profile_updates:
                        for field, value in profile_updates.items():
                            setattr(profile, field, value)
                        profile.save(update_fields=list(profile_updates))
                        if "rfid" in profile_updates or "state" in profile_updates:
                            transaction.on_commit(profile.sync_access)

        else:
            report["counts"]["member_unchanged"] += 1

        profiles[member_id] = profile
        if rfid:
            rfid_owners[rfid] = profile

    source_member_ids = {member["MemberID"] for member in snapshot.members}
    for profile in Profile.objects.exclude(legacy_member_id=None):
        if profile.legacy_member_id not in source_member_ids:
            _issue(
                report,
                "missing_from_source",
                legacy_member_id=profile.legacy_member_id,
                profile_id=profile.pk,
            )
    return profiles


def _legacy_group_name(house_id, member_ids, source_members, profiles):
    eligible = [
        (member_id, profiles[member_id])
        for member_id in member_ids
        if member_id in profiles
    ]
    active = [
        pair for pair in eligible if source_members[pair[0]]["MembersStatus"] == 6
    ]
    pool = active or eligible
    primary_member = min(pool, key=lambda pair: pair[0])[1] if pool else None
    if primary_member:
        last_name = primary_member.last_name.strip()
        if last_name:
            return f"{last_name} Household · {house_id}"
    return f"Household · {house_id}"


def _add_new_members_to_households(
    report, snapshot, profiles, dry_run, linked_groups=None
):
    """Assign newly created members without changing any existing assignment."""
    new_ids = {
        change["legacy_member_id"]
        for change in report["changes"]
        if change["code"] == "member_created"
    }
    source_members = {member["MemberID"]: member for member in snapshot.members}
    groups = {
        group.legacy_house_id: group
        for group in BillingGroup.objects.exclude(legacy_house_id=None)
    }
    groups.update(linked_groups or {})

    for member_id in sorted(new_ids):
        house_id = source_members[member_id]["HouseID"]
        if house_id is not None and house_id not in snapshot.households:
            _issue(report, "household_incomplete", legacy_house_id=house_id)

    for house_id, member_ids in snapshot.households.items():
        added = [member_id for member_id in member_ids if member_id in new_ids]
        group = groups.get(house_id)
        if not added or (group is None and len(member_ids) < 2):
            continue
        is_new_group = group is None
        if is_new_group:
            # Grouping existing members would change their records.
            if any(
                member_id in profiles and member_id not in new_ids
                for member_id in member_ids
            ):
                _issue(
                    report,
                    "household_needs_review",
                    legacy_house_id=house_id,
                    new_legacy_member_ids=added,
                )
                continue
            _change(
                report,
                "household_created",
                legacy_house_id=house_id,
                member_count=len(added),
            )
            if not dry_run:
                group = BillingGroup.objects.create(
                    name=_legacy_group_name(
                        house_id, member_ids, source_members, profiles
                    ),
                    legacy_house_id=house_id,
                )
        for member_id in added:
            _change(
                report,
                "household_member_added",
                legacy_member_id=member_id,
                old_legacy_house_id=None,
                new_legacy_house_id=house_id,
            )
            if not dry_run:
                profiles[member_id].billing_group = group
                profiles[member_id].save(update_fields=["billing_group"])
        if is_new_group:
            active = [
                member_id
                for member_id in added
                if source_members[member_id]["MembersStatus"] == 6
            ]
            primary_id = min(active or added)
            _change(
                report,
                "household_primary_changed",
                legacy_house_id=house_id,
                legacy_primary_member_id=primary_id,
            )
            if not dry_run:
                group.primary_member = profiles[primary_id]
                group.save(update_fields=["primary_member"])


@transaction.atomic
def _reconcile_households(report, snapshot, profiles, dry_run, linked_groups=None):
    source_members = {member["MemberID"]: member for member in snapshot.members}
    household_members = {
        house_id: set(member_ids)
        for house_id, member_ids in snapshot.households.items()
    }
    invalid_houses = {
        house_id
        for house_id, member_ids in snapshot.households.items()
        if any(
            member_id not in source_members
            or source_members[member_id]["HouseID"] != house_id
            for member_id in member_ids
        )
    }
    for member in snapshot.members:
        house_id = member["HouseID"]
        if house_id is not None and (
            house_id not in household_members
            or member["MemberID"] not in household_members[house_id]
        ):
            invalid_houses.add(house_id)
    for house_id in sorted(invalid_houses):
        _issue(report, "household_incomplete", legacy_house_id=house_id)

    multi_households = {
        house_id: member_ids
        for house_id, member_ids in snapshot.households.items()
        if len(member_ids) >= 2 and house_id not in invalid_houses
    }
    groups = {
        group.legacy_house_id: group
        for group in BillingGroup.objects.exclude(legacy_house_id=None)
    }
    groups.update(linked_groups or {})

    desired_group_by_profile = {}
    desired_house_by_profile = {}
    reported_missing = {
        issue.get("legacy_member_id")
        for issue in report["issues"]
        if issue["code"] == "missing_from_source"
    }
    for member_id, profile in profiles.items():
        if member_id not in source_members and member_id not in reported_missing:
            _issue(
                report,
                "missing_from_source",
                legacy_member_id=member_id,
                profile_id=profile.pk,
            )

    for house_id, member_ids in multi_households.items():
        resolved = [
            profiles[member_id] for member_id in member_ids if member_id in profiles
        ]
        group = groups.get(house_id)
        if group is None:
            _change(
                report,
                "household_created",
                legacy_house_id=house_id,
                member_count=len(resolved),
            )
            if dry_run:
                group = None
            else:
                group = BillingGroup.objects.create(
                    name=_legacy_group_name(
                        house_id, member_ids, source_members, profiles
                    ),
                    legacy_house_id=house_id,
                )
                groups[house_id] = group
        if len(resolved) < len(member_ids):
            _issue(
                report,
                "household_incomplete",
                legacy_house_id=house_id,
                resolved_members=len(resolved),
                source_members=len(member_ids),
            )
        if dry_run:
            for member_id in member_ids:
                if member_id not in profiles:
                    _change(
                        report,
                        "household_member_added",
                        legacy_member_id=member_id,
                        old_legacy_house_id=None,
                        new_legacy_house_id=house_id,
                    )
        for profile in resolved:
            desired_house_by_profile[profile.pk] = house_id
        if group:
            for profile in resolved:
                desired_group_by_profile[profile.pk] = group

    linked_profiles = list(profiles.values())
    primary_by_house = {}
    original_primaries = {
        house_id: group.primary_member_id for house_id, group in groups.items()
    }
    for house_id, member_ids in multi_households.items():
        eligible = [(member_id, source_members[member_id]) for member_id in member_ids]
        active = [pair for pair in eligible if pair[1]["MembersStatus"] == 6]
        pool = active or eligible
        primary_id = min(pool, key=lambda pair: pair[0])[0]
        primary_by_house[house_id] = profiles.get(primary_id)

    for house_id, group in groups.items():
        primary = group.primary_member
        if primary and (
            (
                primary.legacy_member_id is not None
                and primary.legacy_member_id not in source_members
            )
            or (
                primary.legacy_member_id in source_members
                and source_members[primary.legacy_member_id]["HouseID"]
                in invalid_houses
            )
            or (
                house_id in invalid_houses
                and (
                    primary.legacy_member_id not in source_members
                    or source_members[primary.legacy_member_id]["HouseID"]
                    in invalid_houses
                )
            )
            or (
                house_id in multi_households
                and primary_by_house[house_id] is None
                and primary.legacy_member_id in multi_households[house_id]
                and primary.billing_group_id == group.pk
            )
        ):
            primary_by_house[house_id] = primary

    owners = {
        group.primary_member_id: group
        for group in BillingGroup.objects.exclude(primary_member=None)
    }
    house_by_group_id = {group.pk: house_id for house_id, group in groups.items()}
    conflicted_profiles = set()
    conflicted_houses = set()
    for house_id, primary in list(primary_by_house.items()):
        owner = owners.get(primary.pk) if primary else None
        owner_house = house_by_group_id.get(owner.pk) if owner else None
        if (
            owner
            and owner.pk != getattr(groups.get(house_id), "pk", None)
            and (
                owner_house is None
                or getattr(primary_by_house.get(owner_house), "pk", None) == primary.pk
            )
        ):
            _issue(
                report,
                "household_primary_conflict",
                legacy_house_id=house_id,
                legacy_member_id=primary.legacy_member_id,
                billing_group_id=owner.pk,
            )
            conflicted_profiles.add(primary.pk)
            conflicted_houses.add(house_id)
            target = groups.get(house_id)
            current = target.primary_member if target else None
            primary_by_house[house_id] = (
                current
                if current
                and current.billing_group_id == target.pk
                and current.legacy_member_id in household_members[house_id]
                else None
            )

    if not dry_run:
        for house_id, group in groups.items():
            desired_primary = primary_by_house.get(house_id)
            if group.primary_member_id is not None and (
                desired_primary is None or group.primary_member_id != desired_primary.pk
            ):
                group.primary_member = None
                group.save(update_fields=["primary_member"])

    for profile in linked_profiles:
        if (
            profile.legacy_member_id not in source_members
            or profile.pk in conflicted_profiles
        ):
            continue
        source_house_id = source_members[profile.legacy_member_id]["HouseID"]
        if source_house_id in invalid_houses:
            continue
        desired_house_id = desired_house_by_profile.get(profile.pk)
        desired_group = desired_group_by_profile.get(profile.pk)
        current_group = profile.billing_group
        if desired_house_id is None:
            if current_group and current_group.legacy_house_id is not None:
                _change(
                    report,
                    "household_member_removed",
                    legacy_member_id=profile.legacy_member_id,
                    legacy_house_id=current_group.legacy_house_id,
                )
                if not dry_run:
                    profile.billing_group = None
                    profile.save(update_fields=["billing_group"])
            continue
        current_group_id = getattr(current_group, "pk", None)
        current_house_id = current_group.legacy_house_id if current_group else None
        if current_house_id == desired_house_id:
            continue
        owner = owners.get(profile.pk)
        if owner and owner.pk not in house_by_group_id:
            _issue(
                report,
                "household_primary_conflict",
                legacy_house_id=desired_house_id,
                legacy_member_id=profile.legacy_member_id,
                billing_group_id=owner.pk,
            )
            continue
        old_house_id = (
            current_group.legacy_house_id
            if current_group and current_group.legacy_house_id
            else None
        )
        _change(
            report,
            (
                "household_member_added"
                if current_group_id is None
                else "household_member_moved"
            ),
            legacy_member_id=profile.legacy_member_id,
            old_legacy_house_id=old_house_id,
            new_legacy_house_id=desired_house_id,
        )
        if not dry_run and desired_group:
            with transaction.atomic():
                profile.billing_group = desired_group
                profile.save(update_fields=["billing_group"])

    for house_id in sorted(set(groups) | set(multi_households)):
        group = groups.get(house_id)
        member_ids = multi_households.get(house_id, [])
        primary = primary_by_house.get(house_id)
        if dry_run:
            if primary is None and member_ids and house_id not in conflicted_houses:
                candidates = [
                    source_members[member_id]
                    for member_id in member_ids
                    if member_id in source_members
                ]
                active_candidates = [
                    member for member in candidates if member["MembersStatus"] == 6
                ]
                primary_source = min(
                    active_candidates or candidates,
                    key=lambda member: member["MemberID"],
                )
                _change(
                    report,
                    "household_primary_changed",
                    legacy_house_id=house_id,
                    legacy_primary_member_id=primary_source["MemberID"],
                )
                continue
            if (
                group is not None
                and group.primary_member_id != getattr(primary, "pk", None)
            ) or (group is None and primary is not None):
                _change(
                    report,
                    "household_primary_changed",
                    legacy_house_id=house_id,
                    legacy_primary_member_id=(
                        primary.legacy_member_id if primary else None
                    ),
                )
            continue
        if group and original_primaries.get(house_id) != getattr(primary, "pk", None):
            if group.primary_member_id != getattr(primary, "pk", None):
                group.primary_member = primary
                group.save(update_fields=["primary_member"])
            _change(
                report,
                "household_primary_changed",
                legacy_house_id=house_id,
                legacy_primary_member_id=(
                    primary.legacy_member_id if primary else None
                ),
            )


def reconcile_legacy_members(
    *,
    dry_run=True,
    backfill_ids=False,
    only=None,
    member_id=None,
    new_only=False,
):
    if new_only and (only or member_id is not None):
        raise LegacySyncError("--only and --member require --overwrite")
    report = _new_report(dry_run)
    snapshot = fetch_snapshot()
    decisions = {
        decision.email: {
            "owner_member_id": decision.owner_member_id,
            "member_ids": decision.member_ids,
        }
        for decision in LegacyEmailDecision.objects.all()
    }
    selected, candidates, synthetic, warnings = resolve_emails(
        snapshot.members, snapshot.emails, decisions
    )
    report["issues"].extend(warnings)
    report["counts"]["source_members"] = len(snapshot.members)
    report["counts"]["source_households"] = len(snapshot.households)
    report["counts"]["source_fobs"] = sum(len(rows) for rows in snapshot.fobs.values())
    if any(issue["code"] in BLOCKING_EMAIL_ISSUES for issue in warnings):
        if not dry_run:
            raise LegacySyncError(
                "Unresolved or stale email collision decisions; run a dry-run "
                "and review its report before applying."
            )
        report["counts"] = dict(report["counts"])
        return report

    members_to_sync = snapshot.members
    if member_id is not None:
        members_to_sync = [
            member for member in snapshot.members if member["MemberID"] == member_id
        ]
        if not members_to_sync:
            raise LegacySyncError(f"Legacy MemberID {member_id} was not found")

    linked_profiles, linked_groups = _backfill_identities(
        report,
        snapshot,
        selected,
        dry_run,
        members_to_sync=members_to_sync,
        report_unmatched=backfill_ids,
    )
    if backfill_ids:
        report["counts"] = dict(report["counts"])
        return report

    phases = set(only or ("members", "households", "fobs"))
    profiles = {
        profile.legacy_member_id: profile
        for profile in Profile.objects.exclude(legacy_member_id=None).select_related(
            "user", "billing_group"
        )
    }
    profiles.update(linked_profiles)
    # A new member and their household must be saved together: later runs skip them.
    with transaction.atomic() if new_only else nullcontext():
        if "members" in phases or "fobs" in phases:
            profiles = _reconcile_members(
                report,
                snapshot,
                selected,
                candidates,
                synthetic,
                dry_run,
                members_to_sync=members_to_sync,
                sync_members="members" in phases,
                sync_fobs="fobs" in phases,
                linked_profiles=linked_profiles,
                new_only=new_only,
            )
        if new_only:
            _add_new_members_to_households(
                report, snapshot, profiles, dry_run, linked_groups=linked_groups
            )
        elif "households" in phases and not member_id:
            _reconcile_households(
                report,
                snapshot,
                profiles,
                dry_run,
                linked_groups=linked_groups,
            )

    report["counts"] = dict(report["counts"])
    return report
