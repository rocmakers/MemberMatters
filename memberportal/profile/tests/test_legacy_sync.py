import json
import copy
from datetime import date
from io import StringIO
from unittest.mock import patch

from constance.test import override_config
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from access.models import Doors
from profile.models import BillingGroup, Profile
from services.emails import send_single_email
from services.legacy_sync.mapping import resolve_emails, synthetic_email
from services.legacy_sync.source import LegacySnapshot
from services.legacy_sync.sync import reconcile_legacy_members


User = get_user_model()


def member(member_id=1, house_id=10, status=6, **overrides):
    row = {
        "MemberID": member_id,
        "HouseID": house_id,
        "FirstName": "Test",
        "LastName": "Member",
        "Suffix": "",
        "Birthdate": date(1990, 1, 1),
        "Notes": "legacy note",
        "InitialJoinDate": date(2020, 1, 2),
        "DisplayName": f"Member, Test {member_id}",
        "MembersStatus": status,
        "Organization": "Rocmakers",
        "AddressLine1": "1 Main St",
        "AddressLine2": "",
        "City": "Rochester",
        "AddrState": "New York",
        "Country": "US",
        "PostalCode": "14604",
    }
    row.update(overrides)
    return row


def snapshot(members, emails=None, phones=None, fobs=None):
    emails = emails or {}
    phones = phones or {}
    fobs = fobs or {}
    households = {}
    for row in members:
        households.setdefault(row["HouseID"], []).append(row["MemberID"])
    return LegacySnapshot(
        members=copy.deepcopy(members),
        households=households,
        emails=copy.deepcopy(emails),
        phones=copy.deepcopy(phones),
        fobs=copy.deepcopy(fobs),
    )


def create_profile(email, legacy_member_id=None, **profile_values):
    user = User.objects.create_user(email=email, password=None)
    user.email_is_synthetic = profile_values.pop("email_is_synthetic", False)
    user.save(update_fields=["email_is_synthetic"])
    defaults = {
        "first_name": "Existing",
        "last_name": "Member",
        "screen_name": "Existing",
    }
    defaults.update(profile_values)
    profile = Profile.objects.create(
        user=user,
        legacy_member_id=legacy_member_id,
        digital_id_token_expire=timezone.now(),
        **defaults,
    )
    return profile


class LegacyEmailMappingTests(TestCase):
    def test_uses_primary_email_before_lower_sorted_email(self):
        rows = [
            {
                "MemberID": 1,
                "Email": "z@example.com",
                "Primary": 0,
            },
            {
                "MemberID": 1,
                "Email": "a@example.com",
                "Primary": 1,
            },
        ]

        selected, candidates, synthetic, warnings = resolve_emails(
            [member()], {1: rows}
        )

        self.assertEqual(selected[1], "a@example.com")
        self.assertEqual(candidates[1], ["z@example.com", "a@example.com"])
        self.assertNotIn(1, synthetic)
        self.assertEqual(warnings, [])

    def test_uses_first_email_when_multiple_non_primary(self):
        rows = [
            {"Email": "z@example.com", "Primary": 0},
            {"Email": "a@example.com", "Primary": 0},
        ]

        selected, _candidates, synthetic, warnings = resolve_emails(
            [member()], {1: rows}
        )

        self.assertEqual(selected[1], "a@example.com")
        self.assertNotIn(1, synthetic)
        self.assertEqual(warnings[0]["code"], "multiple_email_candidates")

    def test_generates_stable_synthetic_email_from_legacy_id(self):
        row = member(2356, FirstName="City", LastName="News")

        self.assertEqual(
            synthetic_email(row),
            "city-news-emailexception-2356@rocmakers.org",
        )

    def test_duplicate_email_uses_approved_owner_then_synthetic(self):
        members = [
            member(10, FirstName="Alex", LastName="Example"),
            member(11, FirstName="Taylor", LastName="Example"),
        ]
        emails = {
            10: [
                {
                    "Email": "alex@example.com",
                    "Primary": 1,
                }
            ],
            11: [
                {
                    "Email": "alex@example.com",
                    "Primary": 1,
                }
            ],
        }

        selected, _candidates, synthetic, warnings = resolve_emails(
            members,
            emails,
            {"alex@example.com": {"owner_member_id": 10, "member_ids": [10, 11]}},
        )

        self.assertEqual(selected[10], "alex@example.com")
        self.assertIn(11, synthetic)
        self.assertTrue(selected[11].endswith("-11@rocmakers.org"))
        self.assertTrue(
            any(
                issue["code"] == "duplicate_email_synthetic_fallback"
                for issue in warnings
            )
        )


