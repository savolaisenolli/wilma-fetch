#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Hakee lasten tiedot Wilmasta (Visma InSchool) ja tallentaa ne paikallisesti.
Toimii millä tahansa Wilma-instanssilla: koulun osoite ja lapset annetaan
ympäristömuuttujina (WILMA_BASE, WILMA_CHILDREN; ks. .env.example).

Lähteet:
  - Viestit (saapuneet + arkisto)   -> kirjautuneen istunnon HTML
  - Tiedotteet (/news)              -> kirjautuneen istunnon HTML
  - Kokeet (tulevat + menneet)      -> kirjautuneen istunnon HTML
  - Suoritukset (arvosanat)         -> kirjautuneen istunnon HTML
  - Tuntimerkinnät                  -> kirjautuneen istunnon HTML
  - Lukujärjestys                   -> julkinen ICS-token-syöte (ei kirjautumista)

Tallennus:
  - wilma_data.db          (SQLite, kysele helposti)
  - export/<lapsi>.md      (ihmisluettava kooste per lapsi)
  - export/wilma.json      (koko data JSONina)

Asetukset .env-tiedostosta tai ympäristömuuttujista: WILMA_BASE, WILMA_USERNAME,
WILMA_PASSWORD, WILMA_CHILDREN. Skripti ei koskaan tulosta salasanaa.

