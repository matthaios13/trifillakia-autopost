"""Η αυτοματοποίηση: τρέχει κάθε 5 λεπτά (GitHub Actions).

  python -m bot run        έλεγχος και αναρτήσεις (χωρίς κλειδιά Meta: μόνο κάρτες στο out/)
  python -m bot preview    κάρτες δείγματα για όλα τα τμήματα στο out/preview/, χωρίς ανάρτηση
  python -m bot check      έλεγχος της σύνδεσης Meta (σελίδα, Instagram, δικαιώματα), χωρίς ανάρτηση
  python -m bot delete ID  οριστική διαγραφή αναρτήσεων Facebook (π.χ. διπλών)
"""
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta

from . import basket, biolinks, blogs, captions, cards, elabet, flashscore as fs, meta, news, shows, standings, trending, ytall, syndicate, wpl, youtube, radio, viber, sansimera, sansimera_cover, paonext
from .config import (
    COMP_NAMES,
    FULLTIME_MAX_AGE_H,
    GAMEDAY_HOUR,
    GAMEDAY_MIN_LEAD_H,
    MVP_GIVE_UP_H,
    STANDINGS_FALLBACK_H,
    TEAMS,
    TZ,
)

ROOT = cards.ROOT
STATE = os.path.join(ROOT, "state.json")
OUT = os.path.join(ROOT, "out")
MAX_TRIES = 3
RUN_ID = os.environ.get("GITHUB_RUN_ID", "local")
CI = os.environ.get("GITHUB_ACTIONS") == "true"
CLAIM_TTL = 15 * 60  # μια «κράτηση» ανάρτησης από άλλη εκτέλεση ισχύει 15 λεπτά


def log(*a):
    print(datetime.now(TZ).strftime("%d/%m %H:%M:%S"), *a, flush=True)


# --------------------------------------------------------------------------
# Κατάσταση (τι έχει ήδη αναρτηθεί)
# --------------------------------------------------------------------------


def load_state():
    try:
        with open(STATE, encoding="utf-8") as fh:
            st = json.load(fh)
    except (OSError, ValueError):
        st = {}
    st.setdefault("seeded", [])
    st.setdefault("posts", {})
    st.setdefault("pending", {})
    st.setdefault("news", {})
    st["news"].setdefault("last", 0)
    st["news"].setdefault("wait", {})
    st["news"].setdefault("recent", [])
    st.setdefault("synd", {})
    st.setdefault("yt", {})
    st["yt"].setdefault("upcoming", [])
    st.setdefault("shows", {})
    return st


def save_state(st):
    cutoff = time.time() - 120 * 86400
    st["posts"] = {k: v for k, v in st["posts"].items() if v.get("at", 0) > cutoff}
    with open(STATE, "w", encoding="utf-8") as fh:
        json.dump(st, fh, ensure_ascii=False, indent=1, sort_keys=True)


def is_done(st, key):
    p = st["posts"].get(key)
    if not p:
        return False
    # Άλλη εκτέλεση την ανεβάζει αυτή τη στιγμή.
    if p.get("claim") and p["claim"] != RUN_ID and time.time() - p.get("at", 0) < CLAIM_TTL:
        return True
    nets = p.get("nets", {})
    failed = [n for n, v in nets.items() if str(v).startswith("error")]
    if failed and p.get("retry_at", 0) > time.time():  # όριο IG: περιμένουμε πριν ξαναδοκιμάσουμε
        return True
    if p.get("claim") and not nets:
        return False
    return not failed or p.get("tries", 0) >= MAX_TRIES


# --------------------------------------------------------------------------
# Συγχρονισμός της κατάστασης με το GitHub (δύο εκτελέσεις δεν ανεβάζουν το ίδιο)
# --------------------------------------------------------------------------


def _git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)


def _remote_state():
    if _git("fetch", "-q", "origin", "main").returncode != 0:
        return None
    r = _git("show", "origin/main:state.json")
    if r.returncode != 0:
        return {}
    try:
        return json.loads(r.stdout)
    except ValueError:
        return {}


