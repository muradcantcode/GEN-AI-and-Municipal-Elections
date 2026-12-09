"""
fetch_archive.py — download BLOCKED articles from the Internet Archive (Wayback Machine).

Some sites (Le Monde, Libération) block automated downloads with bot protection.
The Internet Archive (web.archive.org) keeps copies of many of their pages. For each
article still waiting, this step:
  1. asks archive.org whether a copy exists (the "availability" service), preferring
     the copy closest to the publication date;
  2. downloads that copy in its ORIGINAL form (the "id_" address, without the
     archive's toolbar), politely (slower pace, see config.yaml -> http.slower_sites);
  3. extracts it exactly like a normal download (same code, same fields);
  4. records where it came from: urls.fetched_via = 'wayback', plus the copy's date
     and address, so you can report it in your methods (Excel: downloaded_via, archive_copy).

Limits to keep in mind:
  * not every article has a copy (status 'no_archive_copy'; run again later, the
    archive keeps adding pages);
  * a copy of a subscriber-only article usually stops at the paywall (is_paywalled = 1);
  * the copy may be a few days/weeks newer than the publication (articles get updated).

Usage:
    python run.py fetch --via-archive --outlet "Le Monde"
    python run.py fetch --via-archive --outlet "Libération" --limit 20     (small test)
"""
from collections import defaultdict
from urllib.parse import urlencode

import db
from fetch import html_path_for, is_bot_challenge, save_html, store_article
from http_client import PoliteClient

AVAILABILITY = "https://archive.org/wayback/available"
RAW_COPY = "https://web.archive.org/web/{timestamp}id_/{url}"

# Statuses this step works on: articles never downloaded, blocked ones, and ones that
# had no archive copy last time (the archive may have one now).
TODO_STATUSES = ("pending", "blocked_bot_protection", "no_archive_copy", "archive_failed")


def find_copy(client, url, date_hint=None):
    """Return (timestamp, raw_copy_url) of the archived copy closest to the
    publication date, or (None, None) if the archive has no copy."""
    params = {"url": url}
    if date_hint:
        params["timestamp"] = date_hint.replace("-", "")      # 2026-03-28 -> 20260328
    resp = client.get(AVAILABILITY + "?" + urlencode(params))
    if resp is None or resp.status_code != 200:
        return None, None
    try:
        snap = resp.json().get("archived_snapshots", {}).get("closest")
    except ValueError:
        return None, None
    if not snap or not snap.get("available") or str(snap.get("status", "200")) != "200":
        return None, None
    return snap["timestamp"], RAW_COPY.format(timestamp=snap["timestamp"], url=url)


def run_fetch_via_archive(conn, settings, limit=None, outlet=None, client=None):
    sql = (f"SELECT u.* FROM urls u JOIN sources s ON s.id=u.source_id "
           f"WHERE u.status IN ({','.join('?' * len(TODO_STATUSES))}) AND u.passes_prefilter=1")
    params = list(TODO_STATUSES)
    if outlet:
        sql += " AND s.name=?"
        params.append(outlet)
    rows = conn.execute(sql + " ORDER BY u.date_hint, u.id", params).fetchall()
    if limit:
        rows = rows[:limit]
    run_id = db.start_run(conn, settings, "fetch_via_archive", {"limit": limit, "outlet": outlet, "n": len(rows)})
    print(f"{len(rows)} articles to look up in the Internet Archive "
          f"(2 requests each, about {len(rows) * 2 * 3 / 60:.0f}+ minutes at the polite pace).")

    own_client = client is None
    client = client or PoliteClient(settings.http)
    counts = defaultdict(int)
    try:
        for i, r in enumerate(rows, 1):
            url = r["url"]
            try:
                ts, copy_url = find_copy(client, url, r["date_hint"])
                if ts is None:
                    conn.execute("UPDATE urls SET status='no_archive_copy', fetched_at=? WHERE id=?",
                                 (db.now(), r["id"]))
                    counts["no_archive_copy"] += 1
                    continue
                resp = client.get(copy_url)
            except Exception as e:
                conn.execute("UPDATE urls SET status='archive_failed', error=?, fetched_at=? WHERE id=?",
                             (f"archive: {e}"[:500], db.now(), r["id"]))
                counts["archive_failed"] += 1
                continue
            if resp is None:
                print("  ! web.archive.org's robots.txt does not allow this download — stopping.")
                break
            if resp.status_code != 200 or is_bot_challenge(resp):
                conn.execute("UPDATE urls SET status='archive_failed', http_status=?, error=?, fetched_at=? WHERE id=?",
                             (resp.status_code, "archive copy unusable (error or challenge page)", db.now(), r["id"]))
                counts["archive_failed"] += 1
                continue

            path = html_path_for(settings, url)
            save_html(path, resp.text)
            conn.execute(
                """UPDATE urls SET status='fetched', http_status=?, final_url=?, html_path=?, fetched_at=?,
                       fetched_via='wayback', archive_timestamp=?, archive_url=? WHERE id=?""",
                (resp.status_code, url, str(path.relative_to(settings.html_dir)), db.now(),
                 ts, copy_url.replace("id_/", "/", 1), r["id"]),
            )
            try:
                # extract with the ORIGINAL address, so the outlet and its settings are recognised
                store_article(conn, settings, r, resp.text, url)
                counts["fetched"] += 1
            except Exception as e:
                conn.execute("UPDATE urls SET error=? WHERE id=?", (f"extract: {e}"[:500], r["id"]))
                counts["extract_error"] += 1
            if i % 10 == 0:
                conn.commit()
                print(f"  {i}/{len(rows)} … {dict(counts)}")
    except KeyboardInterrupt:
        print("\nInterrupted — progress is saved, run the same command again to resume.")
    finally:
        conn.commit()
        if own_client:
            client.close()
        db.finish_run(conn, run_id, dict(counts))
    print(f"Archive fetch done: {dict(counts)}")
    if counts["fetched"]:
        print("Now run:  python run.py match   and   python run.py export")
    return dict(counts)
