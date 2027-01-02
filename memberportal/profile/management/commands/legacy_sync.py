import json

from django.core.management.base import BaseCommand, CommandError

from services.legacy_sync import LegacySyncError, reconcile_legacy_members


class Command(BaseCommand):
    help = "Reconcile MemberMatters members, households, and fobs from legacy MySQL."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report proposed changes without writing target data.",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Apply changes. This is explicit when dry-run is not set.",
        )
        parser.add_argument(
            "--overwrite",
            action="store_true",
            help="Also update existing members to match the legacy data. "
            "By default only new members are added.",
        )
        parser.add_argument(
            "--backfill-ids",
            action="store_true",
            help="Only link existing MemberMatters rows to legacy IDs.",
        )
        parser.add_argument(
            "--only",
            action="append",
            choices=("members", "households", "fobs"),
            help="Limit reconciliation phase. May be repeated. Requires --overwrite.",
        )
        parser.add_argument(
            "--member",
            type=int,
            help="Reconcile one legacy MemberID. Requires --overwrite.",
        )

    def handle(self, *args, **options):
        if options["dry_run"] and options["apply"]:
            raise CommandError("--dry-run and --apply cannot be used together")

        dry_run = options["dry_run"] or not options["apply"]
        if not options["dry_run"] and not options["apply"]:
            self.stdout.write(
                self.style.WARNING("No --apply specified; running as dry-run.")
            )

        try:
            report = reconcile_legacy_members(
                dry_run=dry_run,
                backfill_ids=options["backfill_ids"],
                only=options["only"],
                member_id=options["member"],
                new_only=not options["overwrite"],
            )
        except (LegacySyncError, RuntimeError) as exc:
            raise CommandError(str(exc)) from exc

        self.stdout.write(json.dumps(report, indent=2, sort_keys=True, default=str))
