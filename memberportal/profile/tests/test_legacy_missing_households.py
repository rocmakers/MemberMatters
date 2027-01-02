from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from profile.models import BillingGroup, Profile
from services.legacy_sync.source import LegacySnapshot
from services.legacy_sync.sync import _new_report, _reconcile_households


class MissingHouseholdTests(TestCase):
    def profile(self, member_id, group=None):
        user = get_user_model().objects.create_user(
            email=f"household-{member_id}@example.com", password=None
        )
        return Profile.objects.create(
            user=user,
            legacy_member_id=member_id,
            billing_group=group,
            first_name="Test",
            last_name="Member",
            screen_name=f"Member {member_id}",
            digital_id_token_expire=timezone.now(),
        )

    def reconcile(self, rows, households, profiles, dry_run=False, report=None):
        snapshot = LegacySnapshot(
            members=[
                {"MemberID": member_id, "HouseID": house_id, "MembersStatus": status}
                for member_id, house_id, status in rows
            ],
            households=households,
            emails={},
            phones={},
            fobs={},
        )
        report = report or _new_report(dry_run)
        _reconcile_households(report, snapshot, profiles, dry_run)
        return report

    def test_missing_primary_and_member_stay_while_present_members_move(self):
        old = BillingGroup.objects.create(name="Old", legacy_house_id=10)
        new = BillingGroup.objects.create(name="New", legacy_house_id=20)
        missing_primary = self.profile(1, old)
        missing_member = self.profile(2, old)
        moved = self.profile(3, old)
        remaining = self.profile(4, new)
        old.primary_member = missing_primary
        old.save(update_fields=["primary_member"])
        profiles = {
            p.legacy_member_id: p
            for p in (missing_primary, missing_member, moved, remaining)
        }
        rows = [(3, 20, 6), (4, 20, 6)]

        for dry_run in (True, False):
            report = self.reconcile(rows, {10: [], 20: [3, 4]}, profiles, dry_run)
            self.assertEqual(
                {
                    i["legacy_member_id"]
                    for i in report["issues"]
                    if i["code"] == "missing_from_source"
                },
                {1, 2},
            )
            self.assertEqual(report["counts"]["household_member_moved"], 1)
            self.assertEqual(report["counts"].get("household_member_removed", 0), 0)
            old.refresh_from_db()
            missing_primary.refresh_from_db()
            missing_member.refresh_from_db()
            self.assertEqual(old.primary_member_id, missing_primary.pk)
            self.assertEqual(missing_primary.billing_group_id, old.pk)
            self.assertEqual(missing_member.billing_group_id, old.pk)
        moved.refresh_from_db()
        new.refresh_from_db()
        self.assertEqual(moved.billing_group_id, new.pk)
        self.assertEqual(new.primary_member_id, moved.pk)

    def test_missing_primary_survives_populated_household_and_issue_is_not_duplicated(
        self,
    ):
        group = BillingGroup.objects.create(name="Old", legacy_house_id=10)
        primary = self.profile(1, group)
        second = self.profile(2, group)
        third = self.profile(3, group)
        group.primary_member = primary
        group.save(update_fields=["primary_member"])
        report = _new_report(False)
        report["issues"].append(
            {
                "code": "missing_from_source",
                "legacy_member_id": 1,
                "profile_id": primary.pk,
            }
        )
        self.reconcile(
            [(2, 10, 6), (3, 10, 6)],
            {10: [2, 3]},
            {1: primary, 2: second, 3: third},
            report=report,
        )
        group.refresh_from_db()
        self.assertEqual(group.primary_member_id, primary.pk)
        self.assertEqual(
            sum(i["code"] == "missing_from_source" for i in report["issues"]), 1
        )

    def test_returned_member_can_move_and_give_up_old_primary(self):
        old = BillingGroup.objects.create(name="Old", legacy_house_id=10)
        new = BillingGroup.objects.create(name="New", legacy_house_id=20)
        primary = self.profile(1, old)
        second = self.profile(2, new)
        old.primary_member = primary
        old.save(update_fields=["primary_member"])
        profiles = {1: primary, 2: second}
        self.reconcile([(2, 20, 6)], {10: [], 20: [2]}, profiles)
        old.refresh_from_db()
        self.assertEqual(old.primary_member_id, primary.pk)
        self.reconcile([(1, 20, 6), (2, 20, 6)], {10: [], 20: [1, 2]}, profiles)
        primary.refresh_from_db()
        old.refresh_from_db()
        new.refresh_from_db()
        self.assertEqual(primary.billing_group_id, new.pk)
        self.assertIsNone(old.primary_member_id)
        self.assertEqual(new.primary_member_id, primary.pk)

    def test_present_singleton_is_removed_and_primary_cleared(self):
        group = BillingGroup.objects.create(name="Old", legacy_house_id=10)
        profile = self.profile(1, group)
        group.primary_member = profile
        group.save(update_fields=["primary_member"])
        rows = [(1, 10, 6)]
        for dry_run in (True, False):
            report = self.reconcile(rows, {10: [1]}, {1: profile}, dry_run)
            self.assertEqual(report["counts"]["household_member_removed"], 1)
            self.assertEqual(report["counts"]["household_primary_changed"], 1)
        profile.refresh_from_db()
        group.refresh_from_db()
        self.assertIsNone(profile.billing_group_id)
        self.assertIsNone(group.primary_member_id)

    def test_unresolved_source_primary_does_not_replace_existing_primary(self):
        group = BillingGroup.objects.create(name="Old", legacy_house_id=10)
        existing = self.profile(2, group)
        group.primary_member = existing
        group.save(update_fields=["primary_member"])
        report = self.reconcile([(1, 10, 6), (2, 10, 6)], {10: [1, 2]}, {2: existing})
        group.refresh_from_db()
        self.assertEqual(group.primary_member_id, existing.pk)
        self.assertTrue(
            any(i["code"] == "household_incomplete" for i in report["issues"])
        )

    def test_unknown_source_house_does_not_remove_or_clear_primary(self):
        group = BillingGroup.objects.create(name="Old", legacy_house_id=10)
        profile = self.profile(1, group)
        group.primary_member = profile
        group.save(update_fields=["primary_member"])
        report = self.reconcile([(1, 99, 6)], {10: []}, {1: profile})
        profile.refresh_from_db()
        group.refresh_from_db()
        self.assertEqual(profile.billing_group_id, group.pk)
        self.assertEqual(group.primary_member_id, profile.pk)
        self.assertTrue(
            any(i["code"] == "household_incomplete" for i in report["issues"])
        )

    def test_inconsistent_household_does_not_move_resolved_members(self):
        old = BillingGroup.objects.create(name="Old", legacy_house_id=20)
        profile = self.profile(1, old)
        report = self.reconcile([(1, 10, 6)], {10: [1, 2], 20: []}, {1: profile})
        profile.refresh_from_db()
        self.assertEqual(profile.billing_group_id, old.pk)
        self.assertFalse(BillingGroup.objects.filter(legacy_house_id=10).exists())
        self.assertTrue(
            any(i["code"] == "household_incomplete" for i in report["issues"])
        )

    def test_primary_already_owned_by_unmanaged_group_does_not_violate_uniqueness(self):
        other = BillingGroup.objects.create(name="Manual")
        primary = self.profile(1, other)
        second = self.profile(2)
        other.primary_member = primary
        other.save(update_fields=["primary_member"])
        report = self.reconcile(
            [(1, 10, 6), (2, 10, 6)], {10: [1, 2]}, {1: primary, 2: second}
        )
        other.refresh_from_db()
        primary.refresh_from_db()
        self.assertEqual(other.primary_member_id, primary.pk)
        self.assertEqual(primary.billing_group_id, other.pk)
        self.assertIsNone(
            BillingGroup.objects.get(legacy_house_id=10).primary_member_id
        )
        self.assertTrue(
            any(i["code"] == "household_primary_conflict" for i in report["issues"])
        )
