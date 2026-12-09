"""
export.py — writes the corpus to Excel (and CSV) and reads your manual coding back.

Excel workbook tabs:
  README       what each tab is
  Articles     one row per article IN THE CORPUS (kept = AI AND election, in date range)
  Matches      one row per (article, term found): count, where, snippet
  Coding       the corpus articles with empty columns for you to fill in
  Validation   a random sample of corpus articles to hand-check precision
  Sources      outlets with counts
  Discovery    how many URLs each method found / how many ended in the corpus
  Terms        the exact term list and generated patterns used
  Runs         the log of every step run (for your methods section)

Full article text is NOT in Excel (cells are limited to 32,767 characters);
it is in the database (articles.body_text) and in data/csv/articles_fulltext.csv.
"""
import datetime as dt

import pandas as pd

import db

EXCEL_MAX = 32000

CODING_COLUMNS = ["coder", "relevant", "ai_use_type", "frame", "notes"]

README_ROWS = [
    ("Articles", "One row per article in the corpus. ai_terms_matched / election_terms_matched list the terms found; found_by = discovery method(s). "
                 "relevance_tier: central (AI in title/lead or 2+ AI+election paragraphs) / mention. "
                 "ai_basis: 'influence-operation terms only' = kept only thanks to désinformation, ingérence, Viginum... (may not involve AI). "
                 "same_text_as: other kept articles with mostly the same text (e.g. one AFP dispatch in several outlets)."),
    ("Matches", "One row per article x term: how often, whether in title/lead/body, and a snippet with the match in [brackets]."),
    ("Coding", "Fill the empty columns (coder, relevant = yes/no/unsure, ai_use_type, frame, notes), save, then run: python run.py import-coding"),
    ("Validation", "Random sample (fixed seed) of corpus articles. Mark relevant yes/no to estimate precision = yes / total."),
    ("Sources", "Outlets and counts: candidate URLs, downloaded, in corpus."),
    ("Discovery", "Per method: URLs found and URLs that ended in the corpus (shows what each method contributes)."),
    ("Terms", "The term list used for this export (term_list_version), with the generated regex."),
    ("Runs", "Log of every step run, with settings fingerprint and counts."),
    ("Coverage", "Only when Europresse was imported: for each outlet, where the kept articles' text comes from (Europresse, web/Internet Archive copy, both) and the kept articles NOT among the Europresse results (Europresse gaps)."),
    ("Not_downloaded", "Candidate URLs (passed the pre-filter) that could NOT be downloaded: blocked by bot protection, errors, or still pending. Retrieve them another way (e.g. Europresse) if needed."),
]


def _clean(df):
    """Make a DataFrame safe for Excel (truncate long text)."""
    for col in df.columns:
        if df[col].dtype == object:
            df[col] = df[col].map(lambda v: v[:EXCEL_MAX] if isinstance(v, str) and len(v) > EXCEL_MAX else v)
    return df


