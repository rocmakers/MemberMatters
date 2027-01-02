from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from profile.models import LegacyEmailDecision
from profile.tests.test_legacy_sync import member, snapshot


class LegacyEmailApprovalCommandTests(TestCase):
    def setUp(self):
        self.source = snapshot(
            [member(10), member(11)],
            emails={
                10: [{"Email": "shared@example.com", "Primary": 1}],
                11: [{"Email": "SHARED@example.com", "Primary": 1}],
            },
        )

    @patch("profile.management.commands.legacy_email_approve.fetch_snapshot")
    def test_preview_then_approve_and_replace_decision(self, fetch_snapshot):
        fetch_snapshot.return_value = self.source
        output = StringIO()
        call_command(
            "legacy_email_approve",
            email="SHARED@example.com",
            owner_member_id=10,
            stdout=output,
        )
        self.assertIn("Preview only", output.getvalue())
        self.assertFalse(LegacyEmailDecision.objects.exists())

        call_command(
            "legacy_email_approve",
            email="SHARED@example.com",
            owner_member_id=10,
            apply=True,
            stdout=StringIO(),
        )
        decision = LegacyEmailDecision.objects.get()
        self.assertEqual(decision.email, "shared@example.com")
        self.assertEqual(decision.owner_member_id, 10)
        self.assertEqual(decision.member_ids, [10, 11])

        call_command(
            "legacy_email_approve",
            email="shared@example.com",
            owner_member_id=11,
            apply=True,
            stdout=StringIO(),
        )
        decision.refresh_from_db()
        self.assertEqual(decision.owner_member_id, 11)
        self.assertEqual(LegacyEmailDecision.objects.count(), 1)

    @patch("profile.management.commands.legacy_email_approve.fetch_snapshot")
    def test_rejects_nonparticipant_or_noncolliding_email(self, fetch_snapshot):
        fetch_snapshot.return_value = self.source
        for email, owner in (
            ("shared@example.com", 12),
            ("other@example.com", 10),
        ):
            with self.subTest(email=email), self.assertRaises(CommandError):
                call_command(
                    "legacy_email_approve",
                    email=email,
                    owner_member_id=owner,
                    apply=True,
                    stdout=StringIO(),
                )
        self.assertFalse(LegacyEmailDecision.objects.exists())

    def test_removing_obsolete_approval_requires_apply(self):
        LegacyEmailDecision.objects.create(
            email="shared@example.com",
            owner_member_id=10,
            member_ids=[10, 11],
        )
        call_command(
            "legacy_email_approve",
            email="shared@example.com",
            remove=True,
            stdout=StringIO(),
        )
        self.assertTrue(LegacyEmailDecision.objects.exists())
        call_command(
            "legacy_email_approve",
            email="shared@example.com",
            remove=True,
            apply=True,
            stdout=StringIO(),
        )
        self.assertFalse(LegacyEmailDecision.objects.exists())