def merge_state(st, remote):
    """Ενώνει την κατάσταση του GitHub με την τοπική: για κάθε ανάρτηση κρατά την πιο πρόσφατη εγγραφή."""
    if not remote:
        return st
    for k, v in (remote.get("posts") or {}).items():
        mine = st["posts"].get(k)
        if mine is None or v.get("at", 0) > mine.get("at", 0):
            st["posts"][k] = v
    for k, v in (remote.get("pending") or {}).items():
        st["pending"].setdefault(k, v)
    st["seeded"] = sorted(set(st["seeded"]) | set(remote.get("seeded") or []))
    rn = remote.get("news") or {}
    st["news"]["last"] = max(st["news"]["last"], rn.get("last", 0))
    for k, v in (rn.get("wait") or {}).items():
        st["news"]["wait"].setdefault(k, v)
    recent = {a["nid"]: a for a in (rn.get("recent") or []) + st["news"]["recent"]}
    st["news"]["recent"] = sorted(recent.values(), key=lambda a: -a["nid"])[:40]
    rs = remote.get("synd") or {}
    if rs.get("since"):
        st["synd"]["since"] = min(x for x in (st["synd"].get("since"), rs["since"]) if x)
        st["synd"]["blocked"] = sorted(set(st["synd"].get("blocked") or []) | set(rs.get("blocked") or []))
        st["synd"]["done_titles"] = list(dict.fromkeys((rs.get("done_titles") or []) + (st["synd"].get("done_titles") or [])))[-400:]
        st["synd"]["done"] = list(dict.fromkeys((rs.get("done") or []) + (st["synd"].get("done") or [])))[-400:]
        items = {i["guid"]: i for i in (rs.get("items") or []) + (st["synd"].get("items") or [])}
        newest = sorted(items.values(), key=lambda i: -i["ts"])
        now = time.time()  # + όσα μπήκαν τις τελευταίες 6 ώρες (backfill pao1908 με παλιές ημερομηνίες)
        st["synd"]["items"] = [i for n, i in enumerate(newest) if n < 30 or now - i.get("added", 0) < 6 * 3600]
    shows = {i["guid"]: i for i in ((remote.get("shows") or {}).get("items") or []) + (st["shows"].get("items") or [])}
    st["shows"]["items"] = sorted(shows.values(), key=lambda i: -i["ts"])[:15]
    return st


def sync_state(st, message="state"):
    """Αποθήκευση και push στο GitHub· αν άλλη εκτέλεση πρόλαβε, συγχώνευση και ξανά. True αν ανέβηκε."""
    if not CI:
        save_state(st)
        biolinks.write(st["news"]["recent"], st["yt"]["upcoming"])
        return True
    for _ in range(6):
        merge_state(st, _remote_state())
        save_state(st)
        biolinks.write(st["news"]["recent"], st["yt"]["upcoming"])
        _git("add", "--ignore-removal", "state.json", "docs")  # ποτέ διαγραφές: αρχεία που ανέβηκαν στο μεταξύ (π.χ. player.html) έσβηναν
        _git("add", "-A", "docs/img", "docs/img-blogs")  # εκτός από τον καθαρισμό παλιών εικόνων (syndicate/blogs)
        if _git("diff", "--cached", "--quiet").returncode == 0:
            _git("reset", "-q", "--mixed", "origin/main")
            return True
        stamp = datetime.utcnow().strftime("%Y-%m-%dT%H:%MZ")
        _git("commit", "-q", "-m", f"{message}: {stamp}")
        if _git("push", "-q", "origin", "HEAD:main").returncode == 0:
            return True
        _git("reset", "-q", "--mixed", "origin/main")
        time.sleep(2)
    log("Δεν αποθηκεύτηκε η κατάσταση στο GitHub")
    return False


def claim(st, key):
    """«Κλείνει» μια ανάρτηση στο GitHub πριν γίνει, ώστε να μην την ανεβάσει και άλλη εκτέλεση.

    Το push είναι η κλειδαριά: αν άλλη εκτέλεση πρόλαβε να γράψει, το push απορρίπτεται,
    ξαναδιαβάζουμε την κατάσταση και βλέπουμε τη δική της κράτηση.
    """
    if not CI:
        return not is_done(st, key)
    for _ in range(6):
        remote = _remote_state()
        if remote is None:
            return False
        merge_state(st, remote)
        if is_done(st, key):
            return False
        prev = st["posts"].get(key, {})
        st["posts"][key] = {"at": time.time(), "nets": prev.get("nets", {}), "tries": prev.get("tries", 0), "claim": RUN_ID, **({"first": prev["first"]} if "first" in prev else {})}
        save_state(st)
        _git("add", "state.json")
        _git("commit", "-q", "-m", f"claim {key}")
        if _git("push", "-q", "origin", "HEAD:main").returncode == 0:
            return True
        # Άλλη εκτέλεση έγραψε στο μεταξύ: πετάμε τη δική μας κράτηση και ξαναελέγχουμε.
        _git("reset", "-q", "--mixed", "origin/main")
        if prev:
            st["posts"][key] = prev
        else:
            st["posts"].pop(key, None)
        time.sleep(2)
    return False


