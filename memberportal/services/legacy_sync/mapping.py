import os
import re
import unicodedata
from collections import defaultdict


PHONE_RE = re.compile(r"^\+?1?\d{9,12}$")
STATUS_MAP = {6: "active", 7: "inactive"}
BLOCKING_EMAIL_ISSUES = frozenset(
    {
        "duplicate_email_decision_missing",
        "duplicate_email_decision_invalid",
        "duplicate_email_decision_changed",
        "duplicate_email_decision_stale",
        "duplicate_email_generated_collision",
    }
)


def clean_string(value, default=""):
    if value is None:
        return default
    return str(value).strip()


def clean_phone(value):
    if not value:
        return ""
    digits = re.sub(r"\D", "", str(value))
    return digits if PHONE_RE.fullmatch(digits) else ""


def normalized_text(value):
    value = unicodedata.normalize("NFKD", clean_string(value))
    return "".join(char for char in value if not unicodedata.combining(char))


def synthetic_email(member):
    def slug(value):
        value = normalized_text(value).lower()
        value = re.sub(r"[^a-z0-9]+", "-", value).strip("-")
        return value

    first = slug(member.get("FirstName"))
    last = slug(member.get("LastName"))
    person = "-".join(part for part in (first, last) if part) or "member"
    domain = os.environ.get("MM_LEGACY_SYNTHETIC_EMAIL_DOMAIN", "rocmakers.org").strip()
    return f"{person}-emailexception-{member['MemberID']}@{domain}"


def normalized_email(value):
    return clean_string(value).lower()


def email_candidates(rows):
    values = []
    seen = set()
    for row in rows:
        email = normalized_email(row.get("Email"))
        if email and email not in seen:
            values.append(email)
            seen.add(email)
    return values


def select_member_email(member, email_rows):
    primary = sorted(
        {
            normalized_email(row.get("Email"))
            for row in email_rows
            if row.get("Primary") and normalized_email(row.get("Email"))
        }
    )
    candidates = email_candidates(email_rows)
    if primary:
        return primary[0], candidates, len(primary) > 1
    if candidates:
        return sorted(candidates)[0], candidates, len(candidates) > 1
    return synthetic_email(member), [], False


