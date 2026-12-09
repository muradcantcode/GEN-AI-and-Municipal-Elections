"""
fetch.py — downloads the candidate URLs and extracts the article fields.

  * Only URLs with status 'pending' (and that passed the pre-filter) are downloaded,
    so you can stop the program (Ctrl+C) and restart it later: it resumes.
  * Sites are visited in turn (round-robin) so we never hammer one site.
  * The raw page is saved compressed in data/html/ — re-parsing later
    (`python run.py reextract`) never needs the internet again.
"""
import datetime as dt
import gzip
import hashlib
from collections import defaultdict
from pathlib import Path

import db
from discover import date_from_text, parse_date
from extract import extract
from http_client import PoliteClient


# Bot-protection pages ("are you a robot?") that some sites send instead of the article,
# sometimes with a normal "200 OK" status. Le Monde sends "Client Challenge",
# Cloudflare sites "Just a moment...", Libération (DataDome) "Please enable JS".
CHALLENGE_MARKERS = ["<title>Client Challenge", "<title>Just a moment", "Please enable JS and disable any ad blocker",
                     "cf-mitigated", "captcha-delivery.com", "/_fs-ch-"]
GIVE_UP_AFTER = 10   # stop an outlet after this many blocked pages in a row


def is_bot_challenge(resp):
    if resp.headers.get("cf-mitigated"):
        return True
    head = resp.text[:5000] if resp.text else ""
    return len(resp.content) < 20000 and any(m in head for m in CHALLENGE_MARKERS)


def html_path_for(settings, url):
    name = hashlib.sha1(url.encode("utf-8")).hexdigest()
    return settings.html_dir / name[:2] / f"{name}.html.gz"


