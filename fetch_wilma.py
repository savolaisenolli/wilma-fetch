#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Hakee lasten tiedot Wilmasta (Visma InSchool) ja tallentaa ne paikallisesti.
Toimii millä tahansa Wilma-instanssilla: koulun osoite ja lapset annetaan
ympäristömuuttujina (WILMA_BASE, WILMA_CHILDREN; ks. .env.example).

Lähteet:
  - Viestit (saapuneet + arkisto)   -> kirjautuneen istunnon JSON
  - Tiedotteet (/news)              -> kirjautuneen istunnon HTML
  - Kokeet (tulevat + menneet)      -> kirjautuneen istunnon HTML
  - Suoritukset (arvosanat)         -> kirjautuneen istunnon HTML
  - Tuntimerkinnät                  -> kirjautuneen istunnon HTML
  - Lukujärjestys                   -> julkinen ICS-token-syöte (ei kirjautumista)

Tallennus:
  - wilma_data.db          (SQLite, kysele helposti)
  - export/<lapsi>.md      (ihmisluettava kooste per lapsi)
  - export/wilma.json      (koko data JSONina)

Rakenne:
  - schema.py   omistaa taulujen muodon (yksi paikka sarakkeille).
  - SyncWindow  omistaa hakuikkunan (täys- vai inkrementaalihaku, mistä alkaen).
  - Wilma       hoitaa kirjautumisen ja tarjoaa get_json / get_soup -rajapinnan.
  - SECTIONS    sitoo kunkin osion (parseri + taulu + rivimuunnokset) yhteen,
                ja koko putki (haku, tallennus, luku, vienti) iteroi sitä.

Asetukset .env-tiedostosta tai ympäristömuuttujista: WILMA_BASE, WILMA_USERNAME,
WILMA_PASSWORD, WILMA_CHILDREN. Skripti ei koskaan tulosta salasanaa.

Aja:   ./.venv/bin/python fetch_wilma.py          (inkrementaalinen)
       ./.venv/bin/python fetch_wilma.py --full   (koko historia)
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

import schema

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(HERE, "wilma_data.db")
EXPORT_DIR = os.path.join(HERE, "export")

# Wilma-instanssi ja lapset asetetaan load_config():ssa (ks. .env.example).
# role = selaimen osoiterivin "!04120000" ilman huutomerkkiä.
BASE = ""
CHILDREN = []

# Kuinka monta viestin/tiedotteen runkoa haetaan (0 = kaikki ikkunaan osuvat).
MSG_LIMIT = int(os.environ.get("WILMA_MSG_LIMIT", "0"))
# Montako tiedotetta per lapsi käydään läpi inkrementaaliajossa (0 = kaikki).
NEWS_LIMIT = int(os.environ.get("WILMA_NEWS_LIMIT", "60"))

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
#  Hakuikkuna: täys- vai inkrementaalihaku, ja mistä päivästä alkaen
# --------------------------------------------------------------------------- #
class SyncWindow:
    """Omistaa haun laajuuden yhdessä paikassa.

    Tietokanta säilyy ajojen välissä (upsert); normaaliajo hakee vain lyhyen
    ikkunan tuoreimpia merkintöjä, täyshaku koko saatavilla olevan historian.
    keep(timestamp) kertoo, kuuluuko aikaleimallinen merkintä ikkunaan.
    """

    def __init__(self, full, start):
        self.full = full
        self.start = start  # "YYYY-MM-DD"

    def keep(self, timestamp):
        # TimeStamp on muotoa "YYYY-MM-DD HH:MM", joten merkkijonovertailu riittää.
        if self.full:
            return True
        return str(timestamp or "") >= self.start

    @property
    def mode_text(self):
        return ("TÄYSHAKU (koko historia)" if self.full
                else "inkrementaalinen (alkaen %s)" % self.start)

    @classmethod
    def from_env(cls, argv=None, env=None):
        env = os.environ if env is None else env
        argv = sys.argv if argv is None else argv
        full = (env.get("WILMA_FULL_SYNC", "0") != "0") or ("--full" in argv)
        sync_days = int(env.get("WILMA_SYNC_DAYS", "3"))
        full_start = env.get("WILMA_FULL_START", "2010-01-01")
        start = env.get("WILMA_MSG_START") or (
            full_start if full
            else (dt.date.today() - dt.timedelta(days=sync_days)).isoformat())
        return cls(full, start)


