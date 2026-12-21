#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Hakee lasten tiedot Wilmasta (Visma InSchool) ja tallentaa ne paikallisesti.

Toimii millä tahansa Wilma-instanssilla: aseta koulusi Wilma-osoite ja lapset
ympäristömuuttujina (ks. .env.example). Skripti hakee datan suoraan HTTP:llä
(ei pyöritä selainta) ja jäsentää Wilman sivut.

Lähteet:
  - Viestit (saapuneet + arkisto)   -> kirjautuneen istunnon JSON-rajapinta
  - Tiedotteet (/news)              -> kirjautuneen istunnon HTML
  - Kokeet (tulevat + menneet)      -> kirjautuneen istunnon HTML
  - Suoritukset (arvosanat)         -> kirjautuneen istunnon HTML
  - Tuntimerkinnät                  -> kirjautuneen istunnon HTML
  - Lukujärjestys                   -> julkinen ICS-token-syöte (ei kirjautumista)

Tallennus:
  - wilma_data.db          (SQLite, kysele helposti)
  - export/<lapsi>.md      (ihmisluettava kooste per lapsi)
  - export/wilma.json      (koko data JSONina)

Asetukset luetaan .env-tiedostosta (samassa kansiossa) tai ympäristömuuttujista:
  WILMA_BASE      Wilma-instanssin osoite, esim. https://kaupunki.inschool.fi
  WILMA_USERNAME  Wilma-tunnus
  WILMA_PASSWORD  Wilma-salasana
  WILMA_CHILDREN  JSON-lista lapsista (tai tiedosto children.json)
Skripti ei koskaan tulosta salasanaa.

