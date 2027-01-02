from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from profile.models import LegacyEmailDecision, Profile
from profile.tests.test_legacy_sync import member, snapshot
from services.legacy_sync.sync import LegacySyncError, reconcile_legacy_members


User = get_user_model()


def collision_snapshot(member_ids=(1, 2)):
    members = [member(member_id) for member_id in member_ids] + [member(9, house_id=20)]
    emails = {
        member_id: [{"Email": "shared@example.com", "Primary": 1}]
        for member_id in member_ids
    }
    emails[9] = [{"Email": "other@example.com", "Primary": 1}]
    return snapshot(members, emails=emails)


class LegacySyncApprovalTests(TestCase):
    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_unapproved_collision_reports_and_blocks_apply(self, fetch_snapshot):
        fetch_snapshot.return_value = collision_snapshot()

        report = reconcile_legacy_members(dry_run=True)

        self.assertTrue(
            any(
                issue["code"] == "duplicate_email_decision_missing"
                for issue in report["issues"]
            )
        )
        self.assertEqual(report["changes"], [])
        self.assertEqual(User.objects.count(), 0)
        for options in ({}, {"backfill_ids": True}, {"only": ["fobs"]}):
            with self.subTest(options=options):
                with self.assertRaises(LegacySyncError):
                    reconcile_legacy_members(dry_run=False, **options)
        self.assertEqual(User.objects.count(), 0)

    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_approved_owner_is_reused_and_changed_participants_block_apply(
        self, fetch_snapshot
    ):
        LegacyEmailDecision.objects.create(
            email="shared@example.com",
            owner_member_id=2,
            member_ids=[1, 2],
        )
        fetch_snapshot.return_value = collision_snapshot()

        reconcile_legacy_members(dry_run=False)

        owner = Profile.objects.get(legacy_member_id=2).user
        other = Profile.objects.get(legacy_member_id=1).user
        self.assertEqual(owner.email, "shared@example.com")
        self.assertFalse(owner.email_is_synthetic)
        self.assertTrue(other.email_is_synthetic)
        self.assertEqual(User.objects.count(), 3)

        fetch_snapshot.return_value = collision_snapshot((1, 2, 3))
        with self.assertRaises(LegacySyncError):
            reconcile_legacy_members(dry_run=False)
        self.assertEqual(User.objects.count(), 3)
        owner.refresh_from_db()
        self.assertEqual(owner.email, "shared@example.com")

    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_single_member_mode_does_not_hide_unapproved_collision(
        self, fetch_snapshot
    ):
        fetch_snapshot.return_value = collision_snapshot()

        with self.assertRaises(LegacySyncError):
            reconcile_legacy_members(dry_run=False, member_id=1)
        self.assertEqual(User.objects.count(), 0)

    @patch("services.legacy_sync.sync.fetch_snapshot")
    def test_approval_is_stale_when_collision_shrinks(self, fetch_snapshot):
        LegacyEmailDecision.objects.create(
            email="shared@example.com",
            owner_member_id=2,
            member_ids=[1, 2],
        )

        for remaining in ((1,), ()):
            with self.subTest(remaining=remaining):
                fetch_snapshot.return_value = collision_snapshot(remaining)
                with self.assertRaises(LegacySyncError):
                    reconcile_legacy_members(dry_run=False)
                self.assertEqual(User.objects.count(), 0)