def run_export(conn, settings, sample_size=30, seed=2026):
    q = lambda sql: pd.read_sql_query(sql, conn)

    articles = q("SELECT * FROM article_summary WHERE kept=1 ORDER BY published_at, outlet")
    matches = q("""SELECT at.article_id, s.name AS outlet, a.published_at, a.title, t.term, t.term_group,
                          t.weak, at.count, at.in_title, at.in_lead, at.in_body, at.snippet
                   FROM article_terms at JOIN terms t ON t.id=at.term_id
                   JOIN articles a ON a.id=at.article_id JOIN sources s ON s.id=a.source_id
                   WHERE a.kept=1 ORDER BY at.article_id, t.term_group, t.term""")

    existing = q("SELECT * FROM coding")
    coding = articles[["article_id", "outlet", "published_at", "title", "url",
                       "ai_terms_matched", "election_terms_matched"]].copy()
    if len(existing):
        coding = coding.merge(existing.drop(columns=["coded_at"]), on="article_id", how="left")
    else:
        for c in CODING_COLUMNS:
            coding[c] = ""

    validation = articles.sample(n=min(sample_size, len(articles)), random_state=seed) \
        [["article_id", "outlet", "published_at", "title", "url", "ai_terms_matched",
          "election_terms_matched", "relevance_score"]].copy() if len(articles) else articles
    if len(validation):
        validation["relevant (yes/no)"] = ""
        validation["comment"] = ""

    sources = q("""SELECT s.name AS outlet, s.domains, s.paywall,
                      (SELECT COUNT(*) FROM urls u WHERE u.source_id=s.id) AS candidate_urls,
                      (SELECT COUNT(*) FROM urls u WHERE u.source_id=s.id AND u.passes_prefilter=1) AS passed_prefilter,
                      (SELECT COUNT(*) FROM urls u WHERE u.source_id=s.id AND u.status='fetched') AS downloaded,
                      (SELECT COUNT(*) FROM urls u WHERE u.source_id=s.id AND u.status IN ('failed','blocked_robots')) AS failed_or_blocked,
                      (SELECT COUNT(*) FROM articles a WHERE a.source_id=s.id AND a.kept=1) AS in_corpus,
                      (SELECT COUNT(*) FROM articles a WHERE a.source_id=s.id AND a.kept=1 AND a.is_paywalled=1) AS in_corpus_paywalled
                   FROM sources s ORDER BY s.name""")
    discovery = q("""SELECT q.method, COUNT(DISTINCT q.id) AS n_queries, COUNT(DISTINCT qh.url_id) AS urls_found,
                        COUNT(DISTINCT CASE WHEN a.kept=1 THEN a.id END) AS urls_in_corpus
                     FROM queries q LEFT JOIN query_hits qh ON qh.query_id=q.id
                     LEFT JOIN articles a ON a.url_id=qh.url_id GROUP BY q.method""")
    terms = q("SELECT term_group, term, weak, case_sensitive, lang, regex, term_list_version FROM terms ORDER BY term_group, id")
    term_freq = q("""SELECT t.term_group, t.term, COUNT(*) AS n_articles_in_corpus
                     FROM article_terms at JOIN terms t ON t.id=at.term_id JOIN articles a ON a.id=at.article_id
                     WHERE a.kept=1 GROUP BY t.id""")
    terms = terms.merge(term_freq, on=["term_group", "term"], how="left").fillna({"n_articles_in_corpus": 0})
    runs = q("SELECT * FROM runs ORDER BY id")
    not_downloaded = q("""SELECT s.name AS outlet, u.date_hint, u.title_hint, u.url, u.status, u.http_status, u.error,
                             (SELECT group_concat(DISTINCT q.method) FROM query_hits qh JOIN queries q ON q.id=qh.query_id
                                WHERE qh.url_id=u.id) AS found_by
                          FROM urls u JOIN sources s ON s.id=u.source_id
                          WHERE u.passes_prefilter=1 AND u.status NOT IN ('fetched', 'skipped_out_of_range')
                          ORDER BY s.name, u.date_hint""")

    coverage = q("""
        SELECT s.name AS outlet,
          COUNT(*)                                                                  AS kept_articles,
          SUM(u.europresse_id IS NOT NULL)                                          AS in_europresse_results,
          SUM(u.europresse_id IS NOT NULL AND u.archive_url IS NOT NULL)            AS in_europresse_and_web_copy,
          SUM(u.url LIKE 'europresse:%')                                            AS europresse_only_not_in_web_list,
          SUM(u.europresse_id IS NULL)                                              AS NOT_in_europresse_results,
          SUM(u.fetched_via = 'europresse')                                         AS text_from_europresse,
          SUM(u.fetched_via = 'wayback')                                            AS text_from_internet_archive,
          SUM(COALESCE(u.fetched_via, 'direct') = 'direct')                         AS text_from_direct_download
        FROM articles a JOIN urls u ON u.id = a.url_id JOIN sources s ON s.id = a.source_id
        WHERE a.kept = 1 AND s.id IN (SELECT DISTINCT source_id FROM urls WHERE europresse_id IS NOT NULL)
        GROUP BY s.name ORDER BY s.name""")
    if len(coverage):
        waiting = q("""SELECT s.name AS outlet, COUNT(*) AS candidates_never_downloaded
                       FROM urls u JOIN sources s ON s.id = u.source_id
                       WHERE u.passes_prefilter = 1 AND u.status IN ('pending','blocked_bot_protection','no_archive_copy','archive_failed')
                       GROUP BY s.name""")
        coverage = coverage.merge(waiting, on="outlet", how="left").fillna({"candidates_never_downloaded": 0})

    readme = pd.DataFrame(README_ROWS, columns=["tab", "content"])
    readme.loc[len(readme)] = ("Exported", dt.datetime.now().isoformat(timespec="seconds"))
    readme.loc[len(readme)] = ("Date range", f"{settings.start_date} to {settings.end_date}")
    readme.loc[len(readme)] = ("Term list version", settings.term_list_version)
    readme.loc[len(readme)] = ("Settings fingerprint", settings.config_fingerprint())

    settings.export_excel.parent.mkdir(parents=True, exist_ok=True)
    sheets = {"README": readme, "Articles": articles, "Matches": matches, "Coding": coding,
              "Validation": validation, "Sources": sources, "Discovery": discovery,
              "Terms": terms, "Runs": runs, "Coverage": coverage, "Not_downloaded": not_downloaded}
    with pd.ExcelWriter(settings.export_excel, engine="openpyxl") as xl:
        for name, df in sheets.items():
            _clean(df.copy()).to_excel(xl, sheet_name=name, index=False)
            ws = xl.sheets[name]
            ws.freeze_panes = "A2"
            ws.auto_filter.ref = ws.dimensions
            for col in ws.columns:   # reasonable column widths
                width = max((len(str(c.value)) for c in col[:50] if c.value is not None), default=8)
                ws.column_dimensions[col[0].column_letter].width = min(max(8, width + 2), 60)

    # CSV copies (open in any software; full text included)
    settings.export_csv_dir.mkdir(parents=True, exist_ok=True)
    for name, df in sheets.items():
        if name != "README":
            df.to_csv(settings.export_csv_dir / f"{name.lower()}.csv", index=False, encoding="utf-8-sig")
    q("""SELECT a.id AS article_id, s.name AS outlet, a.published_at, a.title, a.subtitle, a.url, a.body_text
         FROM articles a JOIN sources s ON s.id=a.source_id WHERE a.kept=1 ORDER BY a.published_at""") \
        .to_csv(settings.export_csv_dir / "articles_fulltext.csv", index=False, encoding="utf-8-sig")

    print(f"Exported {len(articles)} corpus articles to {settings.export_excel} and {settings.export_csv_dir}/")
    return len(articles)


def run_import_coding(conn, settings):
    """Read the 'Coding' tab of the Excel file back into the `coding` table."""
    df = pd.read_excel(settings.export_excel, sheet_name="Coding").fillna("")
    n = 0
    for _, r in df.iterrows():
        if not str(r.get("relevant", "")).strip() and not str(r.get("notes", "")).strip():
            continue
        conn.execute(
            """INSERT INTO coding(article_id, coder, relevant, ai_use_type, frame, notes, coded_at)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(article_id, coder) DO UPDATE SET relevant=excluded.relevant,
                 ai_use_type=excluded.ai_use_type, frame=excluded.frame, notes=excluded.notes,
                 coded_at=excluded.coded_at""",
            (int(r["article_id"]), str(r.get("coder", "")) or "default", str(r.get("relevant", "")),
             str(r.get("ai_use_type", "")), str(r.get("frame", "")), str(r.get("notes", "")), db.now()),
        )
        n += 1
    conn.commit()
    print(f"Imported {n} coded rows.")
