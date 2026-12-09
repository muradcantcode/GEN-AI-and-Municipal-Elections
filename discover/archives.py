"""
discover/archives.py — reads the outlet's daily archive pages
(e.g. "all articles of 2 March 2026"), when configured in config.yaml.

For each day in the date range and each page number, it builds the archive
address from `url_template`, downloads it, and keeps every link matching
`link_pattern`.
"""
import datetime as dt
import re
import time
from urllib.parse import urljoin

from lxml import html as lxml_html

import db

MAX_CONSECUTIVE_FAILURES = 5   # give up on an outlet after this many failed days in a row


def archive_url(template, day, page, first_page_template=None):
    if page == 1 and first_page_template:
        template = first_page_template
    url = template.replace("{dd}", f"{day.day:02d}").replace("{mm}", f"{day.month:02d}") \
                  .replace("{yyyy}", str(day.year))
    if page == 1:   # page 1 is usually the address without a page number
        return url.replace("{page}/", "").replace("{page}", "")
    return url.replace("{page}", str(page))


def archive_periods(template, start, end):
    """Daily archive if the template contains {dd}, otherwise monthly (e.g. Politico /2026/03/)."""
    day = start if "{dd}" in template else start.replace(day=1)
    while day <= end:
        yield day
        if "{dd}" in template:
            day += dt.timedelta(days=1)
        else:
            day = (day.replace(day=28) + dt.timedelta(days=4)).replace(day=1)   # first day of next month


def links_from_page(page_html, base_url, link_pattern):
    tree = lxml_html.fromstring(page_html)
    rx = re.compile(link_pattern)
    links = []
    for href in tree.xpath("//a/@href"):
        absolute = urljoin(base_url, href).split("#")[0].split("?")[0]
        if rx.search(absolute) and absolute not in links:
            links.append(absolute)
    return links


def discover_archives(conn, settings, client, registrar, run_id):
    total = 0
    for outlet in settings.outlets:
        arch = outlet.get("archive")
        if not arch or outlet.get("europresse_only"):
            continue
        print(f"[archives] {outlet['name']}")
        daily = "{dd}" in arch["url_template"]
        failures = 0
        for day in archive_periods(arch["url_template"], settings.start_date, settings.end_date):
            if failures >= MAX_CONSECUTIVE_FAILURES:
                print(f"  ! {failures} failed days in a row: check archive.url_template for {outlet['name']}")
                break
            seen = set()
            day_failed = False
            empty_in_a_row = 0
            for page in range(1, int(arch.get("max_pages", 1)) + 1):
                url = archive_url(arch["url_template"], day, page, arch.get("first_page_template"))
                if db.query_already_done(conn, "archive", url):
                    continue
                if page > 1 and "{page}" not in arch["url_template"]:
                    break
                try:
                    resp = client.get(url)
                except Exception as e:
                    print(f"  ! {url}: {e}")
                    day_failed = page == 1
                    break
                if resp is None or resp.status_code != 200:
                    if page == 1:
                        print(f"  ! {url}: {'blocked by robots.txt' if resp is None else resp.status_code}")
                        day_failed = True
                    break
                links = [l for l in links_from_page(resp.text, url, arch["link_pattern"]) if l not in seen]
                if not links:
                    # Some sites (Politico) sometimes return an EMPTY page in the middle of the
                    # list, which works again a bit later: retry once after a pause...
                    time.sleep(5)
                    try:
                        retry = client.get(url)
                        if retry is not None and retry.status_code == 200:
                            links = [l for l in links_from_page(retry.text, url, arch["link_pattern"]) if l not in seen]
                    except Exception:
                        pass
                if not links:
                    # ...and only stop after 5 empty pages in a row (or at a 404, above).
                    empty_in_a_row += 1
                    if empty_in_a_row >= 5:
                        break
                    continue
                empty_in_a_row = 0
                qid = db.get_or_create_query(conn, "archive", url, day.isoformat(), day.isoformat(), run_id)
                n = 0
                for rank, link in enumerate(links, 1):
                    seen.add(link)
                    # a daily archive page tells us the publication day (a monthly one doesn't)
                    if registrar.register_url(link, qid, rank, date_hint=day.isoformat() if daily else None):
                        n += 1
                db.set_query_count(conn, qid, n)
                conn.commit()
                total += n
            failures = failures + 1 if day_failed else 0
            print(f"  {day if daily else day.strftime('%Y-%m')}: {len(seen)} links")
    return total
