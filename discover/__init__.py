"""
discover/ — finding CANDIDATE URLs (article addresses that might be relevant).

Four methods, each in its own file:
  sitemaps.py       the lists of pages that websites publish for search engines
  archives.py       the outlet's "archives of the day" pages
  google_news.py    Google News searches, one week at a time
  mediacloud_src.py Media Cloud (academic news archive), optional

All of them call `register_url()` below, which:
  * checks the URL belongs to one of our outlets,
  * drops unwanted sections (url_must_not_contain),
  * drops URLs whose date is clearly outside the date range,
  * applies the slug pre-filter (see config.yaml -> discovery.prefilter),
  * stores the URL and which query found it.
"""
import datetime as dt
import re
from urllib.parse import unquote, urlparse

import db
from terms import load_terms, normalize, term_to_regex

# Date patterns commonly found in news URLs
# Years 19xx and 20xx are both recognised: some outlets (e.g. Le Monde) publish
# sitemaps going back to the 1940s, and those must be recognised as OLD so they are skipped.
_YEAR = r"((?:19|20)\d{2})"
_DATE_PATTERNS = [
    re.compile(r"/" + _YEAR + r"/(\d{1,2})/(\d{1,2})(?:/|$)"),   # /2026/03/02/
    re.compile(r"(?<!\d)" + _YEAR + r"-(\d{2})-(\d{2})(?!\d)"),    # 2026-03-02
    re.compile(r"(?<!\d)(\d{2})-(\d{2})-" + _YEAR + r"(?!\d)"),    # 02-03-2026 (day-month-year)
    # 20260302 — only right after "-", "/" or "." so that article ID numbers
    # (e.g. "_20251234") are not mistaken for dates
    re.compile(r"(?<=[-/.])" + _YEAR + r"(\d{2})(\d{2})(?!\d)"),
]
_MONTH_PATTERNS = [
    re.compile(r"(?<!\d)" + _YEAR + r"[-/_](\d{2})(?!\d)"),        # 2026-03 or 2026/03
    re.compile(r"(?<=[-_])" + _YEAR + r"(\d{2})(?=\.)"),            # contents_202603.xml (RFI)
]


def date_from_text(text):
    """Find a date (datetime.date) in a URL or file name, or None."""
    for i, rx in enumerate(_DATE_PATTERNS):
        m = rx.search(text)
        if m:
            a, b, c = (int(x) for x in m.groups())
            y, mo, d = (c, b, a) if i == 2 else (a, b, c)
            try:
                return dt.date(y, mo, d)
            except ValueError:
                continue
    return None


def month_from_text(text):
    """Find a (year, month) in a sitemap file name such as sitemap-2026-03.xml."""
    d = date_from_text(text)
    if d:
        return d.year, d.month
    for rx in _MONTH_PATTERNS:
        m = rx.search(text)
        if m:
            y, mo = int(m.group(1)), int(m.group(2))
            if 1 <= mo <= 12:
                return y, mo
    return None


# A year on its own in a sitemap FILE NAME, e.g. "sitemap_articles_2025.xml" (France 3)
# or "sitemap-municipales-2014.xml" (Figaro). It must come right after "-", "_" or "/"
# and be followed by ".", "-", "_" or "/", so that things like "from=2000" are not read as years.
_YEAR_ONLY = re.compile(r"(?<=[-_/])((?:19|20)\d{2})(?=[._/-])")


def year_from_text(text):
    """Find a year alone in a sitemap address, or None."""
    m = _YEAR_ONLY.search(text)
    return int(m.group(1)) if m else None


def parse_date(value):
    """'2026-03-02T10:00:00+01:00' -> date(2026, 3, 2). Returns None if impossible."""
    if not value:
        return None
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(value).strip())
    if m:
        try:
            return dt.date(*(int(x) for x in m.groups()))
        except ValueError:
            return None
    return None


