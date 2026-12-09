"""
discover/sitemaps.py — reads XML sitemaps.

A sitemap is a file a website publishes so search engines can find all its
pages. Two kinds exist:
  * a "sitemap index": a list of OTHER sitemap files (often one per day/month/year)
        <sitemapindex><sitemap><loc>https://site/sitemap-2026-03.xml</loc>...</sitemap></sitemapindex>
  * a "urlset": the actual list of pages
        <urlset><url><loc>https://site/article.html</loc><lastmod>2026-03-02</lastmod></url>...</urlset>

We start from the sitemaps listed in each site's robots.txt (+ any you add in
config.yaml), follow the index files, and register every article URL.

Which sitemap files are read? (decided by `sitemap_decision` below)
  1. Files whose address contains a SKIP word are never read (election results,
     commune pages, videos, promo codes...). This was the cause of huge
     candidate counts: Figaro and Le Monde list ~35,000 results pages per election.
  2. Files whose address contains a date are read only if that date is inside
     your period: a day (2026-02-14), a month (2026-02) or a year alone (_2025.xml).
  3. Files with NO date in their address:
       - an index (list of sitemaps) is opened, to look at the files it lists;
       - a list of pages is SKIPPED, unless the outlet has `read_undated_sitemaps: true`
         in config.yaml. Undated lists are mostly non-article pages (sections,
         topics, communes, the "last 48 hours" news sitemap...).

Libération's sitemaps are different (paged lists per section); see paged_sitemaps() below.
"""
import datetime as dt
import gzip

from lxml import etree

import db
from discover import date_from_text, month_from_text, parse_date, year_from_text

# Sitemap files whose address contains one of these words are never read
# (they list results pages, images, videos, tag pages... not articles). Edit if needed.
SKIP_SITEMAP_WORDS = [
    "election", "resultats", "results",          # election-results pages, one per commune
    "communes", "listes", "vide-greniers", "locales", "regions-departements",   # ici local pages
    "codes-promo", "image", "video", "audio", "direct_tv", "podcast", "emissions",
    # careful with short words: "tag" alone would also match "bre-tag-ne"
    "/tag/", "/tags/", "sitemap_tag", "sitemap-tag", "tags.xml",
    "topics", "sections", "taxonomy", "searchdex", "author", "auteur",
    "statics", "page-", "/sport/",
]
MAX_DEPTH = 4


def parse_sitemap(content):
    """Parse sitemap bytes. Returns ("index"|"urlset", list of dicts)."""
    if content[:2] == b"\x1f\x8b":            # gzip-compressed (.xml.gz)
        content = gzip.decompress(content)
    parser = etree.XMLParser(recover=True, huge_tree=True)
    root = etree.fromstring(content, parser=parser)
    if root is None:
        return "urlset", []
    kind = "index" if etree.QName(root).localname == "sitemapindex" else "urlset"
    entries = []
    for node in root:
        if not isinstance(node.tag, str):
            continue
        item = {}
        # iterate over all descendants and read them by "local name" (ignores XML namespaces)
        for child in node.iter():
            if not isinstance(child.tag, str):
                continue
            name = etree.QName(child).localname
            text = (child.text or "").strip()
            if name == "loc" and "loc" not in item:
                item["loc"] = text
            elif name == "lastmod":
                item["lastmod"] = text
            elif name == "publication_date":          # Google News sitemap extension
                item["pub_date"] = text
            elif name == "title":
                item["title"] = text
        if item.get("loc"):
            entries.append(item)
    return kind, entries


def to_https(url):
    """All our outlets use https. Some sitemaps still list old "http://" addresses
    (France 3), which can fail or create duplicates: always use https."""
    return "https://" + url[len("http://"):] if url.startswith("http://") else url


def sitemap_date_status(loc, start, end):
    """Does the sitemap ADDRESS say which period it covers?
    Returns "in" (inside our period), "out" (outside) or "undated"."""
    ym = month_from_text(loc)
    if ym is not None:
        return "in" if (start.year, start.month) <= ym <= (end.year, end.month) else "out"
    y = year_from_text(loc)
    if y is not None:
        return "in" if start.year <= y <= end.year else "out"
    return "undated"


def sitemap_decision(loc, start, end, outlet=None, lastmod=None):
    """Should this sitemap file be downloaded? Returns (True/False, reason)."""
    low = loc.lower()
    # an outlet can re-allow some skipped kinds, e.g. franceinfo's video sitemaps (TV reports)
    allowed = [a.lower() for a in ((outlet or {}).get("allow_sitemap_words") or [])]
    for w in SKIP_SITEMAP_WORDS:
        if w in low and not any(a in low for a in allowed):
            return False, f"skip word '{w}'"
    if outlet and any(bad.lower() in low for bad in (outlet.get("url_must_not_contain") or [])):
        return False, "excluded section"
    status = sitemap_date_status(low, start, end)
    if status == "out":
        return False, "outside the date range"
    lm = parse_date(lastmod)
    if status == "undated" and lm is not None and lm < start:
        return False, "not modified since before the start date"
    return True, status


# Kept for backwards compatibility with older code/tests.
def child_sitemap_in_range(entry, start, end, outlet=None):
    return sitemap_decision(entry["loc"], start, end, outlet, entry.get("lastmod"))[0]


def register_entries(conn, registrar, entries, qid, start):
    """Register the article URLs of one sitemap file. Returns how many were kept."""
    n = 0
    for rank, e in enumerate(entries, 1):
        date_hint = e.get("pub_date")
        # lastmod = last MODIFICATION: only use it to drop pages older than the start
        if not date_hint and date_from_text(e["loc"]) is None:
            lm = parse_date(e.get("lastmod"))
            if lm is not None and lm < start - dt.timedelta(days=2):
                continue
        if registrar.register_url(e["loc"], qid, rank, date_hint, e.get("title")):
            n += 1
    db.set_query_count(conn, qid, n)
    conn.commit()
    return n


