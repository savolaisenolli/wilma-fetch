import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import fetch_wilma

CH = {"key": "a", "name": "A", "role": "1", "student": "1"}

# Ikkuna, joka pitää kaikki merkinnät (full) -> testit kohdistuvat known-id-logiikkaan.
WIN = fetch_wilma.SyncWindow(full=True, start="2010-01-01")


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

    def test_all_sections_roundtrip(self):
        # Jokaisen osion to_row/from_row-muunnos säilyy kannan läpi (rekisterin vartija).
        with tempfile.TemporaryDirectory() as folder:
            db = str(Path(folder) / "w.db")
            with patch.object(fetch_wilma, "CHILDREN", [CH]):
                d = {
                    "messages": [_msg("1")],
                    "news": [{"id": "7", "date": "2026-12-02", "title": "T", "body": "B"}],
                    "exams": [{"status": "tuleva", "date": "2026-12-10", "subject": "Ma",
                               "teacher": "", "details": "", "grade": "", "verbal": ""}],
                    "grades": [{"level": 1, "name": "Ma", "grade": "9",
                                "grade_name": "kiitettävä", "date": "2026-12-01"}],
                    "lessons": [{"weekday": "Maanantai", "weekday_num": 0, "start": "08:00",
                                 "end": "09:00", "subject_code": "ma", "subject": "Matematiikka",
                                 "teacher": "Ope", "room": "A1", "until": "",
                                 "every_other_week": True}],
                    "attendance": {"text": "ok", "marks": [["a", "b"]]},
                }
                fetch_wilma.write_db(db, _data({"a": d}))
                with closing(sqlite3.connect(db)) as con:
                    children, by_child = fetch_wilma.load_all(con)
            got = by_child["a"]
            self.assertEqual(children[0]["key"], "a")
            self.assertEqual(got["messages"][0]["id"], "1")
            self.assertEqual(got["news"][0]["id"], "7")
            self.assertEqual(got["exams"][0]["subject"], "Ma")
            self.assertEqual(got["grades"][0]["grade"], "9")
            self.assertEqual(got["lessons"][0]["every_other_week"], True)  # bool säilyy
            self.assertEqual(got["attendance"]["marks"], [["a", "b"]])


class ParseTests(unittest.TestCase):
    def test_messages_empty_list_is_success(self):
        w = Mock()
        w.get_json.return_value = {"Messages": []}
        self.assertEqual(fetch_wilma.parse_messages(w, {"role": "1"}, WIN), [])

    def test_messages_malformed_raises(self):
        w = Mock()
        w.get_json.return_value = {"error": "Login required"}
        with self.assertRaises(ValueError):
            fetch_wilma.parse_messages(w, {"role": "1"}, WIN)

    def test_messages_timeout_raises(self):
        w = Mock()
        w.get_json.side_effect = requests.Timeout
        with self.assertRaises(requests.Timeout):
            fetch_wilma.parse_messages(w, {"role": "1"}, WIN)

    def test_known_message_id_is_skipped(self):
        w = Mock()
        w.get_json.return_value = {"Messages": [
            {"Id": 5, "TimeStamp": "2026-12-01 10:00", "Subject": "S"}]}
        # id 5 jo kannassa -> ei runkohakua, palautetaan tyhjä
        self.assertEqual(
            fetch_wilma.parse_messages(w, {"role": "1"}, WIN, known_ids={"5"}), [])
        self.assertEqual(w.get_json.call_count, 1)  # vain lista, ei runkohakua

    def test_incremental_window_filters_old_messages(self):
        w = Mock()
        w.get_json.side_effect = [
            {"Messages": [
                {"Id": 1, "TimeStamp": "2026-12-28 09:00", "Subject": "uusi"},
                {"Id": 2, "TimeStamp": "2026-01-01 09:00", "Subject": "vanha"}]},
            {"messages": [{"Id": 1, "ContentHtml": "<p>hei</p>", "Sender": "Ope"}]},
        ]
        win = fetch_wilma.SyncWindow(full=False, start="2026-12-20")
        out = fetch_wilma.parse_messages(w, {"role": "1"}, win)
        self.assertEqual([m["id"] for m in out], ["1"])  # vanha jää ikkunan ulkopuolelle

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