Aja:   ./.venv/bin/python fetch_wilma.py
"""
import os
import re
import sys
import json
import sqlite3
import traceback
import datetime as dt
from contextlib import closing

import requests
from bs4 import BeautifulSoup

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(HERE, "wilma_data.db")
EXPORT_DIR = os.path.join(HERE, "export")

# Wilma-instanssi ja lapset asetetaan load_config():ssa (ks. .env.example).
# role = selaimen osoiterivin "!04120000" ilman huutomerkkiä.
BASE = ""
CHILDREN = []

# --- Haun laajuus ------------------------------------------------------------
# Tietokanta SÄILYY ajojen välissä: uudet ja muuttuneet rivit päivitetään
# (upsert), vanhat säilyvät. Normaaliajo hakee vain lyhyen ikkunan tuoreimpia
# viestejä/tiedotteita; täyshaku (--full tai WILMA_FULL_SYNC=1) hakee koko
# saatavilla olevan historian kannan alkutäyttöä varten.
FULL_SYNC = (os.environ.get("WILMA_FULL_SYNC", "0") != "0") or ("--full" in sys.argv)

# Inkrementaalinen ikkuna viesteille (päivää taaksepäin). Pieni ikkuna pitää
# Wilma-kuorman kevyenä; jo kannassa olevat viestit säilyvät.
SYNC_DAYS = int(os.environ.get("WILMA_SYNC_DAYS", "3"))
# Täyshaun aloituspäivä (tästä taaksepäin kaikki). Wilma palauttaa vain oikeasti
# olemassa olevat viestit, joten liian varhainenkin päivä on turvallinen.
FULL_START = os.environ.get("WILMA_FULL_START", "2010-01-01")

MSG_START = os.environ.get("WILMA_MSG_START") or (
    FULL_START if FULL_SYNC
    else (dt.date.today() - dt.timedelta(days=SYNC_DAYS)).isoformat()
)
MSG_LIMIT = int(os.environ.get("WILMA_MSG_LIMIT", "0"))

# Montako tiedotetta per lapsi käydään läpi (0 = kaikki listatut). Rungot
# haetaan vain uusille tiedotteille, joten kuorma pysyy pienenä.
NEWS_LIMIT = 0 if FULL_SYNC else int(os.environ.get("WILMA_NEWS_LIMIT", "60"))

# Oppiaineiden koodit -> selkonimet (lukujärjestystä varten)
SUBJECTS = {
    "ai": "Äidinkieli", "ma": "Matematiikka", "ena1": "Englanti", "ena": "Englanti",
    "rua1": "Ruotsi", "rua": "Ruotsi", "eaa2": "Espanja", "mu": "Musiikki",
    "li": "Liikunta", "ku": "Kuvataide", "käs": "Käsityö", "ym": "Ympäristöoppi",
    "et": "Elämänkatsomustieto", "hi": "Historia", "yh": "Yhteiskuntaoppi",
    "ue": "Uskonto", "bi": "Biologia", "ge": "Maantieto", "fy": "Fysiikka",
    "ke": "Kemia", "tt": "Terveystieto", "ok": "Oppilaanohjaus", "vku": "Valinnainen",
}
WEEKDAYS = ["Maanantai", "Tiistai", "Keskiviikko", "Torstai", "Perjantai",
            "Lauantai", "Sunnuntai"]


# --------------------------------------------------------------------------- #
#  Apurit
# --------------------------------------------------------------------------- #
def _read_env_file():
    env = {}
    p = os.path.join(HERE, ".env")
    if os.path.exists(p):
        with open(p, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    for k in ("WILMA_BASE", "WILMA_USERNAME", "WILMA_PASSWORD", "WILMA_CHILDREN"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    return env


def load_config():
    """Palauta (base, children, username, password) .env:stä / ympäristöstä."""
    env = _read_env_file()
    base = (env.get("WILMA_BASE") or "").rstrip("/")
    if not base:
        sys.exit("Aseta WILMA_BASE (esim. https://kaupunki.inschool.fi). Ks. .env.example.")
    if not base.startswith("http"):
        base = "https://" + base

    children = []
    raw = env.get("WILMA_CHILDREN")
    if raw:
        children = json.loads(raw)
    else:
        cp = os.path.join(HERE, "children.json")
        if os.path.exists(cp):
            with open(cp, encoding="utf-8") as fh:
                children = json.load(fh)
    if not children:
        sys.exit("Aseta lapset: WILMA_CHILDREN (JSON) tai children.json. Ks. .env.example.")
    for ch in children:
        ch.setdefault("student", "")

    user = env.get("WILMA_USERNAME")
    pw = env.get("WILMA_PASSWORD")
    if not user or not pw:
        sys.exit("Puuttuu WILMA_USERNAME / WILMA_PASSWORD. Ks. .env.example.")
    return base, children, user, pw


def clean(s):
    return re.sub(r"\s+", " ", (s or "")).strip()


def soup_of(html):
    return BeautifulSoup(html, "lxml")


def _dedup_words(s):
    """Poista peräkkäiset identtiset sanat: '2035 2035' -> '2035'."""
    out = []
    for tok in s.split():
        if not out or out[-1] != tok:
            out.append(tok)
    return " ".join(out)


def _clean_teacher(s):
    """Siisti opettajakenttä: pudota lyhennekoodit (esim. 'MeiMa Meikäläinen Maija'
    -> 'Meikäläinen Maija'; 'ViVi Virtanen Ville/MaMa Mallikas Matti' -> 'Virtanen Ville / Mallikas Matti')."""
    parts = []
    for seg in s.split("/"):
        toks = seg.split()
        while toks and re.search(r"[a-zäö][A-ZÄÖ]", toks[0]):
            toks.pop(0)
        if toks:
            parts.append(" ".join(toks))
    return " / ".join(parts) if parts else s


# --------------------------------------------------------------------------- #
#  Kirjautuminen + haku
# --------------------------------------------------------------------------- #
class Wilma:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": "WilmaFetch/1.0 (local script)"})

    def login(self, user, pw):
        # 1) hae kertakäyttöinen SessionID
        r = self.s.get(BASE + "/index_json", timeout=30)
        r.raise_for_status()
        sid = r.json().get("SessionID")
        if not sid:
            sys.exit("Ei saatu SessionID:tä Wilmasta (/index_json).")
        # 2) lähetä tunnukset
        login_response = self.s.post(
            BASE + "/login",
            data={"Login": user, "Password": pw, "SESSIONID": sid,
                  "submit": "Kirjaudu sisään"},
            timeout=30,
        )
        login_response.raise_for_status()
        # 3) varmista että istunto on auki (nostaa virheen jos saadaan login-sivu)
        self.get_url(BASE + "/", authenticated=True)

    def get(self, role, path):
        url = "%s/!%s%s" % (BASE, role, path)
        return self.get_url(url, authenticated=True)

    def get_url(self, url, *, authenticated=False):
        r = self.s.get(url, timeout=30)
        r.raise_for_status()
        if authenticated and (
            'id="loginForm"' in r.text
            or "Kirjaudu sisään" in r.text and "Kirjaudu ulos" not in r.text
        ):
            raise ValueError("Wilma palautti kirjautumissivun.")
        return r.text


# --------------------------------------------------------------------------- #
#  Osioiden jäsentäjät
# --------------------------------------------------------------------------- #
def parse_messages(w, child, known_ids=None):
    """Viestit JSON-rajapinnasta.
      lista : /messages/list                       -> {"Messages":[...]}
      runko : /messages/<id>?format=json           -> {"messages":[{ContentHtml}]}
    Palauttaa vain UUDET viestit (joita ei vielä ole kannassa); jo tallennetut
    säilyvät eikä niiden runkoa haeta uudestaan. Hakuikkuna: MSG_START."""
    known_ids = known_ids or set()
    out = []
    # Wilma ei enää tue startdate-parametria (sen kanssa vastaus on pelkkä
    # {"Status":200}), joten haetaan koko lista ja rajataan ikkuna asiakaspäässä.
    raw = w.get(child["role"], "/messages/list")
    payload = json.loads(raw)
    if not isinstance(payload, dict) or not isinstance(payload.get("Messages"), list):
        raise ValueError("Viestilista puuttuu Wilman vastauksesta.")
    msgs = payload["Messages"]
    if any(not isinstance(message, dict) for message in msgs):
        raise ValueError("Viestilistassa on virheellinen merkintä.")
    # Inkrementaalisessa ajossa vain tuoreimmat. TimeStamp on muotoa
    # "YYYY-MM-DD HH:MM", joten merkkijonovertailu MSG_STARTiin riittää.
    if not FULL_SYNC:
        msgs = [m for m in msgs if str(m.get("TimeStamp", "")) >= MSG_START]
    # uusin ensin (TimeStamp-järjestys merkkijonona riittää)
    msgs.sort(key=lambda m: m.get("TimeStamp", ""), reverse=True)
    limit = len(msgs) if MSG_LIMIT <= 0 else MSG_LIMIT
    fetched = 0
    for m in msgs:
        mid = str(m.get("Id", ""))
        if mid in known_ids:
            continue  # jo kannassa — säilytetään, ei haeta uudestaan
        rec = {
            "id": mid,
            "folder": str(m.get("Folder", "")),
            "date": m.get("TimeStamp", ""),
            "sender": m.get("Sender", "") or m.get("Senders", ""),
            "subject": m.get("Subject", ""),
            "body": "",
        }
        if fetched < limit:
            dj = json.loads(w.get(child["role"], "/messages/%s?format=json" % rec["id"]))
            messages = dj.get("messages") if isinstance(dj, dict) else None
            if not isinstance(messages, list) or not messages or not isinstance(messages[0], dict):
                raise ValueError("Viesti puuttuu Wilman vastauksesta.")
            dm = messages[0]
            if dm.get("Sender"):
                rec["sender"] = dm["Sender"]
            html = dm.get("ContentHtml", "") or ""
            rec["body"] = clean(soup_of(html).get_text("\n"))[:8000]
            fetched += 1
        out.append(rec)
    return out


NEWS_SIDEBAR = {"Pysyvät tiedotteet", "Viimeaikaiset tiedotteet",
                "Tiedotteet", "Ylläpito tiedottaa"}


def _parse_fi_date(s):
    m = re.search(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b", s or "")
    if not m:
        return None
    try:
        return dt.date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None


def parse_news(w, child, known_ids=None):
    """Tiedotteet: palauttaa vain UUDET tiedotteet (joita ei vielä ole kannassa).
    Jo tallennettujen runkoa ei haeta uudestaan. Otsikko + pvm + runko oikeasta
    artikkelilohkosta (ei sivupalkista), lajitellaan uusin ensin."""
    known_ids = known_ids or set()
    soup = soup_of(w.get(child["role"], "/news"))
    seen = set()
    ids = []
    for a in soup.find_all("a", href=re.compile(r"/news/\d+")):
        nid = re.search(r"/news/(\d+)", a["href"]).group(1)
        if nid not in seen:
            seen.add(nid)
            ids.append(nid)

    out = []
    for nid in ids:
        if nid in known_ids:
            continue  # jo kannassa — säilytetään, ei haeta uudestaan
        if NEWS_LIMIT and len(out) >= NEWS_LIMIT:
            break
        rec = {"id": nid, "title": "", "date": "", "body": ""}
        d = soup_of(w.get(child["role"], "/news/%s" % nid))
        main = d.find(id="main-content") or d.body
        if main is None:
            raise ValueError("Tiedotteen sisältö puuttuu Wilman vastauksesta.")
        for sel in ("nav", "script", "style"):
            for n in main.select(sel):
                n.decompose()
        # Otsikko: ensimmäinen artikkelin h1/h2 joka ei ole sivupalkin otsikko
        cont = None
        for h in main.find_all(["h1", "h2"]):
            t = clean(h.get_text(" "))
            if t and t not in NEWS_SIDEBAR:
                rec["title"] = t
                cont = h
                break
        box = (cont.find_parent(class_="panel-body") if cont else None) or main
        rec["date"] = str(_parse_fi_date(box.get_text(" ")) or "")
        txt = clean(box.get_text("\n"))
        txt = re.sub(r"^\s*Tulostettava versio\s*", "", txt)
        if rec["title"] and txt.startswith(rec["title"]):
            txt = txt[len(rec["title"]):].strip(" -–—:")
        rec["body"] = txt[:8000]
        out.append(rec)

    # Uusin ensin; päivämäärättömät (esim. pysyvät tiedotteet) viimeiseksi.
    out.sort(key=lambda r: r["date"] or "0000-00-00", reverse=True)
    return out


def parse_exams(w, child):
    out = []
    # --- tulevat ---
    soup = soup_of(w.get(child["role"], "/exams/calendar"))
    for t in soup.select("table.table-grey"):
        cells = [clean(td.get_text(" ")) for td in t.find_all(["td", "th"])]
        cells = [c for c in cells if c]
        if not cells:
            continue
        date = next((c for c in cells if re.search(r"\d{1,2}\.\d{1,2}\.\d{4}", c)), "")
        subject = ""
        for i, c in enumerate(cells):
            if c == date and i + 1 < len(cells):
                subject = cells[i + 1]
                break
        teacher = _after_label(cells, "Opettaja")
        details = _after_label(cells, "Kokeen lisätiedot")
        out.append({"status": "tuleva", "date": date, "subject": subject,
                    "teacher": teacher, "details": details, "grade": "", "verbal": ""})
    # --- menneet ---
    soup = soup_of(w.get(child["role"], "/exams/calendar/past"))
    table = soup.find("table", id="examtable")
    if table:
        headers = [clean(th.get_text(" ")) for th in table.select("thead th")]
        for tr in (table.find("tbody") or table).find_all("tr"):
            tds = tr.find_all("td")
            if not tds:
                continue
            vals = [clean(td.get_text(" ")) for td in tds]
            row = dict(zip(headers, vals)) if headers else {}
            out.append({
                "status": "mennyt",
                "date": row.get("Pvm", "") or (vals[1] if len(vals) > 1 else ""),
                "subject": row.get("Koe", "") or (vals[3] if len(vals) > 3 else ""),
                "teacher": row.get("Opettaja", "") or (vals[2] if len(vals) > 2 else ""),
                "details": row.get("Kokeen lisätiedot", ""),
                "grade": row.get("Arvosana", ""),
                "verbal": row.get("Sanallinen arvio", ""),
            })
    return out


def _after_label(cells, label):
    for i, c in enumerate(cells):
        if c == label and i + 1 < len(cells):
            return cells[i + 1]
        if c.startswith(label + " "):
            return c[len(label) + 1:]
    return ""


def parse_grades(w, child):
    out = []
    soup = soup_of(w.get(child["role"], "/gradebook"))
    table = soup.find("table", id="gradebook")
    if not table:
        return out
    for tr in (table.find("tbody") or table).find_all("tr"):
        tds = tr.find_all("td")
        if not tds:
            continue
        vals = [clean(td.get_text(" ")) for td in tds]
        cls = " ".join(tr.get("class") or [])
        level = 1 if "level1" in cls else (2 if "level2" in cls else 0)
        out.append({
            "level": level,
            "name": vals[0] if len(vals) > 0 else "",
            "grade": vals[1] if len(vals) > 1 else "",
            "grade_name": vals[2] if len(vals) > 2 else "",
            "date": vals[3] if len(vals) > 3 else "",
        })
    return out


def parse_attendance(w, child):
    soup = soup_of(w.get(child["role"], "/attendance"))
    main = soup.find(id="main-content") or soup.body
    for sel in ("nav", "script", "style"):
        for n in main.select(sel):
            n.decompose()
    text = clean(main.get_text("\n"))
    marks = []
    for t in main.find_all("table"):
        if "cookie" in " ".join(t.get("class") or []):
            continue
        for tr in t.find_all("tr"):
            tds = tr.find_all("td")
            if tds:
                marks.append([clean(td.get_text(" ")) for td in tds])
    return {"text": text[:4000], "marks": marks}


def parse_schedule_ics(w, child, tokens):
    """Lukujärjestys ICS-token-syötteestä. Palauta tuntilista."""
    info = tokens.get(child["key"])
    if not info or not info.get("ics"):
        return []
    ics = w.get_url(info["ics"])
    lines = ics.strip().splitlines()
    if not lines or lines[0].strip() != "BEGIN:VCALENDAR" or lines[-1].strip() != "END:VCALENDAR":
        raise ValueError("Vastaus ei ole iCalendar-kalenteri.")
    # unfold
    ics = re.sub(r"\r?\n[ \t]", "", ics.replace("\r\n", "\n"))
    out = []
    for block in re.findall(r"BEGIN:VEVENT\n(.*?)END:VEVENT", ics, re.S):
        e = {}
        for line in block.split("\n"):
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            e[k.split(";")[0]] = v
        ds = e.get("DTSTART")
        de = e.get("DTEND")
        if not ds or not de:
            continue
        try:
            sd = dt.datetime.strptime(ds[:15], "%Y%m%dT%H%M%S")
            ed = dt.datetime.strptime(de[:15], "%Y%m%dT%H%M%S")
        except ValueError:
            continue
        summ = clean(e.get("SUMMARY", ""))
        code = re.split(r"[ .]", summ, 1)[0] if summ else ""
        subject = SUBJECTS.get(code, code)
        desc = (e.get("DESCRIPTION", "") or "").replace("\\n", "\n").replace("\\,", ",")
        teacher = ""
        for ln in desc.split("\n"):
            if re.search(r"[a-zäö] [A-ZÄÖ]", ln) and not ln[:3].isdigit():
                teacher = _clean_teacher(clean(ln))
                break
        room = _dedup_words(clean((e.get("LOCATION", "") or "").replace("\\,", ",")))
        until = ""
        rr = e.get("RRULE", "")
        um = re.search(r"UNTIL=(\d{8})", rr)
        if um:
            until = "%s.%s.%s" % (um.group(1)[6:8], um.group(1)[4:6], um.group(1)[:4])
        out.append({
            "weekday": WEEKDAYS[sd.weekday()],
            "weekday_num": sd.weekday(),
            "start": sd.strftime("%H:%M"),
            "end": ed.strftime("%H:%M"),
            "subject_code": code,
            "subject": subject,
            "teacher": teacher,
            "room": room,
            "until": until,
            "every_other_week": "INTERVAL=2" in rr,
        })
    out.sort(key=lambda x: (x["weekday_num"], x["start"]))
    return out


# --------------------------------------------------------------------------- #
#  Tallennus: SQLite  (kanta SÄILYY ajojen välissä)
# --------------------------------------------------------------------------- #
# Kertyvät taulut (messages, news) upsertataan avaimella -> uudet lisätään,
# muuttuneet päivittyvät, vanhat säilyvät. Nykytilataulut (exams, grades,
# lessons, attendance) korvataan per lapsi joka ajolla (Wilma palauttaa ne aina
# täysimääräisinä). Skeemaa muutettaessa SCHEMA_VERSION nostetaan: paikallinen
# kanta rakennetaan silloin uusiksi (auktoritatiivinen historia on D1:ssä).
SCHEMA_VERSION = 2

SCHEMA_SQL = """
CREATE TABLE children (key TEXT PRIMARY KEY, name TEXT, role TEXT, student TEXT);
CREATE TABLE messages (child TEXT, msg_id TEXT, folder TEXT, date TEXT,
                       sender TEXT, subject TEXT, body TEXT,
                       PRIMARY KEY (child, msg_id));