# --------------------------------------------------------------------------
# Δεδομένα κάρτας
# --------------------------------------------------------------------------


def comp_name(name):
    base = name.split(" - ", 1)[0]
    return COMP_NAMES.get(base, base)


def round_label(title):
    """«Stoiximan Super League - Αγωνιστική ημέρα: 6» => («6η Αγωνιστική», «Αγωνιστική ημέρα: 6»)."""
    raw = title.split(" - ", 1)[1] if " - " in title else ""
    m = re.search(r"Αγωνιστική ημέρα:\s*(\d+)", raw)
    if m:
        return f"{m.group(1)}η Αγωνιστική", raw
    return raw, raw


def match_data(ev, team_key, details=True):
    team = TEAMS[team_key]
    pao_home = ev["home_id"] == team["fs"].split("/")[1]
    pao_away = ev["away_id"] == team["fs"].split("/")[1]
    cr = fs.crests(ev["id"])
    rnd, raw_round = round_label(fs.tournament_title(ev["id"]))
    m = dict(ev)
    m.update(
        {
            "team": team_key,
            "label": team["label"],
            "sport": team["sport"],
            "comp": comp_name(ev["comp"]),
            "round": rnd,
            "raw_round": raw_round,
            "home_crest": cards.crest_image(ev["home_id"], cr.get("home"), team["crest"] if pao_home else None),
            "away_crest": cards.crest_image(ev["away_id"], cr.get("away"), team["crest"] if pao_away else None),
            "goals": [],
            "venue": "",
        }
    )
    if details:
        s = fs.summary(ev["id"])
        m["goals"] = s["goals"]
        m["venue"] = s["venue"]
    return m


def pao_id(team_key):
    return TEAMS[team_key]["fs"].split("/")[1]


# --------------------------------------------------------------------------
# Αναρτήσεις
# --------------------------------------------------------------------------


def post(st, key, card, caption, dry, story_card=None, publisher=None):
    stamp = datetime.now(TZ).strftime("%Y%m%d-%H%M")
    safe = key.replace(":", "_")
    feed = cards.save(card, os.path.join(OUT, f"{stamp}_{safe}.jpg"))
    story = cards.save(story_card or cards.story(card), os.path.join(OUT, f"{stamp}_{safe}_story.jpg"))
    with open(os.path.join(OUT, f"{stamp}_{safe}.txt"), "w", encoding="utf-8") as fh:
        fh.write(caption)
    if dry:
        # Δοκιμή: δεν σημειώνεται ως αναρτημένο, ώστε να βγει κανονικά όταν μπουν τα κλειδιά Meta.
        log("ΔΟΚΙΜΗ (χωρίς ανάρτηση)", key)
        return
    if not claim(st, key):
        log("Ήδη αναρτημένο ή σε εξέλιξη από άλλη εκτέλεση:", key)
        return
    prev = st["posts"].get(key, {})
    nets = dict(prev.get("nets", {}))
    nets.update((publisher or meta.publish)(feed, story, caption, done=nets))
    now_t = time.time()
    failed = [v for v in nets.values() if str(v).startswith("error")]
    # 16/12: «Media publish limit exceeded» (2207042) = όριο 24ω του Instagram API. Δεν είναι σφάλμα του άρθρου: οι 3
    # προσπάθειες καίγονταν σε 10′ και το IG έμενε για πάντα απέξω (blog 25985). Τώρα δεν μετράει προσπάθεια και
    # ξαναδοκιμάζει ανά 30′ (έως 26 ώρες από την πρώτη προσπάθεια).
    first = prev.get("first", now_t)
    limited = bool(failed) and all("2207042" in str(v) for v in failed) and now_t - first < 26 * 3600
    entry = {"at": now_t, "nets": nets, "tries": prev.get("tries", 0) + (0 if limited else 1), "first": first}
    if limited:
        entry["retry_at"] = now_t + 1800
    st["posts"][key] = entry
    log("ΑΝΑΡΤΗΣΗ", key, nets)
    sync_state(st, f"posted {key}")


def viber_only(nids):
    """Αποστολή ΜΟΝΟ στο Viber άρθρων που έχουν ήδη ανέβει σε Instagram/Facebook (π.χ. πριν μπει το token)."""
    st = load_state()
    for nid in nids:
        key = f"news:{nid}"
        rec = st["posts"].get(key)
        if rec and rec.get("nets", {}).get("vb"):
            log("Viber: ήδη σταλμένο", key)
            continue
        a = news.feed_items().get(int(nid))  # 19/11: από τα RSS (το /node/N δίνει «Security Check»)
        if not a:
            log("Viber: δεν βρέθηκε το άρθρο στις ροές", nid)
            continue
        got = viber.publish_news(a, log=log)
        log("Viber:", key, got or "απέτυχε")
        if got and rec:
            rec.setdefault("nets", {}).update(got)
    sync_state(st, "viber")