class LegacySyncMemberTests(TestCase):
    def test_dry_run_does_not_write(self):
        source = snapshot(
            [member()],
            emails={
                1: [
                    {
                        "MemberID": 1,
                        "Email": "member@example.com",
                        "Primary": 1,
                    }
                ]
            },
        )

        with patch("services.legacy_sync.sync.fetch_snapshot", return_value=source):
            report = reconcile_legacy_members(dry_run=True)

        self.assertEqual(User.objects.count(), 0)
        self.assertEqual(report["counts"]["member_created"], 1)

    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_member_filter_uses_full_source_for_missing_members(self, fetch_snapshot):
        selected = create_profile("one@example.com", 1)
        other = create_profile("two@example.com", 2)
        create_profile("missing@example.com", 3)
        unlinked = create_profile("four@example.com")
        source = fetch_snapshot.return_value = snapshot(
            [member(1), member(2), member(4)],
            emails={
                1: [{"Email": selected.user.email}],
                2: [{"Email": other.user.email}],
                4: [{"Email": unlinked.user.email}],
            },
        )

        for mode in ("--dry-run", "--apply"):
            with self.subTest(mode=mode):
                output = StringIO()
                call_command(
                    "legacy_sync", "--overwrite", "--member", "1", mode, stdout=output
                )
                report = json.loads(output.getvalue())
                self.assertEqual(
                    [
                        issue["legacy_member_id"]
                        for issue in report["issues"]
                        if issue["code"] == "missing_from_source"
                    ],
                    [3],
                )
                self.assertEqual([row["MemberID"] for row in source.members], [1, 2, 4])

        selected.refresh_from_db()
        other.refresh_from_db()
        unlinked.refresh_from_db()
        self.assertEqual(selected.first_name, "Test")
        self.assertEqual(other.first_name, "Existing")
        self.assertIsNone(unlinked.legacy_member_id)

    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_dry_run_simulates_existing_identity_link(self, fetch_snapshot):
        profile = create_profile("member@example.com")
        fetch_snapshot.return_value = snapshot(
            [member()],
            emails={
                1: [
                    {
                        "MemberID": 1,
                        "Email": "member@example.com",
                        "Primary": 1,
                    }
                ]
            },
        )

        report = reconcile_legacy_members(dry_run=True)

        profile.refresh_from_db()
        self.assertIsNone(profile.legacy_member_id)
        self.assertEqual(report["counts"]["member_identity_linked"], 1)
        self.assertNotIn("member_created", report["counts"])

    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_household_only_dry_run_uses_planned_identity_link(self, fetch_snapshot):
        first = create_profile("one@example.com")
        second = create_profile("two@example.com")
        fetch_snapshot.return_value = snapshot(
            [member(1), member(2)],
            emails={
                1: [{"MemberID": 1, "Email": "one@example.com", "Primary": 1}],
                2: [{"MemberID": 2, "Email": "two@example.com", "Primary": 1}],
            },
        )

        report = reconcile_legacy_members(
            dry_run=True,
            only=["households"],
        )

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertIsNone(first.legacy_member_id)
        self.assertIsNone(second.legacy_member_id)
        self.assertEqual(report["counts"]["household_created"], 1)
        self.assertEqual(report["counts"]["household_primary_changed"], 1)
        self.assertEqual(report["counts"]["household_member_added"], 2)

    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_management_command_defaults_to_dry_run(self, fetch_snapshot):
        fetch_snapshot.return_value = snapshot(
            [member()],
            emails={
                1: [
                    {
                        "MemberID": 1,
                        "Email": "member@example.com",
                        "Primary": 1,
                    }
                ]
            },
        )

        output = StringIO()
        call_command("legacy_sync", stdout=output)

        self.assertTrue(json.loads(output.getvalue().split("\n", 1)[1])["dry_run"])
        self.assertEqual(User.objects.count(), 0)

    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_apply_then_repeat_is_idempotent(self, fetch_snapshot):
        fetch_snapshot.return_value = snapshot(
            [member(1), member(2)],
            emails={
                1: [
                    {
                        "MemberID": 1,
                        "Email": "one@example.com",
                        "Primary": 1,
                    }
                ],
                2: [
                    {
                        "MemberID": 2,
                        "Email": "two@example.com",
                        "Primary": 1,
                    }
                ],
            },
        )

        first = reconcile_legacy_members(dry_run=False)
        second = reconcile_legacy_members(dry_run=False)

        self.assertEqual(first["counts"]["member_created"], 2)
        self.assertEqual(first["counts"]["household_created"], 1)
        self.assertEqual(second["counts"].get("member_created", 0), 0)
        self.assertEqual(second["counts"].get("member_updated", 0), 0)
        self.assertEqual(second["counts"].get("household_created", 0), 0)
        self.assertEqual(second["counts"].get("household_primary_changed", 0), 0)
        self.assertEqual(User.objects.count(), 2)
        group = BillingGroup.objects.get(legacy_house_id=10)
        self.assertEqual(group.name, "Member Household · 10")
        self.assertEqual(group.members.count(), 2)

    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_missing_email_creates_synthetic_user(self, fetch_snapshot):
        fetch_snapshot.return_value = snapshot(
            [member(2356, FirstName="City", LastName="News")]
        )

        reconcile_legacy_members(dry_run=False)

        user = User.objects.get()
        self.assertEqual(
            user.email,
            "city-news-emailexception-2356@rocmakers.org",
        )
        self.assertTrue(user.email_is_synthetic)
        self.assertFalse(user.has_usable_password())
        self.assertEqual(user.profile.legacy_member_id, 2356)

    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_real_existing_email_not_replaced_by_synthetic(self, fetch_snapshot):
        profile = create_profile(
            "preserved@example.com",
            legacy_member_id=77,
        )
        fetch_snapshot.return_value = snapshot([member(77)])

        report = reconcile_legacy_members(dry_run=False)

        profile.user.refresh_from_db()
        self.assertEqual(profile.user.email, "preserved@example.com")
        self.assertFalse(profile.user.email_is_synthetic)
        self.assertTrue(
            any(
                issue["code"] == "synthetic_email_not_applied"
                for issue in report["issues"]
            )
        )

    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_ambiguous_rfid_preserves_existing_card(self, fetch_snapshot):
        profile = create_profile(
            "member@example.com",
            legacy_member_id=1,
            rfid="known-card",
        )
        fetch_snapshot.return_value = snapshot(
            [member()],
            emails={
                1: [
                    {
                        "MemberID": 1,
                        "Email": "member@example.com",
                        "Primary": 1,
                    }
                ]
            },
            fobs={
                1: [
                    {"FobScanID": "card-a", "FobLabel": "A"},
                    {"FobScanID": "card-b", "FobLabel": "B"},
                ]
            },
        )

        report = reconcile_legacy_members(dry_run=False)

        profile.refresh_from_db()
        self.assertEqual(profile.rfid, "known-card")
        self.assertTrue(
            any(issue["code"] == "multiple_fobs" for issue in report["issues"])
        )

    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_missing_or_invalid_fob_preserves_existing_in_every_sync_mode(
        self, fetch_snapshot
    ):
        profile = create_profile(
            "member@example.com", legacy_member_id=1, rfid="known-card"
        )
        for rows, issue_code in (
            ([], None),
            ([{"FobScanID": None}], "invalid_fob"),
            ([{"FobScanID": "  "}], "invalid_fob"),
            ([{"FobScanID": "x" * 21}], "rfid_too_long"),
        ):
            for only in (None, ["fobs"]):
                with self.subTest(rows=rows, only=only):
                    fetch_snapshot.return_value = snapshot(
                        [member()],
                        emails={1: [{"Email": "member@example.com", "Primary": 1}]},
                        fobs={1: rows},
                    )
                    report = reconcile_legacy_members(dry_run=False, only=only)
                    profile.refresh_from_db()
                    self.assertEqual(profile.rfid, "known-card")
                    if issue_code:
                        self.assertTrue(
                            any(i["code"] == issue_code for i in report["issues"])
                        )

    @patch("access.models.Doors.sync")
    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_valid_intermediary_fob_replaces_existing_and_repeats_safely(
        self, fetch_snapshot, sync_door
    ):
        profile = create_profile(
            "member@example.com", legacy_member_id=1, state="active", rfid="old-card"
        )
        profile.doors.add(Doors.objects.create(name="Front"))
        fetch_snapshot.return_value = snapshot(
            [member()],
            emails={1: [{"Email": "member@example.com", "Primary": 1}]},
            fobs={1: [{"FobScanID": " new-card "}]},
        )

        with self.captureOnCommitCallbacks(execute=True):
            reconcile_legacy_members(dry_run=False, only=["fobs"])
            sync_door.assert_not_called()
        sync_door.assert_called_once()
        profile.refresh_from_db()
        self.assertEqual(profile.rfid, "new-card")
        with self.captureOnCommitCallbacks(execute=True):
            report = reconcile_legacy_members(dry_run=False, only=["fobs"])
        self.assertEqual(report["counts"].get("member_updated", 0), 0)
        sync_door.assert_called_once()

    @patch("access.models.Doors.sync")
    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_membership_overwrite_syncs_door_only_when_access_changes(
        self, fetch_snapshot, sync_door
    ):
        profile = create_profile("member@example.com", 1, state="active", rfid="card")
        profile.doors.add(Doors.objects.create(name="Front"))
        source = fetch_snapshot.return_value = snapshot(
            [member(status=7)],
            emails={1: [{"Email": "member@example.com", "Primary": 1}]},
        )

        with self.captureOnCommitCallbacks(execute=True):
            reconcile_legacy_members(dry_run=True)
            reconcile_legacy_members(dry_run=False, new_only=True)
        sync_door.assert_not_called()

        with self.captureOnCommitCallbacks(execute=True):
            reconcile_legacy_members(dry_run=False, only=["members"])
            sync_door.assert_not_called()
        sync_door.assert_called_once()
        profile.refresh_from_db()
        self.assertEqual(profile.state, "inactive")
        self.assertEqual(profile.rfid, "card")

        source.members[0]["FirstName"] = "Updated"
        with self.captureOnCommitCallbacks(execute=True):
            reconcile_legacy_members(dry_run=False, only=["members"])
        profile.refresh_from_db()
        self.assertEqual(profile.first_name, "Updated")
        sync_door.assert_called_once()

    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_fob_owned_by_another_member_is_not_reassigned(self, fetch_snapshot):
        profile = create_profile(
            "member@example.com", legacy_member_id=1, rfid="known-card"
        )
        create_profile("other@example.com", legacy_member_id=2, rfid="other-card")
        fetch_snapshot.return_value = snapshot(
            [member()],
            emails={1: [{"Email": "member@example.com", "Primary": 1}]},
            fobs={1: [{"FobScanID": "other-card"}]},
        )

        report = reconcile_legacy_members(dry_run=False, only=["fobs"])

        profile.refresh_from_db()
        self.assertEqual(profile.rfid, "known-card")
        self.assertTrue(
            any(i["code"] == "rfid_owned_by_other_member" for i in report["issues"])
        )

    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_real_email_replaces_synthetic_email(self, fetch_snapshot):
        profile = create_profile(
            "test-member-emailexception-1@rocmakers.org",
            legacy_member_id=1,
            email_is_synthetic=True,
        )
        fetch_snapshot.return_value = snapshot(
            [member()],
            emails={
                1: [
                    {
                        "MemberID": 1,
                        "Email": "real@example.com",
                        "Primary": 1,
                    }
                ]
            },
        )

        reconcile_legacy_members(dry_run=False)

        profile.user.refresh_from_db()
        self.assertEqual(profile.user.email, "real@example.com")
        self.assertFalse(profile.user.email_is_synthetic)

    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_conflicting_real_email_does_not_clear_synthetic_marker(
        self, fetch_snapshot
    ):
        profile = create_profile(
            "test-member-emailexception-1@rocmakers.org",
            legacy_member_id=1,
            email_is_synthetic=True,
        )
        create_profile("real@example.com", legacy_member_id=2)
        fetch_snapshot.return_value = snapshot(
            [member(1)],
            emails={1: [{"Email": "real@example.com", "Primary": 1}]},
        )

        report = reconcile_legacy_members(dry_run=False)

        profile.user.refresh_from_db()
        self.assertTrue(profile.user.email_is_synthetic)
        self.assertEqual(
            profile.user.email, "test-member-emailexception-1@rocmakers.org"
        )
        self.assertTrue(
            any(
                issue["code"] == "email_owned_by_other_member"
                for issue in report["issues"]
            )
        )

    @patch("profile.models.send_single_email")
    def test_synthetic_email_suppresses_outbound_member_email(self, send_single_email):
        user = User.objects.create_user(
            email="person-emailexception-1@rocmakers.org",
            password=None,
        )
        user.email_is_synthetic = True
        user.save(update_fields=["email_is_synthetic"])

        self.assertFalse(user.email_notification("Subject", "Message"))
        send_single_email.assert_not_called()

    @patch("services.emails.render_to_string")
    def test_direct_email_skips_synthetic_recipient(self, render):
        recipient = create_profile(
            "placeholder@example.com", email_is_synthetic=True
        ).user
        actor = create_profile("member@example.com").user

        for user in (None, actor):
            with self.subTest(user=user):
                self.assertFalse(
                    send_single_email(recipient.email.upper(), "Meeting", {}, user=user)
                )
        render.assert_not_called()

    @override_config(MAILGUN_API_KEY="test-key", MAILGUN_DOMAIN="mg.example.com")
    @patch("services.emails.requests.post")
    def test_direct_email_allows_unflagged_recipient_with_synthetic_actor(self, post):
        actor = create_profile("placeholder@example.com", email_is_synthetic=True).user
        recipient = create_profile("team-emailexception-help@example.com").user
        post.return_value.status_code = 200
        post.return_value.ok = True

        self.assertTrue(send_single_email(recipient.email, "Meeting", {}, user=actor))
        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs["data"]["to"], recipient.email)

    def test_replacing_synthetic_email_clears_marker(self):
        user = User.objects.create_user(
            email="person-emailexception-1@rocmakers.org",
            password=None,
        )
        user.email_is_synthetic = True

        user.set_email("person@example.com")
        user.save(update_fields=["email", "email_is_synthetic"])

        self.assertFalse(user.email_is_synthetic)