def discover_sitemaps(conn, settings, client, registrar, run_id):
    start, end = settings.start_date, settings.end_date
    total = 0
    for outlet in settings.outlets:
        if outlet.get("paged_sitemaps"):
            total += paged_sitemaps(conn, settings, client, registrar, run_id, outlet)
            continue
        if outlet.get("europresse_only"):
            print(f"[sitemaps] {outlet['name']}: collected through Europresse only (import-europresse)")
            continue
        roots = list(outlet.get("sitemaps") or [])
        if outlet.get("robots_sitemaps", True):        # RFI: false, only the French sitemaps listed in config
            for domain in outlet["domains"]:
                roots += client.sitemaps_from_robots(domain)
        roots = list(dict.fromkeys(roots))      # remove duplicates, keep order
        read_undated = bool(outlet.get("read_undated_sitemaps", False))
        print(f"[sitemaps] {outlet['name']}: {len(roots)} root sitemap(s)")
        seen = set()
        queue = [(to_https(u), 0) for u in roots]
        n_outlet = 0
        while queue:
            sm_url, depth = queue.pop(0)
            if sm_url in seen or depth > MAX_DEPTH:
                continue
            seen.add(sm_url)
            ok, why = sitemap_decision(sm_url, start, end, outlet)
            if not ok:
                if depth == 0:
                    print(f"  - skipped {sm_url} ({why})")
                continue
            dated = why == "in"
            # Dated sitemaps (e.g. sitemap-2025-10.xml) never change: skip if already done.
            if dated and db.query_already_done(conn, "sitemap", sm_url):
                continue
            try:
                resp = client.get(sm_url)
            except Exception as e:
                print(f"  ! {sm_url}: {e}")
                continue
            if resp is None or resp.status_code != 200:
                print(f"  ! {sm_url}: {'blocked by robots.txt' if resp is None else 'HTTP ' + str(resp.status_code)}")
                continue
            kind, entries = parse_sitemap(resp.content)
            if kind == "index":
                for e in entries:
                    if sitemap_decision(e["loc"], start, end, outlet, e.get("lastmod"))[0]:
                        queue.append((to_https(e["loc"]), depth + 1))
                continue
            if not dated and not read_undated:
                print(f"  - skipped {sm_url} (no date in its address; set read_undated_sitemaps: true to read it)")
                continue
            qid = db.get_or_create_query(conn, "sitemap", sm_url, run_id=run_id)
            n = register_entries(conn, registrar, entries, qid, start)
            n_outlet += n
            print(f"  {sm_url}: {n} URLs kept as candidates")
        already = conn.execute("SELECT COUNT(*) FROM urls u JOIN sources s ON s.id=u.source_id WHERE s.name=?",
                               (outlet["name"],)).fetchone()[0]
        if n_outlet == 0 and already == 0:
            note = ("normal: its articles come from its archive pages, read next"
                    if outlet.get("archive") else
                    "check its robots.txt / sitemaps (README §8), or use Media Cloud")
            print(f"  ! {outlet['name']}: no candidate URLs from sitemaps ({note}).")
        total += n_outlet
    return total


# --------------------------------------------------------------------------
# Paged sitemaps (Libération)
# --------------------------------------------------------------------------
# Libération's main sitemap only contains the ~10,000 most recent articles (a few
# months), so it does not reach back to our period. Its per-SECTION sitemaps go
# back much further. Each is a list of 100 articles, newest first:
#   .../sitemap/category/politique/?outputType=xml&from=0     (newest 100)
#   .../sitemap/category/politique/?outputType=xml&from=100   (the next 100) ...
# We jump quickly to the pages covering our period (binary search), then read
# page after page until the articles are older than the start date.

def _page_dates(entries):
    dates = []
    for e in entries:
        d = date_from_text(e["loc"]) or parse_date(e.get("lastmod"))
        if d:
            dates.append(d)
    return dates


def paged_sitemaps(conn, settings, client, registrar, run_id, outlet):
    cfg = outlet["paged_sitemaps"]
    template, step = cfg["url_template"], int(cfg.get("page_size", 100))
    max_offset = int(cfg.get("max_offset", 9900))
    start, end = settings.start_date, settings.end_date
    total = 0
    print(f"[sitemaps] {outlet['name']}: paged section sitemaps")

    def fetch_page(section, offset):
        url = template.replace("{section}", section).replace("{offset}", str(offset))
        try:
            resp = client.get(url)
        except Exception as e:
            print(f"  ! {url}: {e}")
            return url, None
        if resp is None or resp.status_code != 200:
            return url, None
        return url, parse_sitemap(resp.content)[1]

    for section in cfg["sections"]:
        # 1. binary search for the first page whose NEWEST article is not after `end`
        lo, hi = 0, max_offset // step
        while lo < hi:
            mid = (lo + hi) // 2
            _, entries = fetch_page(section, mid * step)
            dates = _page_dates(entries or [])
            if entries and dates and min(dates) > end:
                lo = mid + 1          # this whole page is too recent: go further back
            else:
                hi = mid
        # 2. read pages from there until articles are older than `start`
        page, n_section = lo, 0
        while page * step <= max_offset:
            url, entries = fetch_page(section, page * step)
            if not entries:
                break
            qid = db.get_or_create_query(conn, "sitemap", url, run_id=run_id)
            n_section += register_entries(conn, registrar, entries, qid, start)
            dates = _page_dates(entries)
            if dates and max(dates) < start:
                break
            page += 1
        print(f"  {section}: {n_section} URLs kept as candidates")
        total += n_section
    return total