def standings_rows(ev):
    rows = fs.standings(ev["tour_id"], ev["stage_id"])
    if not rows:
        return []
    # Αν η βαθμολογία έχει ομίλους (η θέση ξαναρχίζει από το 1), κρατάμε τον όμιλο της ομάδας μας.
    groups, cur = [], []
    for r in rows:
        if cur and r["rank"] <= cur[-1]["rank"]:
            groups.append(cur)
            cur = []
        cur.append(r)
    groups.append(cur)
    ids = {ev["home_id"], ev["away_id"]}
    return next((g for g in groups if any(r["id"] in ids for r in g)), [])


def live_tick():
    """Πρώτο βήμα κάθε εκτέλεσης: ενημερώνει ΑΜΕΣΑ το docs/live.json (το κουτί «Live Τώρα» του site) και το ανεβάζει,
    χωρίς να περιμένει τις αναρτήσεις/ειδήσεις (που κρατούν 8-12′ και συχνά ακυρώνονται)."""
    shows = youtube.upcoming()
    write_live(shows)
    if not CI:
        return
    for _ in range(4):
        _git("add", "docs/live.json")
        if _git("diff", "--cached", "--quiet").returncode == 0:
            return
        _git("commit", "-q", "-m", "live.json")
        if _git("push", "-q", "origin", "HEAD:main").returncode == 0:
            return
        _git("fetch", "-q", "origin", "main")
        _git("reset", "-q", "--mixed", "origin/main")
        time.sleep(2)