class FetchCtx:
    """Haun ajonaikainen konteksti, joka annetaan osioiden parsereille."""

    def __init__(self, window, known, tokens):
        self.window = window
        self.known = known      # {"messages": {childkey: set}, "news": {...}}
        self.tokens = tokens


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
    """Kirjautunut istunto. Tarjoaa get_json / get_soup, jotka piilottavat
    JSON-dekoodauksen, HTML-jäsennyksen ja kirjautumissivun tunnistuksen."""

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

    def get_json(self, role, path):
        """Hae polku ja dekoodaa JSON. Nostaa ValueErrorin jos vastaus ei ole JSONia."""
        raw = self.get(role, path)
        try:
            return json.loads(raw)
        except ValueError:
            raise ValueError("Wilma ei palauttanut JSONia: !%s%s" % (role, path))

    def get_soup(self, role, path):
        """Hae polku ja jäsennä HTML BeautifulSoupiksi."""
        return soup_of(self.get(role, path))


# --------------------------------------------------------------------------- #
#  Osioiden jäsentäjät
# --------------------------------------------------------------------------- #
def parse_messages(w, child, window, known_ids=None):
    """Viestit JSON-rajapinnasta.
      lista : /messages/list                       -> {"Messages":[...]}
      runko : /messages/<id>?format=json           -> {"messages":[{ContentHtml}]}
    Palauttaa vain UUDET viestit (joita ei vielä ole kannassa); jo tallennetut
    säilyvät eikä niiden runkoa haeta uudestaan. Ikkunan rajaus: window.keep()."""
    known_ids = known_ids or set()
    out = []
    # Wilma ei enää tue startdate-parametria (sen kanssa vastaus on pelkkä
    # {"Status":200}), joten haetaan koko lista ja rajataan ikkuna asiakaspäässä.
    payload = w.get_json(child["role"], "/messages/list")
    if not isinstance(payload, dict) or not isinstance(payload.get("Messages"), list):
        raise ValueError("Viestilista puuttuu Wilman vastauksesta.")
    msgs = payload["Messages"]
    if any(not isinstance(message, dict) for message in msgs):
        raise ValueError("Viestilistassa on virheellinen merkintä.")
    # Inkrementaalisessa ajossa vain ikkunaan osuvat.
    msgs = [m for m in msgs if window.keep(m.get("TimeStamp", ""))]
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
            dj = w.get_json(child["role"], "/messages/%s?format=json" % rec["id"])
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


def parse_news(w, child, window, known_ids=None):
    """Tiedotteet: palauttaa vain UUDET tiedotteet (joita ei vielä ole kannassa).
    Jo tallennettujen runkoa ei haeta uudestaan. Otsikko + pvm + runko oikeasta
    artikkelilohkosta (ei sivupalkista), lajitellaan uusin ensin."""
    known_ids = known_ids or set()
    news_limit = 0 if window.full else NEWS_LIMIT
    soup = w.get_soup(child["role"], "/news")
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
        if news_limit and len(out) >= news_limit:
            break
        rec = {"id": nid, "title": "", "date": "", "body": ""}
        d = w.get_soup(child["role"], "/news/%s" % nid)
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
    soup = w.get_soup(child["role"], "/exams/calendar")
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
    soup = w.get_soup(child["role"], "/exams/calendar/past")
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
    soup = w.get_soup(child["role"], "/gradebook")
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
    soup = w.get_soup(child["role"], "/attendance")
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
#  Osiorekisteri: parseri + taulu + rivimuunnokset yhdessä paikassa
# --------------------------------------------------------------------------- #
# Uusi osio lisätään hakuun, tallennukseen, lukuun ja vientiin lisäämällä yksi
# Section tähän listaan (Markdown-näkymä write_markdown on oma, tahallaan
# epäsäännöllinen moduulinsa, eikä kuulu rekisteriin).
class Section:
    def __init__(self, key, table, label, parse, to_row, from_row,
                 many=True, order=None, empty=None):
        self.key = key          # avain by_child-dictissä (ja Markdownissa)
        self.table = table      # schema-taulun nimi
        self.label = label      # tulostusnimi lokiin
        self.parse = parse      # (w, child, ctx) -> tietueet (lista; dict jos many=False)
        self.to_row = to_row    # (child_key, record) -> {sarake: arvo}
        self.from_row = from_row  # ({sarake: arvo}) -> record
        self.many = many
        self.order = order
        self.empty = empty      # oletus kun many=False eikä rivejä ole