CREATE TABLE news (child TEXT, news_id TEXT, date TEXT, title TEXT, body TEXT,
                   PRIMARY KEY (child, news_id));
CREATE TABLE exams (child TEXT, status TEXT, date TEXT, subject TEXT,
                    teacher TEXT, details TEXT, grade TEXT, verbal TEXT);
CREATE TABLE grades (child TEXT, level INT, name TEXT, grade TEXT,
                     grade_name TEXT, date TEXT);
CREATE TABLE lessons (child TEXT, weekday TEXT, weekday_num INT, start TEXT,
                      end TEXT, subject_code TEXT, subject TEXT, teacher TEXT,
                      room TEXT, until TEXT, every_other_week INT);
CREATE TABLE attendance (child TEXT PRIMARY KEY, text TEXT, marks_json TEXT);
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
"""

CURRENT_STATE_TABLES = ("exams", "grades", "lessons")


def ensure_schema(con):
    """Luo taulut jos puuttuvat. Jos skeemaversio on vanha/puuttuu, rakennetaan
    kanta uusiksi (kertaluonteisesti)."""
    c = con.cursor()
    ver = None
    try:
        row = c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        ver = int(row[0]) if row and str(row[0]).isdigit() else None
    except sqlite3.Error:
        ver = None
    if ver != SCHEMA_VERSION:
        for t in ("children", "messages", "news", "exams", "grades",
                  "lessons", "attendance", "meta"):
            c.execute("DROP TABLE IF EXISTS %s" % t)
        c.executescript(SCHEMA_SQL)
        c.execute("INSERT INTO meta (key, value) VALUES ('schema_version', ?)",
                  (str(SCHEMA_VERSION),))
        con.commit()


def read_known_ids(con):
    """Palauta per lapsi jo tallennetut viesti- ja tiedote-id:t (säilytettävät)."""
    known = {"messages": {}, "news": {}}
    for ch in CHILDREN:
        known["messages"][ch["key"]] = {
            r[0] for r in con.execute(
                "SELECT msg_id FROM messages WHERE child=?", (ch["key"],))}
        known["news"][ch["key"]] = {
            r[0] for r in con.execute(
                "SELECT news_id FROM news WHERE child=?", (ch["key"],))}
    return known


def save_db(con, data):
    c = con.cursor()
    for ch in data["children"]:
        c.execute("INSERT OR REPLACE INTO children VALUES (?,?,?,?)",
                  (ch["key"], ch["name"], ch["role"], ch["student"]))
    for key, d in data["by_child"].items():
        # Nykytilataulut: korvaa tämän lapsen rivit tuoreilla.
        for tbl in CURRENT_STATE_TABLES:
            c.execute("DELETE FROM %s WHERE child=?" % tbl, (key,))
        c.execute("DELETE FROM attendance WHERE child=?", (key,))
        # Kertyvät taulut: upsert (vain uudet rivit tulevat parserilta).
        for m in d["messages"]:
            c.execute("INSERT OR REPLACE INTO messages VALUES (?,?,?,?,?,?,?)",
                      (key, m["id"], m["folder"], m["date"], m["sender"],
                       m["subject"], m["body"]))
        for n in d["news"]:
            c.execute("INSERT OR REPLACE INTO news VALUES (?,?,?,?,?)",
                      (key, n["id"], n["date"], n["title"], n["body"]))
        for e in d["exams"]:
            c.execute("INSERT INTO exams VALUES (?,?,?,?,?,?,?,?)",
                      (key, e["status"], e["date"], e["subject"], e["teacher"],
                       e["details"], e["grade"], e["verbal"]))
        for g in d["grades"]:
            c.execute("INSERT INTO grades VALUES (?,?,?,?,?,?)",
                      (key, g["level"], g["name"], g["grade"], g["grade_name"], g["date"]))
        for l in d["lessons"]:
            c.execute("INSERT INTO lessons VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (key, l["weekday"], l["weekday_num"], l["start"], l["end"],
                       l["subject_code"], l["subject"], l["teacher"], l["room"],
                       l["until"], 1 if l["every_other_week"] else 0))
        a = d["attendance"]
        c.execute("INSERT OR REPLACE INTO attendance VALUES (?,?,?)",
                  (key, a["text"], json.dumps(a["marks"], ensure_ascii=False)))
    c.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", ("last_run", data["fetched_at"]))


def write_db(path, data):
    """Päivitä kanta yhtenä transaktiona (upsert; kanta säilyy). Jos tallennus
    epäonnistuu, edellinen data säilyy koskemattomana."""
    with closing(sqlite3.connect(path)) as con:
        ensure_schema(con)
        with con:
            save_db(con, data)


def load_all(con):
    """Lue koko kannan sisältö (kaikki kertynyt data) vientejä varten."""
    children = [{"key": r[0], "name": r[1], "role": r[2], "student": r[3]}
                for r in con.execute(
                    "SELECT key,name,role,student FROM children ORDER BY key")]
    by_child = {}
    for ch in children:
        k = ch["key"]
        msgs = [{"id": r[0], "folder": r[1], "date": r[2], "sender": r[3],
                 "subject": r[4], "body": r[5]}
                for r in con.execute(
                    "SELECT msg_id,folder,date,sender,subject,body FROM messages "
                    "WHERE child=? ORDER BY date DESC", (k,))]
        news = [{"id": r[0], "date": r[1], "title": r[2], "body": r[3]}
                for r in con.execute(
                    "SELECT news_id,date,title,body FROM news "
                    "WHERE child=? ORDER BY date DESC", (k,))]
        exams = [{"status": r[0], "date": r[1], "subject": r[2], "teacher": r[3],
                  "details": r[4], "grade": r[5], "verbal": r[6]}
                 for r in con.execute(
                    "SELECT status,date,subject,teacher,details,grade,verbal "
                    "FROM exams WHERE child=?", (k,))]
        grades = [{"level": r[0], "name": r[1], "grade": r[2],
                   "grade_name": r[3], "date": r[4]}
                  for r in con.execute(
                    "SELECT level,name,grade,grade_name,date FROM grades "
                    "WHERE child=?", (k,))]
        lessons = [{"weekday": r[0], "weekday_num": r[1], "start": r[2], "end": r[3],
                    "subject_code": r[4], "subject": r[5], "teacher": r[6],
                    "room": r[7], "until": r[8], "every_other_week": bool(r[9])}
                   for r in con.execute(
                    "SELECT weekday,weekday_num,start,end,subject_code,subject,"
                    "teacher,room,until,every_other_week FROM lessons "
                    "WHERE child=? ORDER BY weekday_num,start", (k,))]
        arow = con.execute(
            "SELECT text,marks_json FROM attendance WHERE child=?", (k,)).fetchone()
        attendance = ({"text": arow[0], "marks": json.loads(arow[1] or "[]")}
                      if arow else {"text": "", "marks": []})
        by_child[k] = {"messages": msgs, "news": news, "exams": exams,
                       "grades": grades, "lessons": lessons, "attendance": attendance}
    return children, by_child


# --------------------------------------------------------------------------- #
#  Tallennus: Markdown
# --------------------------------------------------------------------------- #
def write_markdown(child, d, fetched_at):
    L = []
    L.append("# %s — Wilma-kooste" % child["name"])
    L.append("")
    L.append("_Haettu: %s_" % fetched_at)
    L.append("")

    # Lukujärjestys
    L.append("## Lukujärjestys")
    if d["lessons"]:
        cur = None
        for l in d["lessons"]:
            if l["weekday"] != cur:
                cur = l["weekday"]
                L.append("")
                L.append("### %s" % cur)
            extra = []
            if l["room"]:
                extra.append(l["room"])
            if l["teacher"]:
                extra.append(l["teacher"])
            if l["every_other_week"]:
                extra.append("parilliset viikot")
            tail = ("  —  " + ", ".join(extra)) if extra else ""
            L.append("- **%s–%s** %s%s" % (l["start"], l["end"], l["subject"], tail))
    else:
        L.append("_Ei lukujärjestystietoja._")
    L.append("")

    # Kokeet
    L.append("## Kokeet")
    tulevat = [e for e in d["exams"] if e["status"] == "tuleva"]
    menneet = [e for e in d["exams"] if e["status"] == "mennyt"]
    L.append("")
    L.append("### Tulevat")
    if tulevat:
        for e in tulevat:
            L.append("- **%s** — %s" % (e["date"], e["subject"]))
            if e["teacher"]:
                L.append("  - Opettaja: %s" % e["teacher"])
            if e["details"]:
                L.append("  - Lisätiedot: %s" % e["details"])
    else:
        L.append("_Ei tulevia kokeita._")
    L.append("")
    L.append("### Menneet")
    if menneet:
        for e in menneet:
            g = (" — arvosana **%s**" % e["grade"]) if e["grade"] else ""
            L.append("- **%s** — %s%s" % (e["date"], e["subject"], g))
            if e["verbal"]:
                L.append("  - %s" % e["verbal"])
    else:
        L.append("_Ei menneitä kokeita._")
    L.append("")

    # Tuntimerkinnät
    L.append("## Tuntimerkinnät")
    L.append("")
    L.append(d["attendance"]["text"] or "_Ei merkintöjä._")
    if d["attendance"]["marks"]:
        L.append("")
        for row in d["attendance"]["marks"]:
            L.append("- " + " | ".join(row))
    L.append("")

    # Viestit
    L.append("## Viestit")
    if d["messages"]:
        for m in d["messages"]:
            L.append("")
            L.append("### %s" % (m["subject"] or "(ei otsikkoa)"))
            meta = " · ".join(x for x in (m["sender"], m["date"], m["folder"]) if x)
            if meta:
                L.append("_%s_" % meta)
            if m["body"]:
                L.append("")
                L.append(m["body"])
    else:
        L.append("")
        L.append("_Ei viestejä._")
    L.append("")

    # Tiedotteet
    L.append("## Tiedotteet")
    if d["news"]:
        for n in d["news"]:
            L.append("")
            head = "### %s" % n["title"]
            if n["date"]:
                head += "  (%s)" % n["date"]
            L.append(head)
            if n["body"]:
                L.append("")
                L.append(n["body"])
    else:
        L.append("")
        L.append("_Ei tiedotteita._")
    L.append("")

    # Suoritukset
    L.append("## Suoritukset (arvosanat)")
    if d["grades"]:
        for g in d["grades"]:
            if g["level"] == 1:
                L.append("")
                L.append("**%s** %s %s" % (g["name"], g["grade"], g["grade_name"]))
            else:
                parts = [p for p in (g["name"], g["grade"], g["grade_name"], g["date"]) if p]
                L.append("- " + " — ".join(parts))
    else:
        L.append("")
        L.append("_Ei suorituksia._")
    L.append("")

    path = os.path.join(EXPORT_DIR, "%s.md" % child["key"])
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(L))
    return path


# --------------------------------------------------------------------------- #
#  Pääohjelma
# --------------------------------------------------------------------------- #
def main():
    global BASE, CHILDREN
    BASE, CHILDREN, user, pw = load_config()
    tokens = {}
    tp = os.path.join(HERE, "lukujarjestykset.json")
    if os.path.exists(tp):
        with open(tp, encoding="utf-8") as fh:
            tokens = json.load(fh)

    # Lue jo tallennetut id:t ennen hakua (säilytettävät; vältetään turha haku).
    with closing(sqlite3.connect(DB_PATH)) as con:
        ensure_schema(con)
        known = read_known_ids(con)

    w = Wilma()
    print("Kirjaudutaan Wilmaan...")
    w.login(user, pw)
    mode = "TÄYSHAKU (koko historia)" if FULL_SYNC else "inkrementaalinen (%d vrk)" % SYNC_DAYS
    print("Kirjautuminen onnistui. Tila: %s\n" % mode)

    fetched_at = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    data = {"fetched_at": fetched_at, "children": CHILDREN, "by_child": {}}

    for ch in CHILDREN:
        print("Haetaan: %s" % ch["name"])
        d = {}
        print("  - viestit")
        d["messages"] = parse_messages(w, ch, known["messages"].get(ch["key"]))
        print("  - tiedotteet")
        d["news"] = parse_news(w, ch, known["news"].get(ch["key"]))
        print("  - kokeet")
        d["exams"] = parse_exams(w, ch)
        print("  - suoritukset")
        d["grades"] = parse_grades(w, ch)
        print("  - tuntimerkinnät")
        d["attendance"] = parse_attendance(w, ch)
        print("  - lukujärjestys")
        d["lessons"] = parse_schedule_ics(w, ch, tokens)
        data["by_child"][ch["key"]] = d
        print("    uusia viestejä=%d uusia tiedotteita=%d kokeita=%d arvosanoja=%d tunteja=%d"
              % (len(d["messages"]), len(d["news"]), len(d["exams"]),
                 len(d["grades"]), len(d["lessons"])))

    # Tallennus (upsert yhtenä transaktiona; kanta säilyy, virheessä ei muuteta).
    os.makedirs(EXPORT_DIR, exist_ok=True)
    write_db(DB_PATH, data)
    print("\nPäivitetty: %s" % DB_PATH)

    # Viennit koko kannan sisällöstä (ei vain tämän ajon uusista riveistä).
    with closing(sqlite3.connect(DB_PATH)) as con:
        all_children, by_child = load_all(con)
    full = {"fetched_at": fetched_at, "children": all_children, "by_child": by_child}
    with open(os.path.join(EXPORT_DIR, "wilma.json"), "w", encoding="utf-8") as fh:
        json.dump(full, fh, ensure_ascii=False, indent=2)
    print("Tallennettu: %s" % os.path.join(EXPORT_DIR, "wilma.json"))

    for ch in all_children:
        p = write_markdown(ch, by_child[ch["key"]], fetched_at)
        print("Tallennettu: %s" % p)

    print("\nValmis.")


if __name__ == "__main__":
    try:
        main()
    except (requests.RequestException, ValueError, sqlite3.Error) as e:
        # Näytä todellinen syy lokiin (traceback), mutta poistu siististi.
        traceback.print_exc()
        sys.exit("Wilma-haku tai tallennus epäonnistui (%s: %s)."
                 % (type(e).__name__, e))
