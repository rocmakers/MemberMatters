from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.core.validators import validate_email
from django.db import transaction

from profile.models import LegacyEmailDecision
from services.legacy_sync.mapping import normalized_email, select_member_email
from services.legacy_sync.source import fetch_snapshot


class Command(BaseCommand):
    help = "Review and optionally approve ownership of a shared legacy email."

    def add_arguments(self, parser):
        parser.add_argument("--email", required=True, help="Shared legacy email.")
        action = parser.add_mutually_exclusive_group(required=True)
        action.add_argument(
            "--owner-member-id",
            type=int,
            help="Legacy MemberID approved to keep the shared email.",
        )
        action.add_argument(
            "--remove",
            action="store_true",
            help="Remove an obsolete approval.",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Save this reviewed decision; otherwise preview only.",
        )

    def handle(self, *args, **options):
        email = normalized_email(options["email"])
        try:
            validate_email(email)
        except ValidationError as exc:
            raise CommandError("Invalid email address.") from exc

        if options["remove"]:
            decision = LegacyEmailDecision.objects.filter(email=email)
            if not decision.exists():
                raise CommandError("No approval exists for this email.")
            if options["apply"]:
                decision.delete()
                self.stdout.write("Removed approval.")
            else:
                self.stdout.write("Preview only; pass --apply to remove approval.")
            return

        snapshot = fetch_snapshot()
        member_ids = sorted(
            member["MemberID"]
            for member in snapshot.members
            if select_member_email(member, snapshot.emails.get(member["MemberID"], []))[
                0
            ]
            == email
        )
        owner_id = options["owner_member_id"]
        if len(member_ids) < 2:
            raise CommandError(
                "Email is not currently selected for at least two legacy members."
            )
        if owner_id not in member_ids:
            raise CommandError(
                "Approved owner must be one of the current collision participants."
            )

        if options["apply"]:
            with transaction.atomic():
                LegacyEmailDecision.objects.update_or_create(
                    email=email,
                    defaults={
                        "owner_member_id": owner_id,
                        "member_ids": member_ids,
                    },
                )
            result = "Saved"
        else:
            result = "Preview only; pass --apply to save"
        self.stdout.write(
            f"{result}. Owner MemberID: {owner_id}; "
            f"collision MemberIDs: {', '.join(map(str, member_ids))}."
        )