class LegacySyncNewOnlyTests(TestCase):
    def source(self, members, **kwargs):
        emails = {
            row["MemberID"]: [
                {
                    "MemberID": row["MemberID"],
                    "Email": f"member-{row['MemberID']}@example.com",
                    "Primary": 1,
                }
            ]
            for row in members
        }
        return snapshot(members, emails=emails, **kwargs)

    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_dry_run_predicts_duplicate_fob_among_new_members(self, fetch_snapshot):
        fetch_snapshot.return_value = self.source(
            [member(1), member(2)],
            fobs={1: [{"FobScanID": " shared "}], 2: [{"FobScanID": "shared"}]},
        )

        preview = reconcile_legacy_members(dry_run=True, new_only=True)
        self.assertFalse(Profile.objects.exists())
        applied = reconcile_legacy_members(dry_run=False, new_only=True)

        for report in (preview, applied):
            conflicts = [
                issue
                for issue in report["issues"]
                if issue["code"] == "rfid_owned_by_other_member"
            ]
            self.assertEqual(len(conflicts), 1)
            self.assertEqual(conflicts[0]["legacy_member_id"], 2)
            self.assertEqual(conflicts[0]["rfid"], "shared")
        self.assertEqual(Profile.objects.get(legacy_member_id=1).rfid, "shared")
        self.assertIsNone(Profile.objects.get(legacy_member_id=2).rfid)

    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_command_never_changes_existing_members(self, fetch_snapshot):
        linked = create_profile("changed@example.com", 1, state="inactive")
        unlinked = create_profile("member-2@example.com", state="inactive")
        fetch_snapshot.return_value = self.source(
            [member(1), member(2)],
            fobs={1: [{"FobScanID": "111"}], 2: [{"FobScanID": "222"}]},
        )
        before = list(Profile.objects.order_by("pk").values())

        call_command("legacy_sync", "--apply", stdout=StringIO())

        after = list(Profile.objects.order_by("pk").values())
        before[1]["legacy_member_id"] = 2
        self.assertEqual(after, before)
        self.assertEqual(
            User.objects.get(pk=linked.user_id).email, "changed@example.com"
        )
        self.assertEqual(User.objects.count(), 2)
        self.assertFalse(BillingGroup.objects.exists())

    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_new_member_joins_group_without_changing_it(self, fetch_snapshot):
        primary = create_profile("member-2@example.com", 2)
        group = BillingGroup.objects.create(
            name="Renamed", legacy_house_id=10, primary_member=primary
        )
        fetch_snapshot.return_value = self.source([member(1), member(2)])

        reconcile_legacy_members(dry_run=False, new_only=True)

        group.refresh_from_db()
        primary.refresh_from_db()
        self.assertEqual((group.name, group.primary_member), ("Renamed", primary))
        self.assertIsNone(primary.billing_group)
        self.assertEqual(Profile.objects.get(legacy_member_id=1).billing_group, group)

    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_new_household_is_grouped_but_mixed_one_is_held(self, fetch_snapshot):
        existing = create_profile("member-3@example.com", 3)
        fetch_snapshot.return_value = self.source(
            [
                member(1),
                member(2),
                member(3, house_id=20),
                member(4, house_id=20),
            ]
        )

        report = reconcile_legacy_members(dry_run=False, new_only=True)

        group = BillingGroup.objects.get()
        self.assertEqual(group.members.count(), 2)
        self.assertEqual(group.primary_member.legacy_member_id, 1)
        existing.refresh_from_db()
        self.assertIsNone(existing.billing_group)
        self.assertIn(
            "household_needs_review", [issue["code"] for issue in report["issues"]]
        )

    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_member_without_email_waits_then_joins_household(self, fetch_snapshot):
        source = self.source([member(1), member(2)])
        email = source.emails.pop(2)
        fetch_snapshot.return_value = source

        report = reconcile_legacy_members(dry_run=False, new_only=True)

        self.assertEqual(Profile.objects.get().legacy_member_id, 1)
        self.assertIn(
            "new_member_missing_email", [issue["code"] for issue in report["issues"]]
        )

        source.emails[2] = email
        reconcile_legacy_members(dry_run=False, new_only=True)

        self.assertEqual(BillingGroup.objects.get().members.count(), 2)

    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_only_new_active_members_get_default_access(self, fetch_snapshot):
        door = Doors.objects.create(name="Front", all_members=True)
        Doors.objects.create(name="Office", all_members=False)
        existing = create_profile("member-3@example.com", 3, state="active")
        fetch_snapshot.return_value = self.source(
            [member(1), member(2, status=7), member(3)]
        )

        reconcile_legacy_members(dry_run=False, new_only=True)

        access = {
            profile.legacy_member_id: list(profile.doors.all())
            for profile in Profile.objects.all()
        }
        self.assertEqual(access, {1: [door], 2: [], existing.legacy_member_id: []})

    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_household_failure_does_not_leave_new_member(self, fetch_snapshot):
        fetch_snapshot.return_value = self.source([member(1), member(2)])

        with patch.object(
            BillingGroup.objects, "create", side_effect=ValueError
        ), self.assertRaises(ValueError):
            reconcile_legacy_members(dry_run=False, new_only=True)

        self.assertEqual(User.objects.count(), 0)


