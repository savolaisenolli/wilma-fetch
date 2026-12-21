#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
(Valinnainen) Vie paikallisen wilma_data.db:n sisällön Cloudflare D1 -tietokantaan
REST-API:lla. Ajetaan fetch_wilma.py:n jälkeen (esim. GitHub Actionsissa). Jos et
käytä D1:tä, jätä Cloudflare-muuttujat asettamatta — vienti ohitetaan.

D1 SÄILYY ajojen välissä:
  - Kertyvät taulut (messages, news) upsertataan avaimella -> uudet lisätään,
    muuttuneet päivittyvät, vanhat säilyvät.
  - Nykytilataulut (children, exams, grades, lessons, attendance) korvataan
    (tyhjennetään ja kirjoitetaan tämän ajon tuore data).
Skeemaversion vaihtuessa D1:n taulut rakennetaan kerran uusiksi avaimellisina;
tämän jälkeen kanta vain täydentyy. Alkutäyttö tehdään fetch_wilma.py --full.

Ympäristömuuttujat:
  CLOUDFLARE_ACCOUNT_ID   Cloudflare-tilin id
  CLOUDFLARE_API_TOKEN    API-token, jolla on D1:n muokkausoikeus
  D1_DATABASE_ID          D1-tietokannan uuid
"""
import os
import sys
import sqlite3

import requests

ACCOUNT = os.environ.get("CLOUDFLARE_ACCOUNT_ID")
TOKEN = os.environ.get("CLOUDFLARE_API_TOKEN")
DB_ID = os.environ.get("D1_DATABASE_ID")
HERE = os.path.dirname(os.path.abspath(__file__))
LOCAL_DB = os.path.join(HERE, "wilma_data.db")

if not (ACCOUNT and TOKEN and DB_ID):
    print("Cloudflare-muuttujia ei ole asetettu — D1-vienti ohitetaan.")
    sys.exit(0)

API = ("https://api.cloudflare.com/client/v4/accounts/%s/d1/database/%s/query"
       % (ACCOUNT, DB_ID))
HEADERS = {"Authorization": "Bearer %s" % TOKEN, "Content-Type": "application/json"}

SCHEMA_VERSION = 2

# Avaimellinen skeema (sama sarakejärjestys kuin paikallisessa kannassa).
KEYED_SCHEMA = """
DROP TABLE IF EXISTS children;
DROP TABLE IF EXISTS messages;
DROP TABLE IF EXISTS news;
DROP TABLE IF EXISTS exams;
DROP TABLE IF EXISTS grades;
DROP TABLE IF EXISTS lessons;
DROP TABLE IF EXISTS attendance;
DROP TABLE IF EXISTS meta;
CREATE TABLE children (key TEXT PRIMARY KEY, name TEXT, role TEXT, student TEXT);
CREATE TABLE messages (child TEXT, msg_id TEXT, folder TEXT, date TEXT, sender TEXT, subject TEXT, body TEXT, PRIMARY KEY (child, msg_id));
CREATE TABLE news (child TEXT, news_id TEXT, date TEXT, title TEXT, body TEXT, PRIMARY KEY (child, news_id));
CREATE TABLE exams (child TEXT, status TEXT, date TEXT, subject TEXT, teacher TEXT, details TEXT, grade TEXT, verbal TEXT);
CREATE TABLE grades (child TEXT, level INT, name TEXT, grade TEXT, grade_name TEXT, date TEXT);
CREATE TABLE lessons (child TEXT, weekday TEXT, weekday_num INT, start TEXT, end TEXT, subject_code TEXT, subject TEXT, teacher TEXT, room TEXT, until TEXT, every_other_week INT);
CREATE TABLE attendance (child TEXT PRIMARY KEY, text TEXT, marks_json TEXT);
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
"""

# Kertyvät (upsert) vs. korvattavat (tyhjennä + kirjoita) taulut.
UPSERT_TABLES = {"messages", "news", "meta"}
REPLACE_TABLES = ["children", "exams", "grades", "lessons", "attendance"]
INSERT_ORDER = ["children", "messages", "news", "exams", "grades",
                "lessons", "attendance", "meta"]


def d1(sql, params=None, allow_error=False):
    r = requests.post(API, headers=HEADERS,
                      json={"sql": sql, "params": params or []}, timeout=120)
    try:
        j = r.json()
    except ValueError:
        sys.exit("D1 ei palauttanut JSONia (HTTP %s)." % r.status_code)
    if not j.get("success"):
        if allow_error:
            return j
        sys.exit("D1-virhe: %s" % j.get("errors"))
    return j


def d1_schema_version():
    j = d1("SELECT value AS v FROM meta WHERE key='schema_version'", allow_error=True)
    try:
        rows = j["result"][0]["results"]
        return int(rows[0]["v"]) if rows else 0
    except (KeyError, IndexError, TypeError, ValueError):
        return 0


def ensure_d1_schema():
    """Rakenna avaimellinen skeema kerran, jos versio on vanha/puuttuu."""
    if d1_schema_version() != SCHEMA_VERSION:
        print("Rakennetaan D1-skeema uusiksi (versio %d)..." % SCHEMA_VERSION)
        d1(KEYED_SCHEMA)


def insert_table(con, table, upsert=False):
    cur = con.execute("SELECT * FROM %s" % table)
    cols = [d[0] for d in cur.description]
    rows = cur.fetchall()
    if not rows:
        return 0
    verb = "INSERT OR REPLACE INTO" if upsert else "INSERT INTO"
    placeholder = "(" + ",".join("?" * len(cols)) + ")"
    # D1 sallii enintään ~100 sidottua muuttujaa per kysely -> rajaa rivimäärä.
    max_rows = max(1, 100 // len(cols))
    total = 0
    batch, size = [], 0

    def flush():
        nonlocal batch, size, total
        if not batch:
            return
        sql = ("%s %s (%s) VALUES %s"
               % (verb, table, ",".join(cols), ",".join([placeholder] * len(batch))))
        params = []
        for r in batch:
            params.extend(r)
        d1(sql, params)
        total += len(batch)
        batch, size = [], 0

    for row in rows:
        row = list(row)
        batch.append(row)
        size += sum(len(str(x)) for x in row)
        if len(batch) >= max_rows or size >= 45000:
            flush()
    flush()
    return total


def main():
    if not os.path.exists(LOCAL_DB):
        sys.exit("Ei löydy %s — aja ensin fetch_wilma.py." % LOCAL_DB)
    con = sqlite3.connect(LOCAL_DB)
    ensure_d1_schema()
    # Korvattavat taulut: tyhjennä ennen kirjoitusta.
    for t in REPLACE_TABLES:
        d1("DELETE FROM %s" % t)
    for t in INSERT_ORDER:
        n = insert_table(con, t, upsert=(t in UPSERT_TABLES))
        print("  %-12s %d riviä (%s)" % (t, n, "upsert" if t in UPSERT_TABLES else "korvaa"))
    con.close()
    print("Valmis — data viety D1:een.")


if __name__ == "__main__":
    main()