class SlugFilter:
    """Checks whether the words of a URL contain at least one search term (either group)."""

    def __init__(self, matching_config, extra_terms=()):
        # Terms marked `url_prefilter: false` are not used here: in web addresses
        # everything is lowercase, so "AI" would match "j-ai" (= "j'ai") in thousands of headlines.
        self.terms = [t for t in load_terms(matching_config) if t.url_prefilter]
        # In URLs everything is lowercase, so ignore case for all terms here.
        self.patterns = [re.compile(t.regex, re.IGNORECASE) for t in self.terms]
        # Outlet-specific extra words (config.yaml -> prefilter_extra_terms), e.g. "ai" for
        # Politico, whose addresses are in English (no "j'ai" problem there).
        self.patterns += [re.compile(term_to_regex(w), re.IGNORECASE) for w in extra_terms]

    # Some outlets (Politico, Libération) drop the apostrophe in addresses and glue the
    # words: "l'IA" -> "lia", "l'intelligence" -> "lintelligence", "l'élection" -> "lelection".
    # So we ALSO test a version where l/d/qu before a vowel is split off ("lia" -> "l ia").
    # Both versions are tested (the split alone would break "deepfake" -> "d eepfake").
    _ELISION = re.compile(r"(?<![a-z0-9])(l|d|qu)(?=[aeiouyh][a-z])")

    def passes(self, url):
        path = unquote(urlparse(url).path)
        words = normalize(re.sub(r"[-_/.+]", " ", path)).lower()
        split = self._ELISION.sub(lambda m: m.group(1) + " ", words)
        return any(p.search(words) or p.search(split) for p in self.patterns)


class PrefilterBank:
    """One SlugFilter per outlet (outlets can add their own words). Returns 1/0."""

    def __init__(self, settings):
        self.settings = settings
        self.mode = settings.discovery.get("prefilter", "none")
        self._cache = {}

    def passes(self, outlet, url, title_hint=None):
        if self.mode != "slug_any":
            return 1
        name = outlet["name"]
        if name not in self._cache:
            self._cache[name] = SlugFilter(self.settings.matching, outlet.get("prefilter_extra_terms") or [])
        sf = self._cache[name]
        return int(sf.passes(url) or (title_hint is not None and sf.passes("/" + title_hint)))


class Registrar:
    """Shared logic to store a discovered URL."""

    def __init__(self, conn, settings):
        self.conn = conn
        self.settings = settings
        self.source_ids = db.sync_sources(conn, settings)
        self.filters = PrefilterBank(settings)
        margin = dt.timedelta(days=2)
        self.min_date = settings.start_date - margin
        self.max_date = settings.end_date + margin

    def register_url(self, url, query_id, rank=None, date_hint=None, title_hint=None,
                     always_fetch=False):
        """Returns True if the URL was stored."""
        url = url.strip().split("#")[0]
        if url.startswith("http://"):       # all our outlets use https; avoids duplicates
            url = "https://" + url[len("http://"):]
        outlet = self.settings.outlet_for_url(url)
        if outlet is None or self.settings.url_is_excluded(outlet, url):
            return False
        d = parse_date(date_hint) or date_from_text(url)
        if d is not None and not (self.min_date <= d <= self.max_date):
            return False
        passes = 1 if always_fetch else self.filters.passes(outlet, url, title_hint)
        db.add_url(self.conn, url, self.source_ids[outlet["name"]], query_id, rank,
                   d.isoformat() if d else None, title_hint, passes)
        return True


def recompute_prefilter(conn, settings):
    """Re-apply the pre-filter to every URL still waiting to be downloaded, using the
    CURRENT config.yaml (so editing the terms also changes what gets downloaded).
    URLs found by keyword searches (Google News, Media Cloud) always stay in."""
    mode = settings.discovery.get("prefilter", "none")
    rows = conn.execute("""SELECT u.id, u.url, u.title_hint,
                              EXISTS(SELECT 1 FROM query_hits qh JOIN queries q ON q.id=qh.query_id
                                     WHERE qh.url_id=u.id AND q.method IN ('google_news','mediacloud')) AS searched
                           FROM urls u WHERE u.status IN ('pending', 'blocked_bot_protection',
                                                      'no_archive_copy', 'archive_failed')""").fetchall()
    bank = PrefilterBank(settings)
    changed = 0
    for r in rows:
        outlet = settings.outlet_for_url(r["url"])
        if mode != "slug_any" or r["searched"] or outlet is None:
            passes = 1
        else:
            passes = bank.passes(outlet, r["url"], r["title_hint"])
        cur = conn.execute("UPDATE urls SET passes_prefilter=? WHERE id=? AND passes_prefilter IS NOT ?",
                           (passes, r["id"], passes))
        changed += cur.rowcount
    conn.commit()
    if changed:
        print(f"Pre-filter re-applied with the current terms: {changed} URLs changed.")