class LegacySyncHouseholdTests(TestCase):
    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_member_moves_between_households(self, fetch_snapshot):
        first_source = snapshot(
            [
                member(1, house_id=10),
                member(2, house_id=10),
                member(3, house_id=20),
                member(4, house_id=20),
            ],
            emails={
                value: [
                    {
                        "MemberID": value,
                        "Email": f"member-{value}@example.com",
                        "Primary": 1,
                    }
                ]
                for value in (1, 2, 3, 4)
            },
        )
        fetch_snapshot.return_value = first_source
        reconcile_legacy_members(dry_run=False)

        moved_members = copy.deepcopy(first_source.members)
        moved_members[1]["HouseID"] = 20
        moved_source = LegacySnapshot(
            members=moved_members,
            households={10: [1], 20: [2, 3, 4]},
            emails=copy.deepcopy(first_source.emails),
            phones=copy.deepcopy(first_source.phones),
            fobs=copy.deepcopy(first_source.fobs),
        )
        fetch_snapshot.return_value = moved_source

        report = reconcile_legacy_members(dry_run=False)

        moved = Profile.objects.get(legacy_member_id=2)
        self.assertEqual(moved.billing_group.legacy_house_id, 20)
        self.assertEqual(report["counts"]["household_member_removed"], 1)
        self.assertEqual(report["counts"]["household_member_moved"], 1)

    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_missing_source_member_is_reported_not_deactivated(self, fetch_snapshot):
        profile = create_profile(
            "existing@example.com",
            legacy_member_id=99,
            state="active",
        )
        fetch_snapshot.return_value = snapshot([])

        report = reconcile_legacy_members(dry_run=False)

        profile.refresh_from_db()
        self.assertEqual(profile.state, "active")
        self.assertTrue(
            any(issue["code"] == "missing_from_source" for issue in report["issues"])
        )

    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_household_primary_swap_is_atomic(self, fetch_snapshot):
        initial = snapshot(
            [
                member(1, house_id=10, status=6),
                member(2, house_id=10, status=7),
                member(3, house_id=20, status=6),
                member(4, house_id=20, status=7),
            ],
            emails={
                member_id: [
                    {
                        "MemberID": member_id,
                        "Email": f"member-{member_id}@example.com",
                        "Primary": 1,
                    }
                ]
                for member_id in (1, 2, 3, 4)
            },
        )
        fetch_snapshot.return_value = initial
        reconcile_legacy_members(dry_run=False)

        swap = snapshot(
            [
                member(1, house_id=20, status=7),
                member(2, house_id=10, status=6),
                member(3, house_id=10, status=7),
                member(4, house_id=20, status=6),
            ],
            emails=initial.emails,
        )
        fetch_snapshot.return_value = swap

        reconcile_legacy_members(dry_run=False)

        group_10 = BillingGroup.objects.get(legacy_house_id=10)
        group_20 = BillingGroup.objects.get(legacy_house_id=20)
        self.assertEqual(group_10.primary_member.legacy_member_id, 2)
        self.assertEqual(group_20.primary_member.legacy_member_id, 4)

    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_primary_cleared_when_source_household_shrinks(self, fetch_snapshot):
        initial = snapshot(
            [
                member(1, house_id=10, status=7),
                member(2, house_id=10, status=7),
                member(3, house_id=20, status=6),
                member(4, house_id=20, status=6),
            ],
            emails={
                member_id: [
                    {
                        "MemberID": member_id,
                        "Email": f"member-{member_id}@example.com",
                        "Primary": 1,
                    }
                ]
                for member_id in (1, 2, 3, 4)
            },
        )
        fetch_snapshot.return_value = initial
        reconcile_legacy_members(dry_run=False)

        changed = snapshot(
            [
                member(1, house_id=10, status=6),
                member(2, house_id=10, status=7),
                member(3, house_id=10, status=7),
                member(4, house_id=20, status=6),
            ],
            emails=initial.emails,
        )
        fetch_snapshot.return_value = changed

        reconcile_legacy_members(dry_run=False)

        group_10 = BillingGroup.objects.get(legacy_house_id=10)
        self.assertEqual(group_10.primary_member.legacy_member_id, 1)
