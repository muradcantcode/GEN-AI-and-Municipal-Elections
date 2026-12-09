"""
db.py — everything about the SQLite database.

SQLite is a database stored in ONE file (data/corpus.db). No server needed.
You can open it with:
  - DB Browser for SQLite (free app, point-and-click):  https://sqlitebrowser.org
  - Datasette (in your web browser):  datasette data/corpus.db

TABLES (how they connect):

  sources ──< urls ──< query_hits >── queries
                │
                └── articles ──< article_terms >── terms
                         │
                         └──< coding   (your manual annotations)

  runs : one row per time you ran a step (the "lab notebook")
"""
import sqlite3

SCHEMA = """
-- One row per news outlet.
CREATE TABLE IF NOT EXISTS sources (
    id          INTEGER PRIMARY KEY,
    name        TEXT UNIQUE NOT NULL,
    main_domain TEXT,
    domains     TEXT,          -- all domains, comma separated
    paywall     TEXT
);

-- Every candidate URL found during discovery (before downloading).
CREATE TABLE IF NOT EXISTS urls (
    id             INTEGER PRIMARY KEY,
    url            TEXT UNIQUE NOT NULL,
    source_id      INTEGER REFERENCES sources(id),
    date_hint      TEXT,       -- date known before download (sitemap / URL / search result)
    title_hint     TEXT,       -- title known before download, if any
    first_seen_at  TEXT,
    passes_prefilter INTEGER,  -- 1 = will be downloaded, 0 = skipped by the slug pre-filter
    status         TEXT DEFAULT 'pending',  -- pending / fetched / failed / blocked_robots / skipped
    http_status    INTEGER,
    error          TEXT,
    final_url      TEXT,       -- after redirects
    html_path      TEXT,       -- where the raw page is saved
    fetched_at     TEXT,
    fetched_via    TEXT,       -- direct / wayback (Internet Archive copy)
    archive_timestamp TEXT,    -- date of the Internet Archive copy (YYYYMMDDhhmmss)
    archive_url    TEXT,       -- address of the Internet Archive copy
    europresse_id  TEXT        -- Europresse document ID(s) (import-europresse), " | " between print/web versions
);

-- How URLs were found. One "query" = one sitemap file, one archive day,
-- one Google News search, etc.
CREATE TABLE IF NOT EXISTS queries (
    id           INTEGER PRIMARY KEY,
    method       TEXT NOT NULL,   -- sitemap / archive / google_news / mediacloud
    query_string TEXT NOT NULL,   -- the sitemap URL, the search text...
    window_start TEXT,
    window_end   TEXT,
    run_id       INTEGER REFERENCES runs(id),
    n_results    INTEGER,
    UNIQUE(method, query_string, window_start, window_end)
);

-- Which query found which URL (a URL can be found by several methods:
-- useful for measuring how complete each method is).
CREATE TABLE IF NOT EXISTS query_hits (
    query_id INTEGER REFERENCES queries(id),
    url_id   INTEGER REFERENCES urls(id),
    rank     INTEGER,
    PRIMARY KEY (query_id, url_id)
);

-- One row per downloaded and parsed article.
CREATE TABLE IF NOT EXISTS articles (
    id             INTEGER PRIMARY KEY,
    url_id         INTEGER UNIQUE REFERENCES urls(id),
    source_id      INTEGER REFERENCES sources(id),
    url            TEXT,
    canonical_url  TEXT,
    title          TEXT,
    subtitle       TEXT,       -- the "chapô" / lead / description
    author         TEXT,
    published_at   TEXT,       -- YYYY-MM-DD or full timestamp
    updated_at     TEXT,
    section        TEXT,
    tags           TEXT,
    language       TEXT,
    word_count     INTEGER,
    body_text      TEXT,
    is_paywalled   INTEGER,    -- 1 = page says it is for subscribers (text likely truncated)
    in_date_range  INTEGER,    -- 1 = published_at inside config dates
    -- filled by the "match" step:
    ai_ok          INTEGER,    -- group "ai" satisfied
    election_ok    INTEGER,    -- group "election" satisfied
    kept           INTEGER,    -- ai_ok AND election_ok AND in_date_range  => in the corpus
    relevance_score REAL,      -- heuristic for sorting only (see match.py)
    paragraphs_both INTEGER,   -- paragraphs containing an AI term AND an election term
    relevance_tier TEXT,       -- central / mention (see match.py)
    ai_basis       TEXT,       -- "AI terms" / "influence-operation terms only" (see match.py)
    same_text_as   TEXT,       -- other kept articles with mostly the same text, e.g. "AFP #812"
    is_live_blog   INTEGER,    -- 1 = "EN DIRECT" live page (long, mentions everything)
    matched_at     TEXT,
    content_hash   TEXT,       -- to detect duplicates (same text, different URL)
    extracted_at   TEXT
);

-- The term list used by the latest "match" run.
CREATE TABLE IF NOT EXISTS terms (
    id             INTEGER PRIMARY KEY,
    term           TEXT NOT NULL,
    term_group     TEXT NOT NULL,   -- ai / election
    weak           INTEGER,
    case_sensitive INTEGER,
    lang           TEXT,
    regex          TEXT,
    term_list_version TEXT,
    UNIQUE(term, term_group)
);

-- One row per (article, term) found.
CREATE TABLE IF NOT EXISTS article_terms (
    article_id INTEGER REFERENCES articles(id),
    term_id    INTEGER REFERENCES terms(id),
    count      INTEGER,
    in_title   INTEGER,
    in_lead    INTEGER,
    in_body    INTEGER,
    snippet    TEXT,       -- first occurrence with some context
    PRIMARY KEY (article_id, term_id)
);

-- Your manual coding (filled via Excel then imported, or directly in DB Browser).
CREATE TABLE IF NOT EXISTS coding (
    article_id INTEGER REFERENCES articles(id),
    coder      TEXT,
    relevant   TEXT,      -- yes / no / unsure
    ai_use_type TEXT,     -- e.g. deepfake, campaign tool, chatbot advice, regulation...
    frame      TEXT,
    notes      TEXT,
    coded_at   TEXT,
    PRIMARY KEY (article_id, coder)
);

-- Lab notebook: one row per step executed.
CREATE TABLE IF NOT EXISTS runs (
    id           INTEGER PRIMARY KEY,
    step         TEXT,
    started_at   TEXT,
    finished_at  TEXT,
    config_fingerprint TEXT,
    term_list_version  TEXT,
    params       TEXT,     -- JSON
    summary      TEXT      -- JSON with counts
);

CREATE INDEX IF NOT EXISTS idx_urls_status ON urls(status);
CREATE INDEX IF NOT EXISTS idx_articles_kept ON articles(kept);

-- Full-text search over articles (lets you search the corpus like Google:
--   SELECT * FROM articles_fts WHERE articles_fts MATCH 'deepfake AND maire';)
CREATE VIRTUAL TABLE IF NOT EXISTS articles_fts USING fts5(
    title, subtitle, body_text, content='articles', content_rowid='id'
);

-- Convenience view: one row per article with its matched terms listed.
-- This is what becomes the "Articles" tab in Excel.
DROP VIEW IF EXISTS article_summary;
CREATE VIEW article_summary AS
SELECT
    a.id                AS article_id,
    s.name              AS outlet,
    a.published_at,
    a.title,
    a.subtitle,
    a.author,
    a.section,
    a.url,
    a.language,
    a.word_count,
    a.is_paywalled,
    a.kept,
    a.relevance_tier,
    a.ai_basis,
    a.same_text_as,
    a.is_live_blog,
    a.relevance_score,
    a.paragraphs_both,
    (SELECT group_concat(t.term, ' | ') FROM article_terms at JOIN terms t ON t.id = at.term_id
       WHERE at.article_id = a.id AND t.term_group = 'ai')        AS ai_terms_matched,
    (SELECT group_concat(t.term, ' | ') FROM article_terms at JOIN terms t ON t.id = at.term_id
       WHERE at.article_id = a.id AND t.term_group = 'election')  AS election_terms_matched,
    (SELECT group_concat(DISTINCT q.method) FROM query_hits qh JOIN queries q ON q.id = qh.query_id
       WHERE qh.url_id = a.url_id)                                AS found_by,
    (SELECT COALESCE(u.fetched_via, 'direct') FROM urls u WHERE u.id = a.url_id)  AS downloaded_via,
    CASE WHEN EXISTS (SELECT 1 FROM query_hits qh JOIN queries q ON q.id = qh.query_id
                      WHERE qh.url_id = a.url_id AND q.query_string LIKE '%/video/%')
              OR a.url LIKE '%/replay-%' OR a.url LIKE '%/vid%C3%A9o/%' OR a.url LIKE '%/vidéo/%'
         THEN 'video'
         WHEN a.url LIKE '%/podcasts/%' THEN 'audio'
         ELSE 'text' END                                          AS media_type,
    (SELECT u.archive_url FROM urls u WHERE u.id = a.url_id)      AS archive_copy,
    (SELECT u.europresse_id FROM urls u WHERE u.id = a.url_id)    AS europresse_id,
    a.tags
FROM articles a
JOIN sources s ON s.id = a.source_id;
"""