SECTIONS = [
    Section(
        "messages", "messages", "viestejä",
        parse=lambda w, ch, ctx: parse_messages(
            w, ch, ctx.window, ctx.known["messages"].get(ch["key"])),
        to_row=lambda k, m: {"child": k, "msg_id": m["id"], "folder": m["folder"],
                             "date": m["date"], "sender": m["sender"],
                             "subject": m["subject"], "body": m["body"]},
        from_row=lambda r: {"id": r["msg_id"], "folder": r["folder"], "date": r["date"],
                            "sender": r["sender"], "subject": r["subject"], "body": r["body"]},
        order="date DESC"),
    Section(
        "news", "news", "tiedotteita",
        parse=lambda w, ch, ctx: parse_news(
            w, ch, ctx.window, ctx.known["news"].get(ch["key"])),
        to_row=lambda k, n: {"child": k, "news_id": n["id"], "date": n["date"],
                             "title": n["title"], "body": n["body"]},
        from_row=lambda r: {"id": r["news_id"], "date": r["date"],
                            "title": r["title"], "body": r["body"]},
        order="date DESC"),
    Section(
        "exams", "exams", "kokeita",
        parse=lambda w, ch, ctx: parse_exams(w, ch),
        to_row=lambda k, e: dict(e, child=k),
        from_row=lambda r: {x: r[x] for x in
                            ("status", "date", "subject", "teacher", "details", "grade", "verbal")}),
    Section(
        "grades", "grades", "arvosanoja",
        parse=lambda w, ch, ctx: parse_grades(w, ch),
        to_row=lambda k, g: dict(g, child=k),
        from_row=lambda r: {x: r[x] for x in
                            ("level", "name", "grade", "grade_name", "date")}),
    Section(
        "lessons", "lessons", "tunteja",
        parse=lambda w, ch, ctx: parse_schedule_ics(w, ch, ctx.tokens),
        to_row=lambda k, l: {"child": k, "weekday": l["weekday"],
                             "weekday_num": l["weekday_num"], "start": l["start"],
                             "end": l["end"], "subject_code": l["subject_code"],
                             "subject": l["subject"], "teacher": l["teacher"],
                             "room": l["room"], "until": l["until"],
                             "every_other_week": 1 if l["every_other_week"] else 0},
        from_row=lambda r: {"weekday": r["weekday"], "weekday_num": r["weekday_num"],
                            "start": r["start"], "end": r["end"],
                            "subject_code": r["subject_code"], "subject": r["subject"],
                            "teacher": r["teacher"], "room": r["room"],
                            "until": r["until"], "every_other_week": bool(r["every_other_week"])},
        order="weekday_num,start"),
    Section(
        "attendance", "attendance", "merkintöjä",
        many=False, empty={"text": "", "marks": []},
        parse=lambda w, ch, ctx: parse_attendance(w, ch),
        to_row=lambda k, a: {"child": k, "text": a["text"],
                             "marks_json": json.dumps(a["marks"], ensure_ascii=False)},
        from_row=lambda r: {"text": r["text"], "marks": json.loads(r["marks_json"] or "[]")}),
]

# Osiot, joille luetaan jo tallennetut id:t (inkrementaaliset, kertyvät).
INCREMENTAL = {"messages": "msg_id", "news": "news_id"}