def run(dry=False):
    st = load_state()
    now = time.time()
    dry = dry or not meta.configured()
    try:
        live_tick()
    except Exception as e:  # noqa: BLE001
        log("Σφάλμα live_tick", e)
    if dry:
        log("Χωρίς κλειδιά Meta: οι κάρτες γράφονται μόνο στο out/ (δεν αναρτώνται).")

    for team_key, team in TEAMS.items():
        try:
            events = fs.team_events(team["fs"])
        except Exception as e:  # noqa: BLE001
            log("Σφάλμα Flashscore", team_key, e)
            continue
        if not events:
            log("Κανένας αγώνας / μη διαθέσιμο", team_key)
            continue

        if team_key not in st["seeded"]:
            # Πρώτη φορά: ό,τι έχει ήδη γίνει δεν αναρτάται.
            for ev in events:
                if ev["status"] in ("2", "3") or ev["start"] < now:
                    for kind in ("gd", "ft", "mvp", "tb"):
                        st["posts"][f"{kind}:{ev['id']}"] = {"at": now, "nets": {"seed": "ok"}}
            st["seeded"].append(team_key)
            log("Αρχικοποίηση", team_key, len(events), "αγώνες")
            continue

        for ev in events:
            if ev["stage"] in fs.OFF_STATES:
                continue
            # Πόλο Α1: αν το Flashscore δεν έχει ακόμα αποτέλεσμα, το παίρνουμε από το live της ΚΟΕ.
            if team_key == "waterpolo" and ev["status"] in ("1", "2") and ev["comp"].startswith("Α1") and ev["start"] < now:
                res = wpl.result(ev, ev["home_id"] == pao_id(team_key))
                if res:
                    ev.update(res, status="3")
                    log("Αποτέλεσμα από ΚΟΕ:", ev["home"], res["home_score"], "-", res["away_score"], ev["away"])
            # GAME DAY
            key = f"gd:{ev['id']}"
            if ev["status"] == "1" and not is_done(st, key):
                start = datetime.fromtimestamp(ev["start"], TZ)
                at = min(start.replace(hour=GAMEDAY_HOUR, minute=0, second=0), start - timedelta(hours=GAMEDAY_MIN_LEAD_H))
                if at.timestamp() <= now < ev["start"]:
                    m = match_data(ev, team_key)
                    post(st, key, cards.gameday(m), captions.gameday(m, team), dry)

            # FULL TIME
            key = f"ft:{ev['id']}"
            if ev["status"] == "3" and not is_done(st, key) and ev["start"] > now - (FULLTIME_MAX_AGE_H + 4) * 3600:
                if ev["home_score"] is None:
                    continue
                m = match_data(ev, team_key)
                post(st, key, cards.fulltime(m), captions.fulltime(m, team), dry)
                if team["sport"] == "basketball" and team_key == "basketball" and (basket.is_euroleague(ev) or basket.is_gbl(ev)):
                    st["pending"][f"mvp:{ev['id']}"] = {"team": team_key, "ev": ev, "since": now}
                if ev["tour_id"] and ev["stage_id"]:
                    st["pending"][f"tb:{ev['id']}"] = {"team": team_key, "ev": ev, "since": now, "raw_round": m["raw_round"], "round": m["round"]}

    try:
        elabet.update(log=log)
    except Exception as e:  # noqa: BLE001
        log("Σφάλμα ροής ELABET", e)

    try:
        syndicate.update(st["synd"], now, log=log)
    except Exception as e:  # noqa: BLE001
        log("Σφάλμα ροής bala24/totalbasket", e)

    try:
        shows.update(st["shows"], log=log)
    except Exception as e:  # noqa: BLE001
        log("Σφάλμα ροής εκπομπών", e)

    try:
        blogs.update(log=log)
    except Exception as e:  # noqa: BLE001
        log("Σφάλμα ροής blogs", e)

    try:
        standings.update(log=log)
    except Exception as e:  # noqa: BLE001
        log("Σφάλμα βαθμολογιών", e)
    try:
        ytall.update(log=log)
    except Exception as e:  # noqa: BLE001
        log("Σφάλμα σελίδας YouTube", e)

    try:
        run_news(st, now, dry)
    except Exception as e:  # noqa: BLE001
        log("Σφάλμα ειδήσεων", e)

    try:
        run_shows(st, dry)
    except Exception as e:  # noqa: BLE001
        log("Σφάλμα εκπομπών YouTube", e)

    try:
        trending.write(log)
    except Exception as e:  # noqa: BLE001
        log("Σφάλμα trending.json", e)
    try:
        paonext.write(log)
    except Exception as e:  # noqa: BLE001
        log("Σφάλμα pao-next.json", e)
    try:
        radio.write(log)
    except Exception as e:  # noqa: BLE001
        log("Σφάλμα radio.json", e)

    # MVP και βαθμολογίες που περιμένουν
    for key, p in list(st["pending"].items()):
        ev, team_key = p["ev"], p["team"]
        team = TEAMS[team_key]
        age_h = (now - p["since"]) / 3600
        try:
            if key.startswith("mvp:"):
                if is_done(st, key):
                    del st["pending"][key]
                    continue
                mv = basket.mvp(ev)
                if mv:
                    pao_home = ev["home_id"] == pao_id(team_key)
                    mv.update(
                        {
                            "label": team["label"],
                            "home": ev["home"],
                            "away": ev["away"],
                            "score": f"{ev['home_score']}-{ev['away_score']}",
                            "pao_crest": cards.crest_image(None, None, team["crest"]),
                            "pao_home": pao_home,
                            "comp_logo": ev.get("comp_logo"),
                            "tour_id": ev.get("tour_id"),
                        }
                    )
                    post(st, key, cards.mvp(mv), captions.mvp(mv, team), dry)
                    if is_done(st, key):
                        del st["pending"][key]
                elif age_h > MVP_GIVE_UP_H:
                    log("MVP: δεν βρέθηκαν στατιστικά", key)
                    del st["pending"][key]
            elif key.startswith("tb:"):
                if is_done(st, key):
                    del st["pending"][key]
                    continue
                finished = fs.round_finished(ev["tour_path"], p.get("raw_round"))
                if not p.get("raw_round"):
                    finished = age_h > 3
                if finished or age_h > STANDINGS_FALLBACK_H:
                    rows = standings_rows(ev)
                    if not rows or len(rows) < 3:
                        del st["pending"][key]
                        continue
                    m = {
                        "label": team["label"],
                        "comp": comp_name(ev["comp"]),
                        "round": p.get("round") and f"μετά την {p['round']}",
                        "rows": rows,
                        "pao_id": pao_id(team_key),
                        "sport": team["sport"],
                        "comp_logo": ev.get("comp_logo"),
                        "tour_id": ev.get("tour_id"),
                    }
                    post(st, key, cards.standings(m), captions.standings(m, team), dry)
                    if is_done(st, key):
                        del st["pending"][key]
        except Exception as e:  # noqa: BLE001
            log("Σφάλμα", key, e)

    sync_state(st)