Aja:   ./.venv/bin/python fetch_wilma.py
"""
import os
import re
import sys
import json
import sqlite3
import datetime as dt
from contextlib import closing

import requests
from bs4 import BeautifulSoup

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(HERE, "wilma_data.db")
EXPORT_DIR = os.path.join(HERE, "export")

# Asetetaan load_config():ssa .env / ympäristömuuttujista.
BASE = ""
CHILDREN = []

# Montako tiedotetta per lapsi haetaan koko tekstillä (0 = kaikki).
NEWS_LIMIT = int(os.environ.get("WILMA_NEWS_LIMIT", "60"))

# Viestit: kuinka monta kuukautta taaksepäin haetaan (oletus 6 kk) ja monenko
# viestin runko haetaan (0 = kaikki jaksolta). Metatiedot haetaan aina kaikista.
MSG_MONTHS = int(os.environ.get("WILMA_MSG_MONTHS", "6"))
MSG_START = os.environ.get(
    "WILMA_MSG_START",
    (dt.date.today() - dt.timedelta(days=MSG_MONTHS * 31)).isoformat(),
)
MSG_LIMIT = int(os.environ.get("WILMA_MSG_LIMIT", "0"))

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
#  Asetukset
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
    # Ympäristömuuttujat menevät .env:n edelle.
    for k in ("WILMA_BASE", "WILMA_USERNAME", "WILMA_PASSWORD", "WILMA_CHILDREN"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    return env


def load_config():
    """Palauta (base, children, username, password)."""
    env = _read_env_file()

    base = (env.get("WILMA_BASE") or "").rstrip("/")
    if not base:
        sys.exit("Aseta WILMA_BASE (esim. https://kaupunki.inschool.fi). Ks. .env.example.")
    if not base.startswith("http"):
        base = "https://" + base

    children = None
    ch_json = env.get("WILMA_CHILDREN")
    if ch_json:
        try:
            children = json.loads(ch_json)
        except ValueError:
            sys.exit("WILMA_CHILDREN ei ole kelvollista JSONia.")
    else:
        cf = os.path.join(HERE, "children.json")
        if os.path.exists(cf):
            children = json.load(open(cf, encoding="utf-8"))
    if not children:
        sys.exit(
            "Aseta WILMA_CHILDREN (JSON-lista) tai luo children.json "
            "(ks. children.example.json)."
        )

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
    """Siisti opettajakenttä: pudota lyhennekoodit alusta. Esim.
    'MeMa Meikäläinen Matti' -> 'Meikäläinen Matti';
    'MeMa Meikäläinen Matti/ViVi Virtanen Vilma' -> 'Meikäläinen Matti / Virtanen Vilma'."""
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
            sys.exit("Ei saatu SessionID:tä Wilmasta (/index_json). Tarkista WILMA_BASE.")
        # 2) lähetä tunnukset
        login_response = self.s.post(
            BASE + "/login",
            data={"Login": user, "Password": pw, "SESSIONID": sid,
                  "submit": "Kirjaudu sisään"},
            timeout=30,
        )
        login_response.raise_for_status()
        # 3) varmista että istunto on auki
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
def parse_messages(w, child):
    """Viestit JSON-rajapinnasta.
      lista : /messages/list?startdate=YYYY-MM-DD  -> {"Messages":[...]}
      runko : /messages/<id>?format=json           -> {"messages":[{ContentHtml}]}
    Metatiedot haetaan kaikista; runko tuoreimmista MSG_LIMIT-viestistä."""
    out = []
    raw = w.get(child["role"], "/messages/list?startdate=%s" % MSG_START)
    payload = json.loads(raw)
    if not isinstance(payload, dict) or not isinstance(payload.get("Messages"), list):
        raise ValueError("Viestilista puuttuu Wilman vastauksesta.")
    msgs = payload["Messages"]
    if any(not isinstance(message, dict) for message in msgs):
        raise ValueError("Viestilistassa on virheellinen merkintä.")
    # uusin ensin (TimeStamp on ISO-muotoinen, joten merkkijonolajittelu riittää)
    msgs.sort(key=lambda m: m.get("TimeStamp", ""), reverse=True)
    limit = len(msgs) if MSG_LIMIT <= 0 else MSG_LIMIT
    for i, m in enumerate(msgs):
        rec = {
            "id": str(m.get("Id", "")),
            "folder": str(m.get("Folder", "")),
            "date": m.get("TimeStamp", ""),
            "sender": m.get("Sender", "") or m.get("Senders", ""),
            "subject": m.get("Subject", ""),
            "body": "",
        }
        if i < limit:
            dj = json.loads(w.get(child["role"], "/messages/%s?format=json" % rec["id"]))
            messages = dj.get("messages") if isinstance(dj, dict) else None
            if not isinstance(messages, list) or not messages or not isinstance(messages[0], dict):
                raise ValueError("Viesti puuttuu Wilman vastauksesta.")
            dm = messages[0]
            if dm.get("Sender"):
                rec["sender"] = dm["Sender"]
            html = dm.get("ContentHtml", "") or ""
            rec["body"] = clean(soup_of(html).get_text("\n"))[:8000]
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


def parse_news(w, child):
    """Tiedotteet: haetaan jokaisen tiedotteen sivu, otsikko + pvm + runko
    oikeasta artikkelilohkosta (ei sivupalkista), lajitellaan uusin ensin."""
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
    if NEWS_LIMIT > 0:
        out = out[:NEWS_LIMIT]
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
#  Tallennus: SQLite
# --------------------------------------------------------------------------- #
def init_db(con):
    c = con.cursor()
    c.executescript("""
    BEGIN IMMEDIATE;
    DROP TABLE IF EXISTS children;
    DROP TABLE IF EXISTS messages;
    DROP TABLE IF EXISTS news;
    DROP TABLE IF EXISTS exams;
    DROP TABLE IF EXISTS grades;
    DROP TABLE IF EXISTS lessons;
    DROP TABLE IF EXISTS attendance;
    DROP TABLE IF EXISTS meta;
    CREATE TABLE children (key TEXT, name TEXT, role TEXT, student TEXT);
    CREATE TABLE messages (child TEXT, folder TEXT, msg_id TEXT, date TEXT,
                           sender TEXT, subject TEXT, body TEXT);
    CREATE TABLE news (child TEXT, news_id TEXT, date TEXT, title TEXT, body TEXT);
    CREATE TABLE exams (child TEXT, status TEXT, date TEXT, subject TEXT,
                        teacher TEXT, details TEXT, grade TEXT, verbal TEXT);
    CREATE TABLE grades (child TEXT, level INT, name TEXT, grade TEXT,
                         grade_name TEXT, date TEXT);
    CREATE TABLE lessons (child TEXT, weekday TEXT, weekday_num INT, start TEXT,
                          end TEXT, subject_code TEXT, subject TEXT, teacher TEXT,
                          room TEXT, until TEXT, every_other_week INT);
    CREATE TABLE attendance (child TEXT, text TEXT, marks_json TEXT);
    CREATE TABLE meta (key TEXT, value TEXT);
    """)


def save_db(con, data):
    c = con.cursor()
    for ch in data["children"]:
        c.execute("INSERT INTO children VALUES (?,?,?,?)",
                  (ch["key"], ch["name"], ch["role"], ch.get("student", "")))
    for key, d in data["by_child"].items():
        for m in d["messages"]:
            c.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,?)",
                      (key, m["folder"], m["id"], m["date"], m["sender"],
                       m["subject"], m["body"]))
        for n in d["news"]:
            c.execute("INSERT INTO news VALUES (?,?,?,?,?)",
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
        c.execute("INSERT INTO attendance VALUES (?,?,?)",
                  (key, a["text"], json.dumps(a["marks"], ensure_ascii=False)))
    c.execute("INSERT INTO meta VALUES (?,?)", ("last_run", data["fetched_at"]))


def replace_snapshot(path, data):
    with closing(sqlite3.connect(path)) as con, con:
        init_db(con)
        save_db(con, data)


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
        tokens = json.load(open(tp, encoding="utf-8"))

    w = Wilma()
    print("Kirjaudutaan Wilmaan...")
    w.login(user, pw)
    print("Kirjautuminen onnistui.\n")

    fetched_at = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    data = {"fetched_at": fetched_at, "children": CHILDREN, "by_child": {}}

    for ch in CHILDREN:
        print("Haetaan: %s" % ch["name"])
        d = {}
        print("  - viestit")
        d["messages"] = parse_messages(w, ch)
        print("  - tiedotteet")
        d["news"] = parse_news(w, ch)
        print("  - kokeet")
        d["exams"] = parse_exams(w, ch)
        print("  - suoritukset")
        d["grades"] = parse_grades(w, ch)
        print("  - tuntimerkinnät")
        d["attendance"] = parse_attendance(w, ch)
        print("  - lukujärjestys")
        d["lessons"] = parse_schedule_ics(w, ch, tokens)
        data["by_child"][ch["key"]] = d
        print("    viestejä=%d tiedotteita=%d kokeita=%d arvosanoja=%d tunteja=%d"
              % (len(d["messages"]), len(d["news"]), len(d["exams"]),
                 len(d["grades"]), len(d["lessons"])))

    # Tallennus
    os.makedirs(EXPORT_DIR, exist_ok=True)
    replace_snapshot(DB_PATH, data)
    print("\nTallennettu: %s" % DB_PATH)

    with open(os.path.join(EXPORT_DIR, "wilma.json"), "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    print("Tallennettu: %s" % os.path.join(EXPORT_DIR, "wilma.json"))

    for ch in CHILDREN:
        p = write_markdown(ch, data["by_child"][ch["key"]], fetched_at)
        print("Tallennettu: %s" % p)

    print("\nValmis.")


if __name__ == "__main__":
    try:
        main()
    except (requests.RequestException, ValueError, sqlite3.Error):
        sys.exit("Wilma-haku tai tallennus epäonnistui. Tarkista yhteys ja asetukset.")