# --------------------------------------------------------------------------- #
#  Tallennus: SQLite  (kanta SÄILYY ajojen välissä; skeema schema.py:ssä)
# --------------------------------------------------------------------------- #
def ensure_schema(con):
    """Luo taulut jos puuttuvat. Jos skeemaversio on vanha/puuttuu, rakennetaan
    kanta uusiksi (kertaluonteisesti). Taulut tulevat schema.py:stä."""
    c = con.cursor()
    ver = None
    try:
        row = c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        ver = int(row[0]) if row and str(row[0]).isdigit() else None
    except sqlite3.Error:
        ver = None
    if ver != schema.SCHEMA_VERSION:
        for name in schema.INSERT_ORDER:
            c.execute("DROP TABLE IF EXISTS %s" % name)
        c.executescript(schema.create_sql())
        c.execute(schema.TABLE["meta"].insert_sql(),
                  schema.TABLE["meta"].row({"key": "schema_version",
                                            "value": str(schema.SCHEMA_VERSION)}))
        con.commit()


def read_known_ids(con):
    """Palauta per lapsi jo tallennetut id:t inkrementaalisille osioille."""
    known = {}
    for key, idcol in INCREMENTAL.items():
        known[key] = {}
        for ch in CHILDREN:
            known[key][ch["key"]] = {
                r[0] for r in con.execute(
                    "SELECT %s FROM %s WHERE child=?" % (idcol, key), (ch["key"],))}
    return known


def save_db(con, data):
    c = con.cursor()
    tbl = schema.TABLE
    for ch in data["children"]:
        c.execute(tbl["children"].insert_sql(), tbl["children"].row(ch))
    for key, d in data["by_child"].items():
        # Nykytilaosiot (replace): tyhjennä tämän lapsen rivit ensin.
        for s in SECTIONS:
            if tbl[s.table].mode == "replace":
                c.execute("DELETE FROM %s WHERE child=?" % s.table, (key,))
        # Kirjoita kunkin osion tuoreet rivit (kertyvät osiot upsertataan).
        for s in SECTIONS:
            t = tbl[s.table]
            records = d[s.key] if s.many else [d[s.key]]
            for rec in records:
                c.execute(t.insert_sql(), t.row(s.to_row(key, rec)))
    c.execute(tbl["meta"].insert_sql(),
              tbl["meta"].row({"key": "last_run", "value": data["fetched_at"]}))


def write_db(path, data):
    """Päivitä kanta yhtenä transaktiona (upsert; kanta säilyy). Jos tallennus
    epäonnistuu, edellinen data säilyy koskemattomana."""
    with closing(sqlite3.connect(path)) as con:
        ensure_schema(con)
        with con:
            save_db(con, data)


def load_all(con):
    """Lue koko kannan sisältö (kaikki kertynyt data) vientejä varten."""
    tbl = schema.TABLE
    children = [dict(zip(tbl["children"].columns, r))
                for r in con.execute(tbl["children"].select_sql(order="key"))]
    by_child = {}
    for ch in children:
        k = ch["key"]
        d = {}
        for s in SECTIONS:
            t = tbl[s.table]
            rows = con.execute(
                t.select_sql(where="child=?", order=s.order), (k,)).fetchall()
            records = [s.from_row(dict(zip(t.columns, r))) for r in rows]
            d[s.key] = records if s.many else (records[0] if records else s.empty)
        by_child[k] = d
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
    window = SyncWindow.from_env()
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
    print("Kirjautuminen onnistui. Tila: %s\n" % window.mode_text)

    ctx = FetchCtx(window, known, tokens)
    fetched_at = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    data = {"fetched_at": fetched_at, "children": CHILDREN, "by_child": {}}

    for ch in CHILDREN:
        print("Haetaan: %s" % ch["name"])
        d = {}
        for s in SECTIONS:
            print("  - %s" % s.key)
            d[s.key] = s.parse(w, ch, ctx)
        data["by_child"][ch["key"]] = d
        counts = " ".join(
            "%s=%d" % (s.label, (len(d[s.key]) if s.many else (1 if d[s.key] else 0)))
            for s in SECTIONS)
        print("    " + counts)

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