def run_news(st, now, dry):
    """Νέα άρθρα του trifillakia.gr: κάρτα + story στο Instagram, link στο Facebook."""
    ns = st["news"]
    for item in ns["recent"]:
        if "itok=" not in item.get("thumb", ""):
            t = news.thumb_url(item.get("image", ""))
            if "itok=" in t:
                item["thumb"] = t
    home = news.latest_nid()
    if not ns["last"]:
        # Πρώτη φορά: ξεκινάμε από τώρα, χωρίς παλιά άρθρα.
        ns["last"] = home
        log("Ειδήσεις: αρχή από το άρθρο", home)
        # Η σελίδα του bio ξεκινά με τα πιο πρόσφατα άρθρα (χωρίς να αναρτηθούν).
        for nid in range(home, home - 80, -1):
            if len(ns["recent"]) >= 24:
                break
            status, url = news.probe(nid)
            if status == "ok" and news.wanted(url):
                a = news.article(nid, url)
                if a and a["title"]:
                    ns["recent"].append({k: a[k] for k in ("nid", "url", "title", "image", "label")})
        return
    # 19/11: όλα από τα RSS (το /node/N δίνει «Security Check» στο GitHub). Ανεβαίνει κάθε άρθρο των ροών με αριθμό
    # μεγαλύτερο από το rss_floor που δεν έχει ανέβει ήδη (και όσα δημοσιεύτηκαν αργότερα με μικρότερο αριθμό).
    items = news.feed_items()
    if not items:
        log("Ειδήσεις: τα RSS δεν απάντησαν, ξανά στην επόμενη εκτέλεση")
        return
    floor = ns.setdefault("rss_floor", ns["last"])
    ns["last"] = max(ns["last"], max(items))
    for nid in sorted(n for n in items if n > floor):
        key = f"news:{nid}"
        if is_done(st, key):
            ns["wait"].pop(str(nid), None)
            continue
        a = items[nid]
        if not news.wanted(a["url"]) or not a["title"]:
            continue
        ns["wait"].pop(str(nid), None)
        # Χωρίς φωτογραφία: περιμένουμε έως 1 ώρα μήπως μπει (π.χ. διόρθωση από τον συντάκτη), μετά ανεβαίνει έτσι.
        if not a.get("image"):
            first = ns.setdefault("noimg", {}).setdefault(str(nid), now)
            if now - first < 3600:
                log("Άρθρο χωρίς φωτογραφία, περιμένουμε:", nid)
                ns["wait"].setdefault(str(nid), now)  # να ξαναελεγχθεί (αλλιώς χανόταν: 25025/25026, 16/11)
                continue
        feed_card, story_card = None, None
        if a.get("section") == "san-simera":  # ρετρό κάρτες «Σαν σήμερα» (19/11)
            try:
                got = sansimera.events_for_title(a["title"])
                if got and got[0]:
                    evs = sansimera_cover.with_images(got[0])
                    feed_card = sansimera_cover.post(evs, got[1], got[2])
                    story_card = sansimera_cover.story(evs, got[1], got[2])
            except Exception as e:  # noqa: BLE001
                log("Σαν σήμερα: σφάλμα κάρτας", repr(e)[:200])
        post(
            st,
            key,
            feed_card or cards.news_card(a),
            captions.news_ig(a),
            dry,
            story_card=story_card or cards.news_story(a),
            publisher=lambda f, sp, c, done, a=a: {**meta.publish_news(f, sp, c, a["url"], captions.news_fb(a), done=done),
                                                    **viber.publish_news(a, done=done, log=log)},
        )
        if not dry:
            ns["recent"] = [x for x in ns["recent"] if x["nid"] != nid]
            item = {k: a[k] for k in ("nid", "url", "title", "image", "label")}
            item["thumb"] = a.get("thumb") or news.thumb_url(a["image"])
            ns["recent"].insert(0, item)
            ns["recent"] = ns["recent"][:40]


LIVE_JSON = os.path.join(ROOT, "docs", "live.json")


