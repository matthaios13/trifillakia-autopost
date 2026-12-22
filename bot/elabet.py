"""Ροή ELABET για το trifillakia.gr (importer «ELABET άρθρα» του Drupal Feeds).

Τα άρθρα ELABET μπαίνουν από το email στο bala24 (ποδόσφαιρο + γενικά) και στο totalbasket (μπάσκετ),
και καθένα δίνει τη δική του ροή (?bala_em_feed=1&own=1). Εδώ τις ενώνουμε φρέσκιες (χωρίς cache)
και μετατρέπουμε τα emoji: η βάση του trifillakia (utf8, όχι utf8mb4) αρνείται χαρακτήρες 4 byte.
"""
import html
import json
import os
import re
import time

import requests

from .cards import ROOT
from .flashscore import UA

FEED = os.path.join(ROOT, "docs", "elabet-feed.xml")
# Πότε είδαμε πρώτη φορά κάθε guid: ένα άρθρο με παλιά ημερομηνία (π.χ. ανέβηκε στις 16:36 με ώρα 11:30, 29/11)
# παίρνει 6 ώρες από τότε που μπήκε στη ροή, όχι από την ημερομηνία του, για να προλάβει το Feeds.
SEEN = os.path.join(ROOT, "docs", "elabet-seen.json")
# Άρθρα που έσβησε ο χρήστης στο trifillakia: βγαίνουν από τη ροή, αλλιώς το Feeds τα ξαναφέρνει (20/11).
BLOCKED = {
    "elabet-47b964e828b0d7aed2e2e2353d620394",  # Γιώτης Τσαλουχίδης στο Fox Prime (25134)
    "elabet-0eb872181d267c13117248b03612f998",  # «New Campaign Banners DEC26»: ενημερωτικό mail, όχι άρθρο (1/12)
    "elabet-39fe5c553b05b3342ddbec6033f9d358",  # «New Xmas Offer Dec26 & New Website»: ενημερωτικό mail, όχι άρθρο (7/12)
}
SITE_FEED = "https://www.trifillakia.gr/taxonomy/term/302/feed"
SOURCES = ("https://bala24.gr/?bala_em_feed=1&own=1", "https://totalbasket.gr/?bala_em_feed=1&own=1")


def _bmp(text, plain=False):
    if plain:
        return re.sub(r"\s{2,}", " ", "".join(c for c in text if ord(c) <= 0xFFFF and c != "️")).strip()
    return "".join(c if ord(c) <= 0xFFFF else f"&#{ord(c)};" for c in text)


def _short_title(t):
    """Τίτλος ≤ 140 χαρακτήρες: το Drupal δέχεται έως 255 και ένα mail με παράγραφο στο θέμα (22/12, Supercoppa) δεν περνούσε."""
    t = html.unescape(t)
    if len(t) <= 140:
        return html.escape(t, quote=False)
    m = re.search(r"\s(?:Η|Ο|Το|Οι|Τα|Οι|Ένα|Μια)\s", t[40:])  # νέα πρόταση κολλημένη στον τίτλο
    cut = t[: 40 + m.start()] if m and 40 + m.start() <= 140 else t[:140].rsplit(" ", 1)[0] + "…"
    return html.escape(cut.rstrip(" ,.-"), quote=False)


def _clean_item(item):
    item = re.sub(r"<title>(.*?)</title>", lambda m: "<title>" + _bmp(_short_title(m.group(1)), plain=True) + "</title>", item, flags=re.S)
    return _bmp(item)  # στο υπόλοιπο (κείμενο σε CDATA) οι οντότητες μένουν ως HTML και ο browser δείχνει τα emoji