def connect(path):
    """Open (and if needed create) the database."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=60)   # wait up to 60 s if another step is writing
    conn.row_factory = sqlite3.Row          # rows behave like dictionaries
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")  # safer if the program is interrupted
    _add_missing_columns(conn)
    conn.executescript(SCHEMA)
    return conn


# Columns added in later versions: added automatically to databases created before.
_NEW_COLUMNS = {"articles": [("relevance_tier", "TEXT"), ("is_live_blog", "INTEGER"), ("ai_basis", "TEXT"),
                             ("same_text_as", "TEXT")],
                "urls": [("fetched_via", "TEXT"), ("archive_timestamp", "TEXT"), ("archive_url", "TEXT"),
                         ("europresse_id", "TEXT")]}


def _add_missing_columns(conn):
    for table, cols in _NEW_COLUMNS.items():
        existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if not existing:          # brand-new database: the CREATE TABLE has the columns
            continue
        for name, typ in cols:
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {typ}")
    conn.commit()


def now():
    import datetime as dt
    return dt.datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------- sources
def sync_sources(conn, settings):
    """Make sure every outlet in config.yaml has a row in `sources`. Returns {name: id}."""
    for o in settings.outlets:
        conn.execute(
            """INSERT INTO sources(name, main_domain, domains, paywall) VALUES (?,?,?,?)
               ON CONFLICT(name) DO UPDATE SET main_domain=excluded.main_domain,
                   domains=excluded.domains, paywall=excluded.paywall""",
            (o["name"], o["domains"][0], ",".join(o["domains"]), str(o.get("paywall"))),
        )
    conn.commit()
    return {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM sources")}


# ---------------------------------------------------------------- runs
def start_run(conn, settings, step, params=None):
    import json
    cur = conn.execute(
        "INSERT INTO runs(step, started_at, config_fingerprint, term_list_version, params) VALUES (?,?,?,?,?)",
        (step, now(), settings.config_fingerprint(), settings.term_list_version,
         json.dumps(params or {}, ensure_ascii=False)),
    )
    conn.commit()
    return cur.lastrowid


def finish_run(conn, run_id, summary):
    import json
    conn.execute("UPDATE runs SET finished_at=?, summary=? WHERE id=?",
                 (now(), json.dumps(summary, ensure_ascii=False), run_id))
    conn.commit()


# ---------------------------------------------------------------- discovery
def get_or_create_query(conn, method, query_string, window_start=None, window_end=None, run_id=None):
    row = conn.execute(
        "SELECT id FROM queries WHERE method=? AND query_string=? AND window_start IS ? AND window_end IS ?",
        (method, query_string, window_start, window_end),
    ).fetchone()
    if row:
        return row["id"]
    cur = conn.execute(
        "INSERT INTO queries(method, query_string, window_start, window_end, run_id) VALUES (?,?,?,?,?)",
        (method, query_string, window_start, window_end, run_id),
    )
    return cur.lastrowid


def query_already_done(conn, method, query_string, window_start=None, window_end=None):
    """True if this exact query was already run and got results (lets you resume after a crash)."""
    row = conn.execute(
        """SELECT n_results FROM queries WHERE method=? AND query_string=?
           AND window_start IS ? AND window_end IS ?""",
        (method, query_string, window_start, window_end),
    ).fetchone()
    return row is not None and row["n_results"] is not None


def add_url(conn, url, source_id, query_id, rank=None, date_hint=None, title_hint=None,
            passes_prefilter=1):
    """Insert a candidate URL (or update it if already known) and record which query found it."""
    conn.execute(
        """INSERT INTO urls(url, source_id, date_hint, title_hint, first_seen_at, passes_prefilter)
           VALUES (?,?,?,?,?,?)
           ON CONFLICT(url) DO UPDATE SET
               date_hint = COALESCE(urls.date_hint, excluded.date_hint),
               title_hint = COALESCE(urls.title_hint, excluded.title_hint),
               passes_prefilter = MAX(urls.passes_prefilter, excluded.passes_prefilter)""",
        (url, source_id, date_hint, title_hint, now(), passes_prefilter),
    )
    url_id = conn.execute("SELECT id FROM urls WHERE url=?", (url,)).fetchone()["id"]
    conn.execute("INSERT OR IGNORE INTO query_hits(query_id, url_id, rank) VALUES (?,?,?)",
                 (query_id, url_id, rank))
    return url_id


def set_query_count(conn, query_id, n):
    conn.execute("UPDATE queries SET n_results=? WHERE id=?", (n, query_id))
