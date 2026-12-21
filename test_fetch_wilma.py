import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import fetch_wilma

CH = {"key": "a", "name": "A", "role": "1", "student": "1"}


def _child_data(messages=None, news=None, exams=None):
    return {"messages": messages or [], "news": news or [], "exams": exams or [],
            "grades": [], "lessons": [], "attendance": {"text": "", "marks": []}}


def _msg(mid, body="runko"):
    return {"id": mid, "folder": "1", "date": "2026-12-01T10:00",
            "sender": "Opettaja", "subject": "Aihe", "body": body}


def _data(by_child, fetched_at="t"):
    return {"fetched_at": fetched_at, "children": [CH], "by_child": by_child}


class SchemaUpsertTests(unittest.TestCase):
    def test_db_persists_and_accumulates_messages(self):
        with tempfile.TemporaryDirectory() as folder:
            db = str(Path(folder) / "w.db")
            with patch.object(fetch_wilma, "CHILDREN", [CH]):
                fetch_wilma.write_db(db, _data({"a": _child_data(messages=[_msg("1")])}))
                fetch_wilma.write_db(db, _data({"a": _child_data(messages=[_msg("2")])}))
                with closing(sqlite3.connect(db)) as con:
                    ids = {r[0] for r in con.execute("SELECT msg_id FROM messages WHERE child='a'")}
            self.assertEqual(ids, {"1", "2"})  # vanha säilyi, uusi lisättiin

    def test_failed_write_preserves_previous_data(self):
        with tempfile.TemporaryDirectory() as folder:
            db = str(Path(folder) / "w.db")
            with patch.object(fetch_wilma, "CHILDREN", [CH]):
                fetch_wilma.write_db(db, _data({"a": _child_data(messages=[_msg("1")])}))
                with patch.object(fetch_wilma, "save_db", side_effect=sqlite3.OperationalError):
                    with self.assertRaises(sqlite3.OperationalError):
                        fetch_wilma.write_db(db, _data({"a": _child_data(messages=[_msg("2")])}))
                with closing(sqlite3.connect(db)) as con:
                    ids = {r[0] for r in con.execute("SELECT msg_id FROM messages WHERE child='a'")}
            self.assertEqual(ids, {"1"})  # epäonnistunut ajo ei muuttanut kantaa

    def test_current_state_table_replaced_not_duplicated(self):
        with tempfile.TemporaryDirectory() as folder:
            db = str(Path(folder) / "w.db")
            with patch.object(fetch_wilma, "CHILDREN", [CH]):
                ex_a = {"status": "tuleva", "date": "2026-12-10", "subject": "Ma",
                        "teacher": "", "details": "", "grade": "", "verbal": ""}
                fetch_wilma.write_db(db, _data({"a": _child_data(exams=[ex_a])}))
                ex_b = dict(ex_a, status="mennyt", grade="9")
                fetch_wilma.write_db(db, _data({"a": _child_data(exams=[ex_b])}))
                with closing(sqlite3.connect(db)) as con:
                    rows = con.execute("SELECT status,grade FROM exams WHERE child='a'").fetchall()
            self.assertEqual(rows, [("mennyt", "9")])  # korvattu, ei kahta riviä


class ParseTests(unittest.TestCase):
    def test_messages_empty_list_is_success(self):
        w = Mock()
        w.get.return_value = '{"Messages": []}'
        self.assertEqual(fetch_wilma.parse_messages(w, {"role": "1"}), [])

    def test_messages_malformed_raises(self):
        w = Mock()
        w.get.return_value = '{"error": "Login required"}'
        with self.assertRaises(ValueError):
            fetch_wilma.parse_messages(w, {"role": "1"})

    def test_messages_timeout_raises(self):
        w = Mock()
        w.get.side_effect = requests.Timeout
        with self.assertRaises(requests.Timeout):
            fetch_wilma.parse_messages(w, {"role": "1"})

    def test_known_message_id_is_skipped(self):
        w = Mock()
        w.get.return_value = '{"Messages":[{"Id":5,"TimeStamp":"2026-12-01T10:00","Subject":"S"}]}'
        # id 5 jo kannassa -> ei runkohakua, palautetaan tyhjä
        self.assertEqual(fetch_wilma.parse_messages(w, {"role": "1"}, known_ids={"5"}), [])
        self.assertEqual(w.get.call_count, 1)  # vain lista, ei runkohakua

    def test_calendar_bad_response_raises(self):
        w = Mock()
        child = {"key": "sample"}
        tokens = {"sample": {"ics": "https://calendar.example.invalid/"}}
        self.assertEqual(fetch_wilma.parse_schedule_ics(w, child, {}), [])
        w.get_url.return_value = "<html>unexpected</html>"
        with self.assertRaises(ValueError):
            fetch_wilma.parse_schedule_ics(w, child, tokens)
        w.get_url.side_effect = requests.Timeout
        with self.assertRaises(requests.Timeout):
            fetch_wilma.parse_schedule_ics(w, child, tokens)


class MainTests(unittest.TestCase):
    def test_failed_fetch_does_not_write_db(self):
        with tempfile.TemporaryDirectory() as folder:
            db = str(Path(folder) / "w.db")
            with patch.object(fetch_wilma, "DB_PATH", db), \
                    patch.object(fetch_wilma, "CHILDREN", [CH]), \
                    patch.object(fetch_wilma, "load_config",
                                 return_value=("https://x.inschool.fi", [CH], "u", "p")), \
                    patch.object(fetch_wilma, "Wilma", return_value=Mock()), \
                    patch.object(fetch_wilma, "parse_messages", side_effect=requests.Timeout), \
                    patch.object(fetch_wilma, "write_db") as wdb:
                with self.assertRaises(requests.Timeout):
                    fetch_wilma.main()
                wdb.assert_not_called()


if __name__ == "__main__":
    unittest.main()