def update(log=print):
    items, failed = [], []
    for url in SOURCES:
        text = None
        for _ in range(3):  # από τους runners του GitHub μια πηγή αποτυγχάνει κατά διαστήματα (21/12)
            try:
                r = requests.get(url, params={"nc": int(time.time())}, headers={"User-Agent": UA}, timeout=45)
            except requests.RequestException as e:
                log(f"ELABET: {url.split('/')[2]} σφάλμα {type(e).__name__}")
                time.sleep(3)
                continue
            if r.status_code == 200 and "<rss" in r.text:
                text = r.text
                break
            log(f"ELABET: {url.split('/')[2]} HTTP {r.status_code}")
            time.sleep(3)
        if text is None:
            failed.append(url.split("/")[2])
            continue
        items += re.findall(r"<item>.*?</item>", text, re.S)
    if failed:
        # Η πηγή που δεν απάντησε δεν μπλοκάρει πια όλη τη ροή: κρατάμε τα υπάρχοντα άρθρα της από την τρέχουσα ροή.
        log("ELABET: δεν απάντησε: " + ", ".join(failed) + " - κρατάω τα προηγούμενα άρθρα της")
        try:
            with open(FEED, encoding="utf-8") as fh:
                old_items = re.findall(r"<item>.*?</item>", fh.read(), re.S)
        except OSError:
            old_items = []
        items += [i for i in old_items if any(f in (re.search(r"<link>(.*?)</link>", i) or [None, ""])[1] for f in failed)]
        if len(failed) == len(SOURCES):
            return False

    def pub(it):
        m = re.search(r"<pubDate>(.*?)</pubDate>", it)
        try:
            from email.utils import parsedate_to_datetime

            return parsedate_to_datetime(html.unescape(m.group(1))).timestamp() if m else 0
        except (TypeError, ValueError):
            return 0

    def guid(it):
        m = re.search(r"<guid[^>]*>(.*?)</guid>", it)
        return m.group(1) if m else ""

    def plain(t):
        import unicodedata
        t = unicodedata.normalize("NFD", html.unescape(re.sub(r"<[^>]+>", "", t)).lower())
        return re.sub(r"\W+", "", "".join(c for c in t if unicodedata.category(c) != "Mn"))

    # Ό,τι είναι πάνω από 6 ώρες στη ροή και ΔΕΝ υπάρχει στο site, το έσβησε κάποιος (ή δεν μπήκε ποτέ): έξω,
    # για να μη το ξαναφέρει το Feeds. Αν οι «Προγνωστικά» του site δεν απαντούν, δεν πετάμε τίποτα.
    on_site = None
    try:
        rs = requests.get(SITE_FEED, headers={"User-Agent": UA}, timeout=30)
        if rs.status_code == 200 and "<rss" in rs.text[:400]:
            on_site = {plain(t) for t in re.findall(r"<item>\s*<title>(.*?)</title>", rs.text, re.S)}
    except requests.RequestException:
        pass
    now = time.time()
    try:
        with open(SEEN, encoding="utf-8") as fh:
            seen = json.load(fh)
    except (OSError, ValueError):
        seen = {}
    for it in items:
        seen.setdefault(guid(it), int(now))
    live = {guid(i) for i in items}
    seen = {g: t for g, t in seen.items() if g in live or now - t < 30 * 86400}

    def keep(it):
        if guid(it) in BLOCKED:
            return False
        if on_site is not None and now - max(pub(it), seen.get(guid(it), 0)) > 6 * 3600:
            t = re.search(r"<title>(.*?)</title>", it, re.S)
            return bool(t) and plain(_bmp(t.group(1), plain=True)) in on_site
        return True

    items = [i for i in items if keep(i)]
    items = sorted({re.search(r"<guid[^>]*>(.*?)</guid>", i).group(1) if re.search(r"<guid[^>]*>(.*?)</guid>", i) else i: i for i in items}.values(), key=pub, reverse=True)
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<rss version="2.0"><channel>'
        "<title>Trifillakia — ELABET (bala24 + totalbasket)</title><link>https://www.trifillakia.gr</link><description>ELABET</description>"
        + "".join(_clean_item(i) for i in items[:30])
        + "</channel></rss>\n"
    )
    os.makedirs(os.path.dirname(SEEN), exist_ok=True)
    with open(SEEN, "w", encoding="utf-8") as fh:
        json.dump(seen, fh, sort_keys=True)
    try:
        with open(FEED, encoding="utf-8") as fh:
            if fh.read() == xml:
                return False
    except OSError:
        pass
    os.makedirs(os.path.dirname(FEED), exist_ok=True)
    with open(FEED, "w", encoding="utf-8") as fh:
        fh.write(xml)
    return True
