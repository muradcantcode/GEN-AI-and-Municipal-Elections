"""
discover/google_news.py — Google News searches, one outlet and one week at a time.

Google News returns at most ~100 results per search, so we cut the period
into windows of `window_days` (7 by default). Each search looks like:

    ("intelligence artificielle" OR "IA" OR ...) ("municipales" OR ...) site:lemonde.fr after:2025-09-01 before:2025-09-08

Google gives "news.google.com/..." links; the `googlenewsdecoder` library
converts them back into the real article address.

Limits to mention in your methods section: Google's results are not fully
reproducible (ranking changes, items disappear) — that is why this is a
SECONDARY method that complements sitemaps/archives.
"""
import datetime as dt
import time
from urllib.parse import quote_plus

import feedparser

import db

MAX_CONSECUTIVE_FAILURES = 3   # give up on an outlet after this many failed searches in a row

RSS = "https://news.google.com/rss/search?q={q}&hl={lang}&gl={country}&ceid={country}:{lang}"


def build_query(ai_terms, election_terms, domain, start, end):
    ors = lambda terms: "(" + " OR ".join(f'"{t}"' for t in terms) + ")"
    # Google's before: is exclusive, so add one day to include `end`
    return (f"{ors(ai_terms)} {ors(election_terms)} site:{domain} "
            f"after:{start.isoformat()} before:{(end + dt.timedelta(days=1)).isoformat()}")


def decode(link):
    """news.google.com link -> real URL (or None)."""
    if "news.google.com" not in link:
        return link
    try:
        from googlenewsdecoder import gnewsdecoder
        res = gnewsdecoder(link, interval=1)
        if res.get("status") or res.get("success"):
            return res["decoded_url"]
    except Exception as e:
        print(f"    ! could not decode Google link: {e}")
    return None


def discover_google_news(conn, settings, client, registrar, run_id):
    cfg = settings.discovery["google_news_settings"]
    window = dt.timedelta(days=int(cfg.get("window_days", 7)))
    total = 0
    for outlet in settings.outlets:
        domain = outlet["domains"][0]
        print(f"[google_news] {outlet['name']} ({domain})")
        start = settings.start_date
        failures = 0
        while start <= settings.end_date:
            if failures >= MAX_CONSECUTIVE_FAILURES:
                print(f"  ! {failures} failures in a row: skipping {outlet['name']} for Google News")
                break
            end = min(start + window - dt.timedelta(days=1), settings.end_date)
            q = build_query(cfg["ai_query_terms"], cfg["election_query_terms"], domain, start, end)
            if not db.query_already_done(conn, "google_news", q, start.isoformat(), end.isoformat()):
                url = RSS.format(q=quote_plus(q), lang=cfg.get("language", "fr"),
                                 country=cfg.get("country", "FR"))
                try:
                    resp = client.get(url)
                    if resp is None:
                        print("  ! Google News search blocked by robots.txt — set google_news: false")
                        return total
                    if resp.status_code != 200:
                        raise RuntimeError(f"HTTP {resp.status_code}")
                    feed = feedparser.parse(resp.content)
                except Exception as e:
                    print(f"  ! {start}: {e}")
                    feed = None
                    failures += 1
                if feed is not None:
                    failures = 0
                    qid = db.get_or_create_query(conn, "google_news", q, start.isoformat(), end.isoformat(), run_id)
                    n = 0
                    for rank, entry in enumerate(feed.entries, 1):
                        real = decode(entry.get("link", ""))
                        if not real:
                            continue
                        title = entry.get("title", "").rsplit(" - ", 1)[0]
                        pub = None
                        if entry.get("published_parsed"):
                            pub = time.strftime("%Y-%m-%d", entry.published_parsed)
                        # always_fetch: this is already a keyword search, no slug pre-filter
                        if registrar.register_url(real, qid, rank, pub, title, always_fetch=True):
                            n += 1
                    db.set_query_count(conn, qid, n)
                    conn.commit()
                    total += n
                    print(f"  {start} → {end}: {len(feed.entries)} results, {n} kept")
            start = end + dt.timedelta(days=1)
    return total
