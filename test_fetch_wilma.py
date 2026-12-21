import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import fetch_wilma


class SnapshotTests(unittest.TestCase):
    def test_insert_failure_preserves_previous_snapshot(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "wilma.db"
            with closing(sqlite3.connect(db)) as con, con:
                con.execute("CREATE TABLE meta (key TEXT, value TEXT)")
                con.execute("INSERT INTO meta VALUES ('last_run', 'previous')")
            data = {"children": [], "by_child": {}, "fetched_at": "new"}
            with patch.object(fetch_wilma, "save_db", side_effect=sqlite3.OperationalError):
                with self.assertRaises(sqlite3.OperationalError):
                    fetch_wilma.replace_snapshot(db, data)
            with closing(sqlite3.connect(db)) as con:
                self.assertEqual(con.execute("SELECT value FROM meta").fetchall(), [("previous",)])
            fetch_wilma.replace_snapshot(db, data)
            with closing(sqlite3.connect(db)) as con:
                self.assertEqual(con.execute("SELECT value FROM meta").fetchall(), [("new",)])

    def test_empty_message_list_and_failed_fetch_are_distinct(self):
        wilma = Mock()
        wilma.get.return_value = '{"Messages": []}'
        self.assertEqual(fetch_wilma.parse_messages(wilma, {"role": "1"}), [])
        wilma.get.return_value = '{"error": "Login required"}'
        with self.assertRaises(ValueError):
            fetch_wilma.parse_messages(wilma, {"role": "1"})
        wilma.get.side_effect = requests.Timeout
        with self.assertRaises(requests.Timeout):
            fetch_wilma.parse_messages(wilma, {"role": "1"})

    def test_configured_calendar_cannot_fall_back_to_empty_after_fetch_failure(self):
        wilma = Mock()
        child = {"key": "sample"}
        tokens = {"sample": {"ics": "https://calendar.example.invalid/"}}
        self.assertEqual(fetch_wilma.parse_schedule_ics(wilma, child, {}), [])
        wilma.get_url.return_value = "<html>unexpected response</html>"
        with self.assertRaises(ValueError):
            fetch_wilma.parse_schedule_ics(wilma, child, tokens)
        wilma.get_url.side_effect = requests.Timeout
        with self.assertRaises(requests.Timeout):
            fetch_wilma.parse_schedule_ics(wilma, child, tokens)

    def test_failed_fetch_does_not_replace_database(self):
        fake_wilma = Mock()
        with patch.object(fetch_wilma, "load_config", return_value=("https://school.example.invalid", [
            {"key": "sample", "name": "Sample", "role": "1"},
        ], "user", "password")), patch.object(fetch_wilma, "Wilma", return_value=fake_wilma), patch.object(
            fetch_wilma, "parse_messages", side_effect=requests.Timeout
        ), patch.object(fetch_wilma, "replace_snapshot") as replace:
            with self.assertRaises(requests.Timeout):
                fetch_wilma.main()
            replace.assert_not_called()


if __name__ == "__main__":
    unittest.main()