def save_html(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write(text)


def load_html(path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return f.read()


def store_article(conn, settings, url_row, html_text, final_url):
    """Extract fields from HTML and insert/update the `articles` row."""
    outlet = settings.outlet_for_url(final_url) or settings.outlet_for_url(url_row["url"]) or {}
    f = extract(html_text, final_url, outlet.get("extraction", "precision"),
                outlet.get("remove_from_page"))
    store_fields(conn, settings, url_row, f, final_url)


def store_fields(conn, settings, url_row, f, final_url):
    """Insert/update the `articles` row from already-extracted fields (a dict with the
    same keys as extract.extract returns). Also used by the Europresse importer."""
    pub = parse_date(f["published_at"]) or parse_date(url_row["date_hint"]) or date_from_text(final_url)
    in_range = int(pub is not None and settings.start_date <= pub <= settings.end_date)
    conn.execute(
        """INSERT INTO articles(url_id, source_id, url, canonical_url, title, subtitle, author,
               published_at, updated_at, section, tags, language, word_count, body_text,
               is_paywalled, in_date_range, content_hash, extracted_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(url_id) DO UPDATE SET
               canonical_url=excluded.canonical_url, title=excluded.title, subtitle=excluded.subtitle,
               author=excluded.author, published_at=excluded.published_at, updated_at=excluded.updated_at,
               section=excluded.section, tags=excluded.tags, language=excluded.language,
               word_count=excluded.word_count, body_text=excluded.body_text,
               is_paywalled=excluded.is_paywalled, in_date_range=excluded.in_date_range,
               content_hash=excluded.content_hash, extracted_at=excluded.extracted_at""",
        (url_row["id"], url_row["source_id"], final_url, f["canonical_url"], f["title"], f["subtitle"],
         f["author"], f["published_at"] or (pub.isoformat() if pub else None), f["updated_at"],
         f["section"], f["tags"], f["language"], f["word_count"], f["body_text"], f["is_paywalled"],
         in_range, f["content_hash"], db.now()),
    )


def round_robin(rows):
    """Reorder rows so consecutive downloads go to different outlets."""
    by_source = defaultdict(list)
    for r in rows:
        by_source[r["source_id"]].append(r)
    queues = list(by_source.values())
    while any(queues):
        for q in queues:
            if q:
                yield q.pop(0)


def skip_out_of_range(conn, settings, rows):
    """Do not download URLs whose known date (from discovery or from the URL itself)
    is outside the date range: mark them 'skipped_out_of_range' and return the others.
    URLs with no known date are kept: their real date is checked after download."""
    margin = dt.timedelta(days=2)
    keep, skipped = [], 0
    for r in rows:
        d = parse_date(r["date_hint"]) or date_from_text(r["url"])
        if d is not None and not (settings.start_date - margin <= d <= settings.end_date + margin):
            conn.execute("UPDATE urls SET status='skipped_out_of_range' WHERE id=?", (r["id"],))
            skipped += 1
        else:
            keep.append(r)
    conn.commit()
    if skipped:
        print(f"Skipped {skipped} URLs dated outside {settings.start_date} – {settings.end_date}.")
    return keep


def run_fetch(conn, settings, limit=None, outlet=None):
    from discover import recompute_prefilter
    recompute_prefilter(conn, settings)
    # 'blocked_bot_protection' URLs are tried again on every run (e.g. from another network)
    sql = ("SELECT u.* FROM urls u JOIN sources s ON s.id=u.source_id "
           "WHERE u.status IN ('pending', 'blocked_bot_protection') AND u.passes_prefilter=1")
    params = []
    if outlet:
        sql += " AND s.name=?"
        params.append(outlet)
    rows = conn.execute(sql + " ORDER BY u.id", params).fetchall()
    rows = skip_out_of_range(conn, settings, rows)
    if limit:
        rows = rows[:limit]
    run_id = db.start_run(conn, settings, "fetch", {"limit": limit, "outlet": outlet, "n_pending": len(rows)})
    print(f"{len(rows)} URLs to download "
          f"(about {len(rows) * settings.http['delay_seconds'] / 3600 / max(1, len(settings.outlets)):.1f}+ hours at best).")

    client = PoliteClient(settings.http)
    counts = defaultdict(int)
    blocked_streak = defaultdict(int)   # source_id -> blocked pages in a row
    given_up = set()
    names = {row["id"]: row["name"] for row in conn.execute("SELECT id, name FROM sources")}
    try:
        for i, r in enumerate(round_robin(rows), 1):
            url = r["url"]
            if r["source_id"] in given_up:
                continue          # stays 'pending': you can retry later (e.g. from another network)
            try:
                resp = client.get(url)
            except Exception as e:
                conn.execute("UPDATE urls SET status='failed', error=?, fetched_at=? WHERE id=?",
                             (str(e)[:500], db.now(), r["id"]))
                counts["failed"] += 1
                continue
            if resp is None:
                conn.execute("UPDATE urls SET status='blocked_robots', fetched_at=? WHERE id=?", (db.now(), r["id"]))
                counts["blocked_robots"] += 1
                continue
            if is_bot_challenge(resp):
                conn.execute("UPDATE urls SET status='blocked_bot_protection', http_status=?, fetched_at=? WHERE id=?",
                             (resp.status_code, db.now(), r["id"]))
                counts["blocked_bot_protection"] += 1
                blocked_streak[r["source_id"]] += 1
                if blocked_streak[r["source_id"]] >= GIVE_UP_AFTER:
                    given_up.add(r["source_id"])
                    print(f"  ! {names[r['source_id']]}: {GIVE_UP_AFTER} pages in a row blocked by the site's "
                          f"bot protection. Stopping this outlet FOR THIS RUN (nothing is lost: every "
                          f"run of fetch tries these URLs again). See README §8.")
                continue
            blocked_streak[r["source_id"]] = 0
            if resp.status_code != 200 or "html" not in resp.headers.get("content-type", "html"):
                conn.execute("UPDATE urls SET status='failed', http_status=?, fetched_at=? WHERE id=?",
                             (resp.status_code, db.now(), r["id"]))
                counts["failed"] += 1
                continue

            path = html_path_for(settings, url)
            save_html(path, resp.text)
            conn.execute(
                "UPDATE urls SET status='fetched', http_status=?, final_url=?, html_path=?, fetched_at=? WHERE id=?",
                (resp.status_code, str(resp.url), str(path.relative_to(settings.html_dir)), db.now(), r["id"]),
            )
            try:
                store_article(conn, settings, r, resp.text, str(resp.url))
                counts["fetched"] += 1
            except Exception as e:
                conn.execute("UPDATE urls SET error=? WHERE id=?", (f"extract: {e}"[:500], r["id"]))
                counts["extract_error"] += 1
            if i % 20 == 0:
                conn.commit()
                print(f"  {i}/{len(rows)} … {dict(counts)}")
    except KeyboardInterrupt:
        print("\nInterrupted — progress is saved, run the same command again to resume.")
    finally:
        conn.commit()
        client.close()
        db.finish_run(conn, run_id, dict(counts))
    print(f"Fetch done: {dict(counts)}")
    return dict(counts)


def run_reextract(conn, settings, outlet_name=None):
    """Re-parse every saved page (e.g. after improving extract.py or `remove_from_page`
    in config.yaml). No internet needed. `outlet_name`: only that outlet.
    Articles whose text came from Europresse are left alone (their saved web page is the
    shorter paywalled version; re-parsing it would replace the full Europresse text)."""
    rows = conn.execute("""SELECT u.* FROM urls u JOIN sources s ON s.id=u.source_id
                           WHERE u.status='fetched' AND u.html_path IS NOT NULL
                             AND COALESCE(u.fetched_via, '') != 'europresse'
                             AND (? IS NULL OR s.name = ?)""", (outlet_name, outlet_name)).fetchall()
    run_id = db.start_run(conn, settings, "reextract", {"n": len(rows), "outlet": outlet_name})
    n = 0
    for r in rows:
        path = settings.html_dir / r["html_path"]
        if Path(path).exists():
            store_article(conn, settings, r, load_html(path), r["final_url"] or r["url"])
            n += 1
            if n % 1000 == 0:
                conn.commit()
                print(f"  re-extracted {n}/{len(rows)} …")
    conn.commit()
    db.finish_run(conn, run_id, {"reextracted": n})
    print(f"Re-extracted {n} articles. Now run:  python run.py match   and   python run.py export")
