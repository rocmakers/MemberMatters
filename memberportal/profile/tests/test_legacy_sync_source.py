from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from services.legacy_sync.source import fetch_snapshot


class LegacySyncSourceTests(SimpleTestCase):
    @patch("services.legacy_sync.source.pymysql.connect")
    @patch("services.legacy_sync.source.database_config")
    def test_fobs_are_fetched_from_the_membership_database(self, config, connect):
        config.return_value = {"database": "intermediary"}
        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchall.side_effect = [
            [{"MemberID": 1, "HouseID": 10}],
            [{"HouseID": 10}],
            [],
            [],
            [{"Owner": 1, "FobScanID": "card", "FobLabel": "primary"}],
        ]
        connect.return_value = connection

        snapshot = fetch_snapshot()

        connect.assert_called_once_with(database="intermediary")
        self.assertEqual(snapshot.fobs[1][0]["FobScanID"], "card")
        self.assertTrue(
            any(
                "FROM access_fobs" in call.args[0]
                for call in cursor.execute.call_args_list
            )
        )