def resolve_emails(members, email_rows_by_member, approved_email_decisions=None):
    """Resolve emails using reviewed collision decisions, without guessing owners.

    Decisions map normalized emails to {"owner_member_id": ID, "member_ids": IDs}.
    Returns (selected, candidates, synthetic_member_ids, issues). Unresolved
    members are omitted from selected, including former collision participants
    and members transitively affected by another collision. Callers must detect
    omissions before identity linking or updates.

    Blocking issue codes are duplicate_email_decision_missing,
    duplicate_email_decision_invalid, duplicate_email_decision_changed,
    duplicate_email_decision_stale, and duplicate_email_generated_collision.
    A stale decision is blocking even when all its former members are absent.
    """
    decisions = approved_email_decisions or {}
    selected = {}
    candidates = {}
    warnings = []
    for member in members:
        member_id = member["MemberID"]
        email, choices, ambiguous = select_member_email(
            member, email_rows_by_member.get(member_id, [])
        )
        selected[member_id] = email
        candidates[member_id] = choices
        if ambiguous:
            warnings.append(
                {
                    "code": "multiple_email_candidates",
                    "legacy_member_id": member_id,
                    "selected_email": email,
                }
            )

    email_owners = defaultdict(list)
    for member in members:
        email_owners[selected[member["MemberID"]]].append(member)

    blocked = set()
    for email, owners in email_owners.items():
        owner_ids = {member["MemberID"] for member in owners}
        decision = decisions.get(email)
        if len(owners) < 2 and decision is None:
            continue
        details = {"email": email, "legacy_member_ids": sorted(owner_ids)}
        if decision is None:
            warnings.append({"code": "duplicate_email_decision_missing", **details})
            blocked.update(owner_ids)
            continue

        if not isinstance(decision, dict):
            warnings.append({"code": "duplicate_email_decision_invalid", **details})
            blocked.update(owner_ids)
            continue
        approved_owner = decision.get("owner_member_id")
        approved_members = decision.get("member_ids")
        known_approved_ids = set()
        if isinstance(approved_members, (list, tuple, set, frozenset)):
            known_approved_ids = {
                member_id for member_id in approved_members if type(member_id) is int
            }
        try:
            if not isinstance(approved_members, (list, tuple, set, frozenset)):
                raise ValueError
            if type(approved_owner) is not int or any(
                type(member_id) is not int for member_id in approved_members
            ):
                raise ValueError
            approved_ids = set(approved_members)
        except (TypeError, ValueError):
            warnings.append({"code": "duplicate_email_decision_invalid", **details})
            blocked.update(owner_ids | known_approved_ids)
            continue
        if len(approved_ids) < 2 or approved_owner not in approved_ids:
            warnings.append({"code": "duplicate_email_decision_invalid", **details})
            blocked.update(owner_ids | known_approved_ids)
            continue
        if owner_ids != approved_ids:
            warnings.append(
                {
                    "code": (
                        "duplicate_email_decision_stale"
                        if len(owner_ids) < 2
                        else "duplicate_email_decision_changed"
                    ),
                    **details,
                    "approved_member_ids": sorted(approved_ids),
                    "approved_owner_member_id": approved_owner,
                }
            )
            blocked.update(owner_ids)
            # A former participant may now select another email; its identity
            # must not be changed until the prior collision is reviewed.
            blocked.update(approved_ids)
            continue
        for member in owners:
            if member["MemberID"] == approved_owner:
                continue
            selected[member["MemberID"]] = synthetic_email(member)
            warnings.append(
                {
                    "code": "duplicate_email_synthetic_fallback",
                    "legacy_member_id": member["MemberID"],
                    "email_owner_legacy_member_id": approved_owner,
                    "synthetic_email": selected[member["MemberID"]],
                }
            )
        warnings.append(
            {
                "code": "duplicate_email_owner_approved",
                "legacy_member_id": approved_owner,
                "email": email,
            }
        )

    for email, decision in decisions.items():
        if email in email_owners:
            continue
        approved_ids = set()
        if isinstance(decision, dict):
            approved_members = decision.get("member_ids")
            if isinstance(approved_members, (list, tuple, set, frozenset)):
                approved_ids.update(
                    member_id
                    for member_id in approved_members
                    if type(member_id) is int
                )
        blocked.update(approved_ids)
        warnings.append(
            {
                "code": "duplicate_email_decision_stale",
                "email": email,
                "approved_member_ids": sorted(approved_ids),
            }
        )

    def block_related_collisions():
        while True:
            newly_blocked = set()
            for owners in email_owners.values():
                owner_ids = {member["MemberID"] for member in owners}
                if len(owner_ids) > 1 and owner_ids & blocked:
                    newly_blocked.update(owner_ids - blocked)
            if not newly_blocked:
                break
            blocked.update(newly_blocked)

    block_related_collisions()

    # A generated address may itself be a real selected address.
    final_owners = defaultdict(list)
    for member_id, email in selected.items():
        final_owners[email].append(member_id)
    for email, owner_ids in final_owners.items():
        if len(owner_ids) > 1 and any(
            member_id not in blocked for member_id in owner_ids
        ):
            blocked.update(owner_ids)
            warnings.append(
                {
                    "code": "duplicate_email_generated_collision",
                    "email": email,
                    "legacy_member_ids": sorted(owner_ids),
                }
            )

    block_related_collisions()
    for member_id in blocked:
        selected.pop(member_id, None)
    warnings = [
        warning
        for warning in warnings
        if not (
            warning["code"]
            in {"duplicate_email_owner_approved", "duplicate_email_synthetic_fallback"}
            and warning["legacy_member_id"] in blocked
        )
    ]

    synthetic = set()
    for member in members:
        member_id = member["MemberID"]
        if selected.get(member_id) == synthetic_email(member):
            synthetic.add(member_id)

    return selected, candidates, synthetic, warnings


def map_profile(member, email, rfid):
    first = clean_string(member.get("FirstName")) or "Unknown"
    last = clean_string(member.get("LastName")) or "Unknown"
    screen_name = clean_string(member.get("DisplayName")) or f"{first} {last}"
    state = STATUS_MAP.get(member.get("MembersStatus"))
    if state is None:
        state = "inactive"

    return {
        "email": email,
        "profile": {
            "first_name": first[:30],
            "last_name": last[:30],
            "screen_name": screen_name[:30],
            "state": state,
            "phone": clean_phone(member.get("Phone")),
            "rfid": rfid,
            "suffix": clean_string(member.get("Suffix"))[:45],
            "birthdate": member.get("Birthdate") or None,
            "legacy_notes": clean_string(member.get("Notes")),
            "organization": clean_string(member.get("Organization"))[:255],
            "address_line1": clean_string(member.get("AddressLine1"))[:100],
            "address_line2": clean_string(member.get("AddressLine2"))[:100],
            "city": clean_string(member.get("City"))[:100],
            "address_state_province": clean_string(member.get("AddrState"))[:100],
            "country": clean_string(member.get("Country"))[:100],
            "postal_code": clean_string(member.get("PostalCode"))[:20],
        },
    }