def write_live(shows):
    """docs/live.json για το κουτί «Τελευταία εκπομπή» του trifillakia.gr (block 41, live.js):
    live = εκπομπές LIVE τώρα, next = προγραμματισμένες. Αν η σελίδα κάποιου βίντεο δεν έδωσε στοιχεία
    (consent στο GitHub), κρατάμε ό,τι ξέραμε γι' αυτό (το site κόβει μόνο του 3 ώρες μετά την έναρξη)."""
    now = time.time()
    try:
        with open(LIVE_JSON, encoding="utf-8") as fh:
            old = json.load(fh)
    except (OSError, ValueError):
        old = {}
    pick = lambda v: {"id": v["id"], "title": v["title"], "show": v["show"], "topic": v["topic"], "start": v["start"]}
    olds = {v["id"]: v for v in old.get("live", [])}
    live = []
    for v in youtube.LAST["live"]:
        d = pick(v)
        d["since"] = (olds.get(v["id"]) or {}).get("since") or int(now)  # πότε το είδαμε πρώτη φορά live
        live.append(d)
    nxt = [pick(v) for v in shows]
    unknown = set(youtube.LAST["unknown"])
    seen = {v["id"] for v in live + nxt} | set(youtube.LAST["ended"])  # όσες τελείωσαν δεν κρατιούνται ποτέ
    for key, lst in (("live", live), ("next", nxt)):
        for v in old.get(key, []):
            if v["id"] in unknown and v["id"] not in seen and (v.get("since") or v.get("start") or 0) > now - 4 * 3600:
                lst.append(v)
                seen.add(v["id"])
    data = {"live": live, "next": sorted(nxt, key=lambda v: v.get("start") or 0)}
    if {k: data[k] for k in ("live", "next")} != {k: old.get(k) for k in ("live", "next")}:
        data["updated"] = int(now)
        with open(LIVE_JSON, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)


def run_shows(st, dry):
    """Νέα προγραμματισμένη εκπομπή στο YouTube: κάρτα + story στο Instagram, post με το link στο Facebook."""
    shows = youtube.upcoming()
    # Για τη σελίδα του bio (εκεί δείχνει το «link στο bio»).
    st["yt"]["upcoming"] = [{k: v[k] for k in ("id", "url", "show", "topic", "start", "image")} for v in shows]
    try:
        write_live(shows)
    except Exception as e:  # noqa: BLE001
        log("Σφάλμα live.json", e)
    for v in shows:
        if is_done(st, f"yt:{v['id']}"):
            continue
        post(
            st,
            f"yt:{v['id']}",
            cards.show_card(v),
            captions.show_ig(v),
            dry,
            story_card=cards.show_story(v),
            publisher=lambda f, sp, c, done, v=v: meta.publish_news(f, sp, c, v["url"], captions.show_fb(v), done=done),
        )
    # Viber (23/11): κάθε προγραμματισμένη εκπομπή και στο κανάλι, μία φορά (δικό της κλειδί, ώστε να
    # πηγαίνουν και όσες είχαν ήδη ανέβει σε IG/FB).
    for v in shows:
        k = f"vb:yt:{v['id']}"
        p = st["posts"].get(k) or {}
        if p.get("nets", {}).get("vb") or p.get("tries", 0) >= 3 or dry or not viber.configured():
            continue
        got = viber.publish_show(v, captions.show_viber(v), log=log)
        st["posts"][k] = {"at": time.time(), "nets": got, "tries": p.get("tries", 0) + 1}
        log("Viber εκπομπή", v["id"], v.get("show"), "ok" if got else "απέτυχε")


def preview():
    """Κάρτες δείγματα: επόμενος αγώνας (GAME DAY), τελευταίο αποτέλεσμα (FULL TIME), βαθμολογία, MVP."""
    out = os.path.join(OUT, "preview")
    os.makedirs(out, exist_ok=True)
    only = sys.argv[2:] or list(TEAMS)
    for team_key in only:
        team = TEAMS[team_key]
        events = fs.team_events(team["fs"])
        nxt = next((e for e in events if e["status"] == "1" and e["stage"] not in fs.OFF_STATES), None)
        last = next((e for e in reversed(events) if e["status"] == "3" and e["home_score"] is not None), None)
        if nxt:
            m = match_data(nxt, team_key)
            cards.save(cards.gameday(m), os.path.join(out, f"{team_key}_gameday.jpg"))
            cards.save(cards.story(cards.gameday(m)), os.path.join(out, f"{team_key}_gameday_story.jpg"))
            open(os.path.join(out, f"{team_key}_gameday.txt"), "w", encoding="utf-8").write(captions.gameday(m, team))
        if last:
            m = match_data(last, team_key)
            cards.save(cards.fulltime(m), os.path.join(out, f"{team_key}_fulltime.jpg"))
            open(os.path.join(out, f"{team_key}_fulltime.txt"), "w", encoding="utf-8").write(captions.fulltime(m, team))
            rows = standings_rows(last)
            if len(rows) >= 3:
                sm = {"label": team["label"], "comp": comp_name(last["comp"]), "round": m["round"] and f"μετά την {m['round']}", "rows": rows, "pao_id": pao_id(team_key), "sport": team["sport"], "comp_logo": last.get("comp_logo"), "tour_id": last.get("tour_id")}
                cards.save(cards.standings(sm), os.path.join(out, f"{team_key}_standings.jpg"))
                open(os.path.join(out, f"{team_key}_standings.txt"), "w", encoding="utf-8").write(captions.standings(sm, team))
            if team_key == "basketball":
                mv = basket.mvp(last)
                if mv:
                    mv.update({"label": team["label"], "home": last["home"], "away": last["away"], "score": f"{last['home_score']}-{last['away_score']}", "pao_crest": cards.crest_image(None, None, team["crest"]), "comp_logo": last.get("comp_logo"), "tour_id": last.get("tour_id")})
                    cards.save(cards.mvp(mv), os.path.join(out, f"{team_key}_mvp.jpg"))
                    open(os.path.join(out, f"{team_key}_mvp.txt"), "w", encoding="utf-8").write(captions.mvp(mv, team))
        log("preview", team_key, "ok", "next:", nxt and nxt["home"] + "-" + nxt["away"], "last:", last and last["home"] + "-" + last["away"])


