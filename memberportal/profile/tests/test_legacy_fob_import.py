import csv
import tempfile
from pathlib import Path

from django.test import TestCase

from import_legacy_fobs import process
from profile.tests.test_legacy_sync import create_profile


class LegacyFobImportTests(TestCase):
    def test_multiple_fobs_are_reported_with_dates_and_never_assigned(self):
        ambiguous = create_profile(
            "alex@example.com", first_name="Alex", last_name="Example"
        )
        single = create_profile(
            "sam@example.com", first_name="Sam", last_name="Example"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            source = path / "input.csv"
            with source.open("w", newline="", encoding="utf-8") as file:
                writer = csv.DictWriter(
                    file,
                    fieldnames=[
                        "f_ConsumerName",
                        "f_CardNO",
                        "f_BeginYMD",
                        "f_EndYMD",
                    ],
                )
                writer.writeheader()
                writer.writerows(
                    [
                        {
                            "f_ConsumerName": "Example, Alex",
                            "f_CardNO": "first-card",
                            "f_BeginYMD": "2024-01-01",
                            "f_EndYMD": "2027-01-01",
                        },
                        {
                            "f_ConsumerName": "Example, Alex",
                            "f_CardNO": "second-card",
                            "f_BeginYMD": "2025-01-01",
                            "f_EndYMD": "2028-01-01",
                        },
                        {
                            "f_ConsumerName": "Example, Sam",
                            "f_CardNO": "single-card",
                        },
                    ]
                )

            for apply_changes in (False, True):
                counts = process(str(source), str(path), apply_changes)
                self.assertEqual(counts, (1, 0, 0, 1))
                with (path / "fobs_multiple.csv").open(
                    newline="", encoding="utf-8"
                ) as file:
                    rows = list(csv.DictReader(file))
                self.assertEqual(
                    [(row["legacy_fob"], row["valid_from"]) for row in rows],
                    [("first-card", "2024-01-01"), ("second-card", "2025-01-01")],
                )
                self.assertTrue(
                    all(row["user_id"] == str(ambiguous.user_id) for row in rows)
                )
                ambiguous.refresh_from_db()
                self.assertFalse(ambiguous.rfid)
            single.refresh_from_db()
            self.assertEqual(single.rfid, "single-card")
