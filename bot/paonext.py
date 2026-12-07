"""docs/pao-next.json: επόμενοι αγώνες ΠΑΟ σε βόλεϊ / πόλο από το ημερολόγιο του pao1908.com (ερασιτέχνης).

Το διαβάζει η μπάρα «ΕΠΟΜΕΝΟΣ» του trifillakia.gr (block 41, topbar.js). Ποδόσφαιρο έρχεται από bala24, μπάσκετ από totalbasket.
Μόνο κορυφαίες διοργανώσεις (όχι ακαδημίες/νεανικά). Ανανεώνεται το πολύ κάθε 30 λεπτά.
"""
import html
import json
import os
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "docs", "pao-next.json")
EVERY = 30 * 60
UA = "Mozilla/5.0 (compatible; TrifillakiaBot/1.0)"
TZ = ZoneInfo("Europe/Athens")
TOP = re.compile(r"CEV|LEN Champions|Challenge Cup|Novibet|Volley League|Waterpolo League|League Cup")
SKIP = re.compile(r"Νεανίδων|Εφήβων|Παίδων|Κορασίδων|Νέων|ΕΣΠΑΑΑ|Κ21|ΑμεΑ|Futsal|ποδοσφαίρου|μπάσκετ")


def _sport(t):
    if re.search(r"Waterpolo|LEN ", t):
        return "wp"
    return "vb"


def _parse(h):
    now = datetime.now(TZ)
    out = []
    for m in re.finditer(r'class="calendar-date">(\d\d)\.(\d\d)</span>(.*?)(?=class="slick-item|$)', h, flags=re.S):
        day, mon = int(m.group(1)), int(m.group(2))
        for e in re.finditer(r'event__time[^>]*>\s*(\d\d):(\d\d)\s*</span>.*?</a>(.*?)</p>', m.group(3), flags=re.S):
            txt = html.unescape(re.sub(r"<.*?>", "", e.group(3))).strip()
            txt = re.sub(r"\s+", " ", txt)
            if not TOP.search(txt) or SKIP.search(txt):
                continue
            head = re.split(r" για | (?:πρώτος|δεύτερος|τρίτος) τελικός", txt)[0]
            if ", " not in head:
                continue
            teams = head.rsplit(", ", 1)[1]
            tm = re.split(r"\s+[-–]\s+", teams)
            if len(tm) != 2:
                continue
            year = now.year + (1 if mon < now.month - 1 else 0)
            try:
                ts = int(datetime(year, mon, day, int(e.group(1)), int(e.group(2)), tzinfo=TZ).timestamp())
            except ValueError:
                continue
            out.append({"ts": ts, "home": tm[0].strip(), "away": tm[1].strip(), "s": _sport(txt)})
    out.sort(key=lambda g: g["ts"])
    return out


def write(log=print):
    try:
        with open(OUT, encoding="utf-8") as fh:
            old = json.load(fh)
    except (OSError, ValueError):
        old = {}
    if time.time() - old.get("checked", 0) < EVERY:
        return
    r = requests.get("https://www.pao1908.com/", headers={"User-Agent": UA}, timeout=30)
    if r.status_code != 200:
        log("paonext: HTTP", r.status_code)
        return
    games = _parse(r.text)
    if not games and old.get("games"):
        log("paonext: κενό αποτέλεσμα, κρατάω τα παλιά")
        games = old["games"]
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump({"checked": int(time.time()), "games": games}, fh, ensure_ascii=False)
    log("paonext:", len(games), "αγώνες")
