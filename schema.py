# -*- coding: utf-8 -*-
"""
Kannan skeeman YKSI omistaja.

Taulujen sarakkeet, tyypit, avaimet ja päivitystapa määritellään tässä KERRAN.
fetch_wilma.py (luonti, tallennus, luku) ja upload_d1.py (D1-vienti) johtavat
kaikki CREATE-, INSERT- ja SELECT-lauseensa näistä määrittelyistä. Siten uusi
sarake lisätään vain yhteen paikkaan, eikä positionaalisia "(?,?,...)"-bugeja
synny, kun INSERTin arvot kootaan aina sarakelistan järjestyksessä.

Päivitystapa (mode):
  "upsert"  -> INSERT OR REPLACE (avaimella): uudet lisätään, vanhat säilyvät.
  "replace" -> rivit tyhjennetään ja kirjoitetaan tuoreina joka ajolla.
"""

SCHEMA_VERSION = 2  # Sama kuin ennen keskitystä: sarakkeet eivät muutu.


class Table:
    """Yhden taulun muoto: sarakkeet (nimi + tyyppi), pääavain ja päivitystapa."""

    def __init__(self, name, cols, pk=(), mode="replace"):
        self.name = name
        self.cols = list(cols)       # [(column_name, sql_type), ...]
        self.pk = list(pk)           # [column_name, ...]
        self.mode = mode             # "upsert" | "replace"

    @property
    def columns(self):
        return [c for c, _ in self.cols]

    def create_sql(self):
        defs = ["%s %s" % (c, t) for c, t in self.cols]
        if self.pk:
            defs.append("PRIMARY KEY (%s)" % ", ".join(self.pk))
        return "CREATE TABLE %s (%s);" % (self.name, ", ".join(defs))

    def insert_sql(self):
        verb = "INSERT OR REPLACE INTO" if self.mode == "upsert" else "INSERT INTO"
        ph = ",".join("?" * len(self.columns))
        return "%s %s (%s) VALUES (%s)" % (
            verb, self.name, ",".join(self.columns), ph)

    def select_sql(self, where=None, order=None):
        sql = "SELECT %s FROM %s" % (",".join(self.columns), self.name)
        if where:
            sql += " WHERE %s" % where
        if order:
            sql += " ORDER BY %s" % order
        return sql

    def row(self, values):
        """Arvodictistä (sarake -> arvo) monikko sarakejärjestyksessä.
        Puuttuva sarake nostaa KeyErrorin heti — ei hiljaista väärää järjestystä."""
        return tuple(values[c] for c in self.columns)


# Taulut INSERT-järjestyksessä (sama kuin aiemmin).
TABLES = [
    Table("children",
          [("key", "TEXT"), ("name", "TEXT"), ("role", "TEXT"), ("student", "TEXT")],
          pk=["key"], mode="upsert"),
    Table("messages",
          [("child", "TEXT"), ("msg_id", "TEXT"), ("folder", "TEXT"), ("date", "TEXT"),
           ("sender", "TEXT"), ("subject", "TEXT"), ("body", "TEXT")],
          pk=["child", "msg_id"], mode="upsert"),
    Table("news",
          [("child", "TEXT"), ("news_id", "TEXT"), ("date", "TEXT"), ("title", "TEXT"),
           ("body", "TEXT")],
          pk=["child", "news_id"], mode="upsert"),
    Table("exams",
          [("child", "TEXT"), ("status", "TEXT"), ("date", "TEXT"), ("subject", "TEXT"),
           ("teacher", "TEXT"), ("details", "TEXT"), ("grade", "TEXT"), ("verbal", "TEXT")],
          mode="replace"),
    Table("grades",
          [("child", "TEXT"), ("level", "INT"), ("name", "TEXT"), ("grade", "TEXT"),
           ("grade_name", "TEXT"), ("date", "TEXT")],
          mode="replace"),
    Table("lessons",
          [("child", "TEXT"), ("weekday", "TEXT"), ("weekday_num", "INT"), ("start", "TEXT"),
           ("end", "TEXT"), ("subject_code", "TEXT"), ("subject", "TEXT"), ("teacher", "TEXT"),
           ("room", "TEXT"), ("until", "TEXT"), ("every_other_week", "INT")],
          mode="replace"),
    Table("attendance",
          [("child", "TEXT"), ("text", "TEXT"), ("marks_json", "TEXT")],
          pk=["child"], mode="replace"),
    Table("meta",
          [("key", "TEXT"), ("value", "TEXT")],
          pk=["key"], mode="upsert"),
]

TABLE = {t.name: t for t in TABLES}

UPSERT_TABLES = {t.name for t in TABLES if t.mode == "upsert"}
REPLACE_TABLES = [t.name for t in TABLES if t.mode == "replace"]
INSERT_ORDER = [t.name for t in TABLES]


def create_sql():
    """CREATE TABLE -skripti kaikille tauluille."""
    return "\n".join(t.create_sql() for t in TABLES)


def drop_create_sql():
    """DROP + CREATE kaikille tauluille (skeeman kertaluontoinen uudelleenrakennus)."""
    drops = "\n".join("DROP TABLE IF EXISTS %s;" % t.name for t in TABLES)
    return drops + "\n" + create_sql()
