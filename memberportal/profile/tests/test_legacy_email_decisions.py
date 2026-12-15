import unittest
from unittest.mock import patch

from services.legacy_sync.mapping import resolve_emails, synthetic_email


def member(member_id, first="Person", last="Example", status=6):
    return {
        "MemberID": member_id,
        "FirstName": first,
        "LastName": last,
        "MembersStatus": status,
    }


def rows(**entries):
    return {
        int(member_id): [{"Email": email, "Primary": 1}]
        for member_id, email in entries.items()
    }


class LegacyEmailDecisionTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.dict(
            "os.environ", {"MM_LEGACY_SYNTHETIC_EMAIL_DOMAIN": "example.org"}
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_unapproved_collision_blocks_every_participant(self):
        members = [member(1), member(2), member(3)]
        emails = rows(
            **{
                "1": " Shared@Example.org ",
                "2": "shared@example.org",
                "3": "ok@example.org",
            }
        )

        selected, candidates, synthetic, issues = resolve_emails(members, emails)

        self.assertEqual(selected, {3: "ok@example.org"})
        self.assertEqual(candidates[1], ["shared@example.org"])
        self.assertEqual(synthetic, set())
        self.assertIn(
            {
                "code": "duplicate_email_decision_missing",
                "email": "shared@example.org",
                "legacy_member_ids": [1, 2],
            },
            issues,
        )

    def test_approval_is_reused_despite_name_status_and_order_changes(self):
        decision = {"shared@example.org": {"owner_member_id": 2, "member_ids": [1, 2]}}
        emails = rows(**{"1": "SHARED@example.org", "2": "shared@example.org"})
        members = [member(1, "Shared"), member(2, "Other", status=7)]
        selected, _, synthetic, _ = resolve_emails(members, emails, decision)
        changed = [member(2, "Shared", status=6), member(1, "Other", status=7)]
        selected_again, _, synthetic_again, _ = resolve_emails(
            changed, emails, decision
        )

        self.assertEqual(selected[2], "shared@example.org")
        self.assertEqual(selected_again[2], "shared@example.org")
        self.assertEqual(selected[1], synthetic_email(members[0]))
        self.assertEqual(selected_again[1], synthetic_email(changed[1]))
        self.assertEqual(synthetic, {1})
        self.assertEqual(synthetic_again, {1})

    def test_new_participant_blocks_old_and_new_members(self):
        members = [member(1), member(2), member(3)]
        emails = rows(**{str(i): "shared@example.org" for i in range(1, 4)})
        decision = {"shared@example.org": {"owner_member_id": 1, "member_ids": [1, 2]}}

        selected, _, _, issues = resolve_emails(members, emails, decision)

        self.assertEqual(selected, {})
        self.assertEqual(issues[0]["code"], "duplicate_email_decision_changed")
        self.assertEqual(issues[0]["legacy_member_ids"], [1, 2, 3])
        self.assertEqual(issues[0]["approved_member_ids"], [1, 2])

    def test_removed_participant_is_blocked_even_after_email_changes(self):
        members = [member(1), member(2), member(3)]
        emails = rows(
            **{
                "1": "shared@example.org",
                "2": "new@example.org",
                "3": "other@example.org",
            }
        )
        decision = {"shared@example.org": {"owner_member_id": 1, "member_ids": [1, 2]}}

        selected, _, _, issues = resolve_emails(members, emails, decision)

        self.assertEqual(selected, {3: "other@example.org"})
        self.assertEqual(issues[0]["code"], "duplicate_email_decision_stale")
        self.assertEqual(issues[0]["legacy_member_ids"], [1])

    def test_disappeared_collision_reports_stale_and_blocks_former_members(self):
        members = [member(1), member(2)]
        emails = rows(**{"1": "one@example.org", "2": "two@example.org"})
        decision = {"shared@example.org": {"owner_member_id": 1, "member_ids": [1, 2]}}

        selected, _, _, issues = resolve_emails(members, emails, decision)

        self.assertEqual(selected, {})
        self.assertEqual(issues[0]["code"], "duplicate_email_decision_stale")
        self.assertEqual(issues[0]["approved_member_ids"], [1, 2])

    def test_invalid_decisions_never_select_an_owner(self):
        members = [member(1), member(2)]
        emails = rows(**{"1": "shared@example.org", "2": "shared@example.org"})
        for invalid in (
            1,
            {"owner_member_id": 3, "member_ids": [1, 2]},
            {"owner_member_id": 1},
            {"owner_member_id": [1], "member_ids": [1, 2]},
        ):
            with self.subTest(decision=invalid):
                selected, _, _, issues = resolve_emails(
                    members, emails, {"shared@example.org": invalid}
                )
                self.assertEqual(selected, {})
                self.assertEqual(issues[0]["code"], "duplicate_email_decision_invalid")

    def test_invalid_decision_also_blocks_former_participants(self):
        members = [member(1), member(2)]
        emails = rows(**{"1": "shared@example.org", "2": "new@example.org"})
        decision = {"shared@example.org": {"owner_member_id": 3, "member_ids": [1, 2]}}

        selected, _, _, issues = resolve_emails(members, emails, decision)

        self.assertEqual(selected, {})
        self.assertEqual(issues[0]["code"], "duplicate_email_decision_invalid")

    def test_stale_decision_is_reported_when_former_members_are_absent(self):
        decision = {"shared@example.org": {"owner_member_id": 1, "member_ids": [1, 2]}}

        selected, _, _, issues = resolve_emails([], {}, decision)

        self.assertEqual(selected, {})
        self.assertEqual(issues[0]["code"], "duplicate_email_decision_stale")

    def test_generated_fallback_cannot_collide_with_other_selected_email(self):
        members = [member(1), member(2), member(3)]
        emails = rows(
            **{
                "1": "shared@example.org",
                "2": "shared@example.org",
                "3": synthetic_email(members[1]),
            }
        )
        decision = {"shared@example.org": {"owner_member_id": 1, "member_ids": [1, 2]}}

        selected, _, _, issues = resolve_emails(members, emails, decision)

        self.assertEqual(selected, {})
        self.assertTrue(
            any(
                issue["code"] == "duplicate_email_generated_collision"
                for issue in issues
            )
        )

    def test_noncollisions_retain_deterministic_selection(self):
        members = [member(1), member(2)]
        emails = {
            1: [
                {"Email": "Z@example.org", "Primary": 0},
                {"Email": "A@example.org", "Primary": 0},
            ]
        }

        selected, candidates, synthetic, issues = resolve_emails(members, emails)

        self.assertEqual(selected, {1: "a@example.org", 2: synthetic_email(members[1])})
        self.assertEqual(candidates[1], ["z@example.org", "a@example.org"])
        self.assertEqual(synthetic, {2})
        self.assertEqual(issues[0]["code"], "multiple_email_candidates")


if __name__ == "__main__":
    unittest.main()