def manual(mid):
    """Έτοιμη κάρτα από το manual/<id>/{post.jpg,story.jpg,caption.txt}: IG post + story, FB post + story."""
    st = load_state()
    base = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "manual", mid)
    with open(os.path.join(base, "caption.txt"), encoding="utf-8") as fh:
        caption = fh.read().strip()
    key = f"manual:{mid}"
    if not claim(st, key):
        log("Ήδη αναρτημένο ή σε εξέλιξη:", key)
        return
    prev = st["posts"].get(key, {})
    nets = dict(prev.get("nets", {}))
    only = os.path.join(base, "only.txt")  # προαιρετικά: μόνο αυτά τα δίκτυα (fb ig fbs igs)
    if os.path.exists(only):
        with open(only, encoding="utf-8") as fh:
            wanted = fh.read().split()
        for n in ("fb", "ig", "fbs", "igs"):
            if n not in wanted:
                nets.setdefault(n, "skip")
    nets.update(meta.publish(os.path.join(base, "post.jpg"), os.path.join(base, "story.jpg"), caption, done=nets))
    now_t = time.time()
    failed = [v for v in nets.values() if str(v).startswith("error")]
    # 16/12: «Media publish limit exceeded» (2207042) = όριο 24ω του Instagram API. Δεν είναι σφάλμα του άρθρου: οι 3
    # προσπάθειες καίγονταν σε 10′ και το IG έμενε για πάντα απέξω (blog 25985). Τώρα δεν μετράει προσπάθεια και
    # ξαναδοκιμάζει ανά 30′ (έως 26 ώρες από την πρώτη προσπάθεια).
    first = prev.get("first", now_t)
    limited = bool(failed) and all("2207042" in str(v) for v in failed) and now_t - first < 26 * 3600
    entry = {"at": now_t, "nets": nets, "tries": prev.get("tries", 0) + (0 if limited else 1), "first": first}
    if limited:
        entry["retry_at"] = now_t + 1800
    st["posts"][key] = entry
    log("ΑΝΑΡΤΗΣΗ", key, nets)
    sync_state(st, f"posted {key}")


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd == "preview":
        preview()
    elif cmd == "check":
        meta.check()
        viber.check(log)
        # Διάγνωση φωτογραφιών blog (16/12): τι βλέπει ο runner στη λίστα /blog και στα RSS
        li = news._blog_listing_images()
        print("Blogs: λίστα /blog →", len(li), "φωτογραφίες", dict(list(li.items())[:3]))
        for u in news.FEED_URLS:
            try:
                rr = news._s.get(u, timeout=30)
                print("Feed", u.replace(news.SITE, "")[:30], rr.status_code, len(rr.text), "items", rr.text.count("<item>"), "blogs", rr.text.count("/blogs/"), "→", rr.url[-40:], flush=True)
            except Exception as e:  # noqa: BLE001
                print("Feed", u, "σφάλμα", repr(e)[:80], flush=True)
        its = news.feed_items()
        print("Blogs: RSS →", {n: (a["image"][-45:] or "ΧΩΡΙΣ") for n, a in sorted(its.items(), reverse=True) if a["section"] == "blogs"})
    elif cmd == "viber":
        viber_only([x for x in sys.argv[2:] for x in x.replace(",", " ").split()])
    elif cmd == "manual":
        manual(sys.argv[2])
    elif cmd == "delete":
        meta.delete([x for x in sys.argv[2:] for x in x.replace(",", " ").split()])
    else:
        run(dry=os.environ.get("DRY_RUN") == "1")


if __name__ == "__main__":
    main()
