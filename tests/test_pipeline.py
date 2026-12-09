"""
Tests — run them with:   python -m pytest -q
They use small saved example files in tests/fixtures/ and never use the internet.
"""
import datetime as dt
import sys
from pathlib import Path

import openpyxl
import pytest

ROOT = Path(__file__).resolve().parents[1]
FIX = Path(__file__).resolve().parent / "fixtures"
sys.path.insert(0, str(ROOT))

import db  # noqa: E402
from discover import Registrar, SlugFilter, date_from_text  # noqa: E402
from discover.archives import archive_url, links_from_page  # noqa: E402
from discover.google_news import build_query  # noqa: E402
from discover.sitemaps import child_sitemap_in_range, parse_sitemap  # noqa: E402
from export import run_export  # noqa: E402
from extract import extract  # noqa: E402
from fetch import store_article  # noqa: E402
from match import match_article, run_match  # noqa: E402
from settings import Settings  # noqa: E402
from terms import compile_exclusions, load_terms  # noqa: E402


@pytest.fixture(scope="module")
def settings():
    return Settings(ROOT / "config.yaml")


@pytest.fixture(scope="module")
def terms(settings):
    return load_terms(settings.matching)


@pytest.fixture(scope="module")
def excl(settings):
    return compile_exclusions(settings.matching)


def found_terms(res):
    return {f["term"].term for f in res["found"]}


# ------------------------------------------------------------ term matching
@pytest.mark.parametrize("text,should_find,term", [
    ("Je n'ai pas d'avis, mais j'ai voté", False, "AI"),
    ("Il passe via Paris pour un débat social", False, "IA"),
    ("Le candidat utilise l’IA pour ses tracts", True, "IA"),
    ("Le candidat utilise l'ia pour ses tracts", False, "IA"),            # case-sensitive
    ("un outil d'intelligence-artificielle", True, "intelligence* artificielle*"),
    ("les intelligences artificielles", True, "intelligence* artificielle*"),
    ("Generative AI is changing campaigns", True, "AI"),
    ("des deepfakes ont circulé", True, "deepfake*"),
    ("une vidéo truquée du maire", True, "vidéo* truquée*"),
    ("une video truquee du maire", True, "vidéo* truquée*"),               # accents ignored
    ("Les élections municipales de mars", True, "élection* municipale*"),
    ("les elections municipales", True, "élection* municipale*"),
    ("la police municipale a verbalisé", False, "élection* municipale*"),
    ("Le modèle DALL-E", True, "DALL-E"),
])
def test_single_terms(terms, excl, text, should_find, term):
    res = match_article(text, "", "", terms, excl)
    assert (term in found_terms(res)) == should_find, found_terms(res)


def test_exclusion_claude_bartolone(terms, excl):
    res = match_article("", "", "Claude Bartolone était présent. Claude Bartolone a parlé.", terms, excl)
    assert "Claude" not in found_terms(res)


def test_weak_term_alone_not_enough(terms, excl):
    # "Claude" (weak AI term) + "municipales" (strong election term): AI group NOT satisfied
    res = match_article("Claude veut gagner les municipales", "", "", terms, excl)
    assert res["election_ok"] and not res["ai_ok"] and not res["kept"]


def test_two_weak_terms_are_enough(terms, excl):
    res = match_article("", "", "Désinformation et ingérence étrangère avant les municipales.", terms, excl)
    assert res["ai_ok"] and res["election_ok"] and res["kept"]


def test_ai_and_election_kept(terms, excl):
    res = match_article("Municipales : l’IA dans la campagne", "", "Un chatbot pour les électeurs.", terms, excl)
    assert res["kept"]
    assert res["relevance_score"] > 10


def test_ai_without_election_not_kept(terms, excl):
    res = match_article("ChatGPT lance une nouvelle version", "", "OpenAI annonce GPT-6.", terms, excl)
    assert res["ai_ok"] and not res["kept"]


def test_snippet_has_brackets(terms, excl):
    res = match_article("", "", "Bla bla. Le candidat a utilisé ChatGPT pour son programme. Fin.", terms, excl)
    snip = [f["snippet"] for f in res["found"] if f["term"].term == "ChatGPT"][0]
    assert "[ChatGPT]" in snip


# ------------------------------------------------------------ discovery
def test_date_from_url():
    assert date_from_text("https://www.lemonde.fr/x/article/2026/03/02/titre_1.html") == dt.date(2026, 3, 2)
    assert date_from_text("https://www.lefigaro.fr/politique/titre-20260302") == dt.date(2026, 3, 2)
    assert date_from_text("https://www.lemonde.fr/archives-du-monde/02-03-2026/") == dt.date(2026, 3, 2)
    assert date_from_text("https://www.liberation.fr/politique/titre_ABCDEF/") is None


def test_sitemap_index_filtering():
    kind, entries = parse_sitemap((FIX / "sitemap_index.xml").read_bytes())
    assert kind == "index" and len(entries) == 4
    keep = [e["loc"] for e in entries if child_sitemap_in_range(e, dt.date(2025, 9, 1), dt.date(2026, 3, 31))]
    assert keep == ["https://www.lemonde.fr/sitemap/articles/2026-02.xml"]


def test_sitemap_urlset_and_registrar(settings, tmp_path):
    kind, entries = parse_sitemap((FIX / "sitemap_urlset.xml").read_bytes())
    assert kind == "urlset" and len(entries) == 5
    assert entries[4]["pub_date"].startswith("2026-03-01") and entries[4]["title"] == "ChatGPT et les maires"

    conn = db.connect(tmp_path / "t.db")
    reg = Registrar(conn, settings)
    qid = db.get_or_create_query(conn, "sitemap", "test")
    stored = [reg.register_url(e["loc"], qid, i, e.get("pub_date"), e.get("title")) for i, e in enumerate(entries)]
    # municipales (ok) / sport (stored, but fails pre-filter) / 2024 (out of range) / video (excluded) / chatgpt (ok)
    assert stored == [True, True, False, False, True]
    rows = {r["url"].split("/")[-1]: r["passes_prefilter"] for r in conn.execute("SELECT * FROM urls")}
    assert rows["municipales-2026-l-ia-s-invite-dans-la-campagne_123.html"] == 1
    assert rows["le-psg-gagne_124.html"] == 0
    assert rows["sans-date-chatgpt_127.html"] == 1


def test_slug_filter(settings):
    sf = SlugFilter(settings.matching)
    assert sf.passes("https://www.lemonde.fr/pixels/article/2026/01/10/un-deepfake-du-maire_1.html")
    assert not sf.passes("https://www.lemonde.fr/sport/article/2026/01/10/le-psg-gagne_1.html")


def test_archive_helpers():
    t = "https://www.lemonde.fr/archives-du-monde/{dd}-{mm}-{yyyy}/{page}/"
    assert archive_url(t, dt.date(2026, 3, 2), 1) == "https://www.lemonde.fr/archives-du-monde/02-03-2026/"
    assert archive_url(t, dt.date(2026, 3, 2), 2) == "https://www.lemonde.fr/archives-du-monde/02-03-2026/2/"
    links = links_from_page((FIX / "archive_day.html").read_text(), "https://www.lemonde.fr/archives-du-monde/14-02-2026/",
                            r"^https://www\.lemonde\.fr/[a-z0-9-]+(/[a-z0-9-]+)*/article/\d{4}/\d{2}/\d{2}/")
    assert len(links) == 2


def test_google_query():
    q = build_query(["IA", "deepfake"], ["municipales"], "lemonde.fr", dt.date(2025, 9, 1), dt.date(2025, 9, 7))
    assert q == '("IA" OR "deepfake") ("municipales") site:lemonde.fr after:2025-09-01 before:2025-09-08'


# ------------------------------------------------------------ extraction
def test_extract_article():
    f = extract((FIX / "article.html").read_text(encoding="utf-8"), "https://www.lemonde.fr/x")
    assert f["title"].startswith("Municipales 2026")
    assert f["author"] == "Marie Dupont, Jean Martin"
    assert f["published_at"].startswith("2026-02-14")
    assert f["section"] == "Politique"
    assert f["is_paywalled"] == 1
    assert "chatbot" in f["body_text"] and "Accueil" not in f["body_text"]
    assert f["language"] == "fr"


# ------------------------------------------------------------ end to end (offline)
def test_end_to_end_offline(settings, tmp_path):
    settings.database = tmp_path / "corpus.db"
    settings.export_excel = tmp_path / "corpus.xlsx"
    settings.export_csv_dir = tmp_path / "csv"
    conn = db.connect(settings.database)
    reg = Registrar(conn, settings)
    qid = db.get_or_create_query(conn, "sitemap", "fixture")
    url = "https://www.lemonde.fr/politique/article/2026/02/14/municipales-2026-l-ia-s-invite-dans-la-campagne_123.html"
    reg.register_url(url, qid, 1)
    row = conn.execute("SELECT * FROM urls WHERE url=?", (url,)).fetchone()
    store_article(conn, settings, row, (FIX / "article.html").read_text(encoding="utf-8"), url)
    conn.commit()

    summary = run_match(conn, settings)
    assert summary["articles_analysed"] == 1 and summary["articles_kept"] == 1
    assert conn.execute("SELECT relevance_tier FROM articles").fetchone()[0] == "central"
    art = conn.execute("SELECT * FROM article_summary").fetchone()
    assert "IA" in art["ai_terms_matched"] and "Claude" not in art["ai_terms_matched"]
    assert art["found_by"] == "sitemap"
    assert conn.execute("SELECT COUNT(*) FROM articles_fts WHERE articles_fts MATCH 'deepfake'").fetchone()[0] == 1

    assert run_export(conn, settings) == 1
    wb = openpyxl.load_workbook(settings.export_excel)
    assert wb.sheetnames == ["README", "Articles", "Matches", "Coding", "Validation",
                             "Sources", "Discovery", "Terms", "Runs", "Coverage", "Not_downloaded"]
    assert (settings.export_csv_dir / "articles_fulltext.csv").exists()


# ------------------------------------------------------------ old-sitemap bug fix
def test_old_dates_recognised_and_ids_ignored():
    assert date_from_text("https://www.lemonde.fr/sitemap/articles/1953-05-18.xml") == dt.date(1953, 5, 18)
    assert date_from_text("https://www.lemonde.fr/politique/article/1962/10/01/titre_1.html") == dt.date(1962, 10, 1)
    assert date_from_text("https://www.example.fr/politique/titre_20251234.html") is None   # an ID, not a date


def test_index_skips_old_and_english_sitemaps(settings):
    lemonde = settings.outlets[0]
    start, end = dt.date(2025, 9, 1), dt.date(2026, 3, 31)
    entries = [
        {"loc": "https://www.lemonde.fr/sitemap/articles/1953-05-18.xml", "lastmod": "2026-11-01"},
        {"loc": "https://www.lemonde.fr/sitemap/articles/2026-02-14.xml"},
        {"loc": "https://www.lemonde.fr/en/sitemap_news.xml", "lastmod": "2026-11-01"},
    ]
    keep = [e["loc"] for e in entries if child_sitemap_in_range(e, start, end, lemonde)]
    assert keep == ["https://www.lemonde.fr/sitemap/articles/2026-02-14.xml"]


def test_fetch_skips_old_pending_urls_without_network(settings, tmp_path):
    from fetch import skip_out_of_range
    conn = db.connect(tmp_path / "old.db")
    src = db.sync_sources(conn, settings)["Le Monde"]
    qid = db.get_or_create_query(conn, "sitemap", "x")
    old = "https://www.lemonde.fr/politique/article/1962/10/01/vieux_1.html"
    new = "https://www.lemonde.fr/politique/article/2026/02/14/municipales-ia_2.html"
    undated = "https://www.lemonde.fr/politique/municipales-ia_3.html"
    for u in (old, new, undated):
        db.add_url(conn, u, src, qid)          # simulates URLs saved by the old buggy version
    rows = conn.execute("SELECT * FROM urls WHERE status='pending'").fetchall()
    kept = [r["url"] for r in skip_out_of_range(conn, settings, rows)]
    assert kept == [new, undated]
    assert conn.execute("SELECT status FROM urls WHERE url=?", (old,)).fetchone()[0] == "skipped_out_of_range"


# ------------------------------------------------------------ fixes after the first live run
from discover import year_from_text  # noqa: E402
from discover.sitemaps import paged_sitemaps, sitemap_decision  # noqa: E402

START, END = dt.date(2025, 9, 1), dt.date(2026, 3, 31)


@pytest.mark.parametrize("loc,expected", [
    # France 3: one file per region per year
    ("https://france3-regions.franceinfo.fr/sitemaps/bretagne/sitemap_articles_2025.xml", True),
    ("https://france3-regions.franceinfo.fr/sitemaps/bretagne/sitemap_articles_2026.xml", True),
    ("https://france3-regions.franceinfo.fr/sitemaps/bretagne/sitemap_articles_2023.xml", False),
    # election results / non-article sitemaps
    ("https://sitemaps.lefigaro.fr/lefigaro.fr/elections/resultats/sitemap-municipales-2026.xml", False),
    ("https://www.lemonde.fr/sitemap/elections/sitemap_elections_legislatives-2024.xml", False),
    ("https://statics.liberation.fr/datasource/elections/elections-results-sitemap.xml", False),
    ("https://www.lemonde.fr/sitemap/codes-promo.xml", False),
    ("https://www.ici.fr/sitemap-communes.xml", False),
    ("https://sitemaps.lefigaro.fr/lefigaro.fr/topics.xml", False),
    ("https://www.franceinfo.fr/sitemap/2026-02-video.xml", False),
    # normal dated article sitemaps
    ("https://www.franceinfo.fr/sitemap/2026-02-article.xml", True),
    ("https://www.ici.fr/sitemap-2026-02-0.xml", True),
    ("https://www.ici.fr/sitemap-2024-09-0.xml", False),
    ("https://sitemaps.lefigaro.fr/lefigaro.fr/articles/2026-02-14.xml", True),
    ("https://www.lemonde.fr/sitemap/articles/1953-05-18.xml", False),
])
def test_sitemap_decisions(loc, expected):
    assert sitemap_decision(loc, START, END)[0] == expected


def test_paging_parameter_is_not_a_year():
    assert year_from_text("https://www.liberation.fr/arc/outboundfeeds/sitemap/?outputType=xml&from=2000") is None
    assert year_from_text("https://x.fr/sitemap_articles_2025.xml") == 2025


class FakeResp:
    def __init__(self, text, status=200, headers=None):
        self.text, self.status_code = text, status
        self.content = text.encode("utf-8")
        self.headers = headers or {"content-type": "text/html"}


def test_bot_challenge_detected():
    from fetch import is_bot_challenge
    assert is_bot_challenge(FakeResp("<html><head><title>Client Challenge</title></head></html>"))
    assert is_bot_challenge(FakeResp("<p>Please enable JS and disable any ad blocker</p>", 403))
    assert not is_bot_challenge(FakeResp((FIX / "article.html").read_text(encoding="utf-8")))


def test_liberation_paged_sitemaps(settings, tmp_path):
    """Fake Libération section: 30 pages of 100 articles, newest first, 1 article per ~2.5 days
    going back from Nov 2026. Only pages covering Sept 2025 - March 2026 must be registered."""
    newest = dt.date(2026, 11, 15)

    def page_xml(offset):
        urls = []
        for k in range(offset, offset + 100):
            d = newest - dt.timedelta(hours=k * 6)   # 4 articles per day
            urls.append(f"<url><loc>https://www.liberation.fr/politique/titre-{k}-{d:%Y%m%d}_ABCDEFGHIJKLMNOPQRSTUV/</loc></url>")
        return '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + "".join(urls) + "</urlset>"

    class FakeClient:
        calls = 0
        def get(self, url):
            FakeClient.calls += 1
            offset = int(url.split("from=")[1])
            return FakeResp(page_xml(offset)) if offset <= 9900 else FakeResp("", 500)

    conn = db.connect(tmp_path / "libe.db")
    reg = Registrar(conn, settings)
    libe = [o for o in settings.outlets if o["name"] == "Libération"][0]
    libe = dict(libe, paged_sitemaps=dict(libe["paged_sitemaps"], sections=["politique"]))
    n = paged_sitemaps(conn, settings, FakeClient(), reg, None, libe)
    dates = [r["date_hint"] for r in conn.execute("SELECT date_hint FROM urls")]
    assert n > 0 and min(dates) >= "2025-08-30" and max(dates) <= "2026-04-02"
    # ~7 months x 4/day = ~850 articles in range
    assert 800 < n < 900
    assert FakeClient.calls < 30        # binary search: no need to read every recent page


def test_slug_filter_ignores_j_ai(settings):
    sf = SlugFilter(settings.matching)
    assert not sf.passes("https://france3-regions.franceinfo.fr/occitanie/j-ai-decouvert-le-filage-par-hasard-1234.html")
    assert sf.passes("https://www.lefigaro.fr/musique/la-musique-generee-par-ia-devient-indetectable-20251115")


def test_duplicate_setting_is_refused(tmp_path):
    bad = (ROOT / "config.yaml").read_text(encoding="utf-8").replace("  sitemaps: true", "  sitemaps: true\n  sitemaps: false", 1)
    p = tmp_path / "bad.yaml"
    p.write_text(bad, encoding="utf-8")
    with pytest.raises(ValueError, match="appears twice"):
        Settings(p)


def test_politico_monthly_archive_and_prefilter(settings):
    from discover import PrefilterBank
    from discover.archives import archive_periods
    pol = [o for o in settings.outlets if o["name"] == "Politico Europe"][0]
    a = pol["archive"]
    months = list(archive_periods(a["url_template"], START, END))
    assert len(months) == 7 and months[0] == dt.date(2025, 9, 1)
    assert archive_url(a["url_template"], months[0], 1, a["first_page_template"]) == "https://www.politico.eu/2025/09/"
    assert archive_url(a["url_template"], months[0], 3, a["first_page_template"]) == "https://www.politico.eu/2025/09/page/3/"
    bank = PrefilterBank(settings)
    assert bank.passes(pol, "https://www.politico.eu/article/brussels-eu-ban-deepfakes-ai-generation-official-messages/")
    assert not bank.passes(pol, "https://www.politico.eu/article/eurovision-to-host-asian-version-of-song-contest-in-bangkok/")


def test_blocked_urls_are_retried(settings, tmp_path, monkeypatch):
    """A URL blocked by bot protection in one run must be tried again in the next run."""
    import fetch
    settings.database = tmp_path / "retry.db"
    settings.html_dir = tmp_path / "html"
    conn = db.connect(settings.database)
    src = db.sync_sources(conn, settings)["Le Figaro"]
    qid = db.get_or_create_query(conn, "sitemap", "x")
    url = "https://www.lefigaro.fr/politique/municipales-2026-l-ia-dans-la-campagne-20260214"
    db.add_url(conn, url, src, qid, date_hint="2026-02-14")
    conn.execute("UPDATE urls SET status='blocked_bot_protection'")
    conn.commit()
    article = (FIX / "article.html").read_text(encoding="utf-8")

    class OkClient:
        def __init__(self, *_): pass
        def get(self, u):
            r = FakeResp(article); r.url = u; return r
        def close(self): pass
    monkeypatch.setattr(fetch, "PoliteClient", OkClient)
    fetch.run_fetch(conn, settings)
    assert conn.execute("SELECT status FROM urls").fetchone()[0] == "fetched"


def test_title_html_codes_are_decoded():
    page = (FIX / "article.html").read_text(encoding="utf-8").replace(
        '"headline":"Municipales 2026 : l’IA s’invite dans la campagne"', '"headline":"Bulgaria&#8217;s slide"')
    assert extract(page, "https://x")["title"] == "Bulgaria’s slide"


# ------------------------------------------------------------ precision rules (after the first full run)
def test_passing_mention_far_from_election_is_dropped(terms, excl):
    body = ("Le candidat a présenté son programme pour les municipales à Lyon.\n"
            "Plus loin, sans rapport : un livre sur l'intelligence artificielle sort en librairie.")
    assert not match_article("Municipales à Lyon", "", body, terms, excl)["kept"]
    assert match_article("Municipales à Lyon", "", body, terms, excl, require_proximity=False)["kept"]


def test_same_paragraph_counts_and_tiers(terms, excl):
    one = "À Grenoble, un candidat aux municipales utilise un chatbot pour répondre aux électeurs."
    r = match_article("Campagne à Grenoble", "", one, terms, excl)
    assert r["kept"] and r["tier"] == "mention"
    r = match_article("Municipales : l'IA dans la campagne", "", one, terms, excl)
    assert r["kept"] and r["tier"] == "central"


def test_repeated_ticker_paragraph_is_ignored(terms, excl):
    from match import paragraph_key
    ticker = "Gabriel Attal juge sidérant le peu de place de l'intelligence artificielle dans la présidentielle des municipales"
    body = "Le maire sortant de Roubaix est candidat aux municipales.\n" + ticker
    assert match_article("Roubaix", "", body, terms, excl)["kept"]
    assert not match_article("Roubaix", "", body, terms, excl, boilerplate={paragraph_key(ticker)})["kept"]


def test_live_blog_flag():
    from match import is_live_blog
    assert is_live_blog("EN DIRECT - Présidentielle 2027 : ...", "https://www.lefigaro.fr/politique/x")
    assert not is_live_blog("Municipales : une première campagne dopée à l'IA", "https://www.lefigaro.fr/x", "Texte.", 800)
    assert is_live_blog("Municipales 2026 : Perpignan", "https://x", "… Ce direct est terminé, merci de l’avoir suivi.", 3500)
    assert is_live_blog("Résultats municipales 2026", "https://x", "...", 29000)


# ------------------------------------------------------------ rules added after the full run
def test_first_names_do_not_count_as_ai(settings, terms, excl):
    w = settings.matching["min_weak_distinct"]
    body = "Le procureur Jean-Claude Belot a requis une amende après le conseil municipal ; le mistral soufflait. Mistral est son nom."
    assert not match_article("Violences au conseil municipal", "", body, terms, excl, w)["ai_ok"]


def test_maire_and_mairie_alone_are_not_an_election(settings, terms, excl):
    w = settings.matching["min_weak_distinct"]
    body = "Le maire a présenté à la mairie une appli qui trouve une place de parking grâce à l'IA."
    assert not match_article("Stationnement : une appli grâce à l'IA", "", body, terms, excl, w)["kept"]


def test_ai_title_with_stray_election_word_is_dropped(settings, terms, excl):
    w = settings.matching["min_weak_distinct"]
    body = ("Une option intelligence artificielle ouvre au lycée.\n"
            "Les élèves apprennent les bases de l'IA.\n"
            "Par ailleurs, la ville prépare les municipales.")
    r = match_article("Une option IA au lycée", "", body, terms, excl, w)
    assert r["ai_ok"] and r["election_ok"] and not r["kept"]
    r = match_article("Municipales : l'IA au cœur de la campagne", "", body, terms, excl, w)
    assert r["kept"] and r["tier"] == "central"


def test_slug_filter_handles_glued_apostrophes(settings):
    sf = SlugFilter(settings.matching)
    # Politico / Libération write "l'IA" as "lia", "l'intelligence" as "lintelligence"
    assert sf.passes("https://www.politico.eu/article/comment-lia-generative-fait-irruption/")
    assert sf.passes("https://www.politico.eu/article/lintelligence-artificielle-nouveau-chapitre/")
    assert sf.passes("https://www.liberation.fr/politique/les-finalistes-de-lelection-municipale-a-paris-20260310_ABC/")
    # words that merely start with l/d + vowel must still work normally
    assert sf.passes("https://www.lefigaro.fr/x/un-deepfake-du-maire-20260101")
    assert sf.passes("https://www.politico.eu/article/russia-disinformation-campaign/")   # "d-isinformation" split must not hide it
    # and an address with no term still fails
    assert not sf.passes("https://www.politico.eu/article/eurovision-to-host-asian-version-of-song-contest/")


# ------------------------------------------------------------ Internet Archive fallback
def test_fetch_via_archive(settings, tmp_path):
    import json as _json
    from fetch_archive import run_fetch_via_archive
    settings.database = tmp_path / "wb.db"
    settings.html_dir = tmp_path / "html"
    conn = db.connect(settings.database)
    src = db.sync_sources(conn, settings)["Le Monde"]
    qid = db.get_or_create_query(conn, "sitemap", "x")
    base = "https://www.lemonde.fr/politique/article/2026/03/2{}/municipales-ia-{}_1_2.html"
    has_copy, no_copy, bad_copy = base.format(8, "ok"), base.format(7, "none"), base.format(6, "challenge")
    for u in (has_copy, no_copy, bad_copy):
        db.add_url(conn, u, src, qid, date_hint="2026-03-2" + u.split("/2026/03/2")[1][0])
    conn.execute("UPDATE urls SET status='blocked_bot_protection'")
    conn.commit()
    article = (FIX / "article.html").read_text(encoding="utf-8")

    class FakeArchive:
        def get(self, url):
            if url.startswith("https://archive.org/wayback/available"):
                if "none" in url:
                    return JsonResp({"archived_snapshots": {}})
                return JsonResp({"archived_snapshots": {"closest": {"available": True, "status": "200", "timestamp": "20260514121829"}}})
            assert "id_/" in url                      # the ORIGINAL page, without the archive toolbar
            if "challenge" in url:
                return FakeResp("<html><head><title>Client Challenge</title></head></html>")
            return FakeResp(article)

    class JsonResp(FakeResp):
        def __init__(self, data):
            super().__init__(_json.dumps(data)); self._d = data
        def json(self):
            return self._d

    counts = run_fetch_via_archive(conn, settings, client=FakeArchive())
    assert counts == {"fetched": 1, "no_archive_copy": 1, "archive_failed": 1}
    st = {r["url"]: r for r in conn.execute("SELECT * FROM urls")}
    assert st[has_copy]["status"] == "fetched" and st[has_copy]["fetched_via"] == "wayback"
    assert st[has_copy]["archive_url"] == "https://web.archive.org/web/20260514121829/" + has_copy
    assert st[no_copy]["status"] == "no_archive_copy"
    assert st[bad_copy]["status"] == "archive_failed"
    a = conn.execute("SELECT url, title FROM articles").fetchone()
    assert a["url"] == has_copy and a["title"].startswith("Municipales 2026")
    row = conn.execute("SELECT downloaded_via, archive_copy FROM article_summary").fetchone()
    assert row["downloaded_via"] == "wayback" and "web.archive.org" in row["archive_copy"]


def test_franceinfo_video_sitemaps_are_read(settings):
    fi = [o for o in settings.outlets if o["name"] == "franceinfo"][0]
    assert sitemap_decision("https://www.franceinfo.fr/sitemap/video/2026-01.xml", START, END, fi)[0]
    assert sitemap_decision("https://www.franceinfo.fr/sitemap_video_index.xml", START, END, fi)[0]
    assert not sitemap_decision("https://www.franceinfo.fr/sitemap/video/2025-06.xml", START, END, fi)[0]
    # other outlets still skip video sitemaps
    assert not sitemap_decision("https://www.lemonde.fr/sitemap/video/2026-01.xml", START, END, settings.outlets[0])[0]
    # the replay address is no longer excluded for franceinfo
    assert not settings.url_is_excluded(fi, "https://www.franceinfo.fr/replay-jt/france-2/13-heures/municipales-2026-ces-candidats-qui-se-servent-de-l-intelligence-artificielle-pour-faire-campagne_7736668.html")


# ------------------------------------------------------------ Europresse importer
def _line(text, size, bold=False, page=0, top=0.0, x1=500.0):
    return {"text": text, "size": size, "bold": bold, "page": page, "top": top, "x1": x1}


def _libe_web_lines():
    L, t = [], 60.0
    def add(text, size, bold=False, gap=13.5, x1=500.0):
        nonlocal t
        L.append(_line(text, size, bold, 0, t, x1)); t += gap
    add("Libération (site web)", 7.5); add("samedi 7 mars 2026 - 10:00:00 120 mots", 8.2)
    add("Municipales : l’IA dans la campagne à Grenoble", 10.5, True, gap=20)
    add("Jeanne Martin", 8.2, gap=17)
    add("Un candidat utilise un chatbot pour répondre aux électeurs.", 8.2, True, gap=34)
    add("A Grenoble, le candidat aux municipales a installé un agent conversationnel", 9.0)
    add("sur son site, une première dans la campagne.", 9.0, x1=300, gap=22.5)
    add("Ses adversaires dénoncent une manipulation de l'information.", 9.0, x1=320, gap=22.5)
    add("Cet article est paru dans Libération (site web)", 9.0, gap=20)
    add("Illustration(s) :", 8.2, True); add("Légende de la photo.", 8.2); add("© 2026 Libération. Tous droits réservés.", 6.7)
    return L


def test_europresse_parse_ris():
    from import_europresse import parse_ris
    ris = ("TY  - EJOUR\nTI  - Municipales : l’IA dans la campagne\nAU  - Jeanne Martin\nJF  - Libération (site web)\n"
           "DA  - 07/03/2026\nUR  - https://nouveau.europresse.com/Link/UNIV/news%c2%b720260307%c2%b7LIF%c2%b70abcdefghijklmnopqrstuvwxy\nER  - \n")
    recs = parse_ris(ris)
    rec = recs["news·20260307·LIF·0abcdefghijklmnopqrstuvwxy"]
    assert rec["title"].startswith("Municipales") and rec["author"] == "Jeanne Martin" and rec["date"] == dt.date(2026, 3, 7)


def test_europresse_build_article_web_layout():
    from import_europresse import build_article
    a = build_article("news·20260307·LIF·0abcdefghijklmnopqrstuvwxy", _libe_web_lines(), {"author": "Jeanne Martin"})
    assert a["title"].startswith("Municipales : l’IA") and a["author"] == "Jeanne Martin"
    assert a["lead"].startswith("Un candidat utilise un chatbot")
    paras = a["body"].split("\n")
    assert len(paras) == 2 and paras[0].endswith("une première dans la campagne.")     # 2 lines joined
    assert "Légende" not in a["body"] and "Cet article est paru" not in a["body"]
    assert a["edition"] == "web" and a["words_declared"] == 120 and a["date"] == dt.date(2026, 3, 7)


def test_europresse_print_layout_and_also_in():
    from import_europresse import build_article
    L = [_line("Le Monde", 7.5, top=60), _line("France, samedi 21 février 2026 900 mots, p. 9", 8.2, top=68),
         _line("Aussi paru dans 20 février 2026 - Le Monde (site web)", 7.5, top=76),
         _line("Entretien", 8.2, top=84), _line("La campagne des municipales dopée à l’IA", 10.5, True, top=96),
         _line("Affiches, chatbots, vidéos : les candidats se convertissent à l'intelligence artificielle.", 8.2, top=116),
         _line("Paul Durand", 8.2, top=126),
         _line("Les candidats aux municipales utilisent l'IA générative pour leurs affiches.", 9.0, top=150)]
    a = build_article("news·20260221·LM·202602213×20×2111×215", L, {"author": "Paul Durand", "source": "Le Monde"})
    assert a["edition"] == "print" and a["section"] == "France" and a["pages"] == "9"
    assert a["also_in"].startswith("Aussi paru dans 20 février 2026")
    assert a["lead"].startswith("Affiches, chatbots") and "Paul Durand" not in a["lead"]


def test_europresse_exact_keys_and_text_overlap():
    from import_europresse import text_overlap, web_key_from_doc, web_key_from_url
    assert web_key_from_doc("news·20250919·LMF·edd×cmofr×c20250919×c6641861823448") == ("Le Monde", "6641861823448")
    assert web_key_from_url("https://www.lemonde.fr/pixels/article/2025/09/19/x-y_6641861_823448.html") == ("Le Monde", "6641861823448")
    assert web_key_from_doc("news·20260316·LIF·0ubwigpxvrre2lab6gnssdvywai") == ("Libération", "UBWIGPXVRRE2LAB6GNSSDVYWAI")
    assert web_key_from_url("https://www.liberation.fr/politique/x-20260315_UBWIGPXVRRE2LAB6GNSSDVYWAI/") == ("Libération", "UBWIGPXVRRE2LAB6GNSSDVYWAI")
    speech = "il faut que nous restions unis face aux défis de demain pour la France et pour l'Europe tout entière "
    same = ("Dans ses vœux le président a parlé longuement de la situation politique. " * 5) + speech * 2
    other = "Le chef de l'Etat a prononcé un discours très court. " + speech + ("Les commentateurs ont jugé le ton morne. " * 6)
    assert text_overlap(same, same) > 0.95
    assert text_overlap(other, same) < 0.5          # shares a quote, but is a different article


def test_europresse_import_matching_and_rerun(settings, tmp_path):
    from import_europresse import run_import_europresse
    settings.database = tmp_path / "ep.db"
    conn = db.connect(settings.database)
    src = db.sync_sources(conn, settings)
    qid = db.get_or_create_query(conn, "sitemap", "x")
    web_url = "https://www.liberation.fr/politique/municipales-lia-dans-la-campagne-a-grenoble-20260307_ABCDEFGHIJKLMNOPQRSTUVWXYZ/"
    other_url = "https://www.liberation.fr/politique/autre-chose-20260307_ZZZZZZZZZZZZZZZZZZZZZZZZZZ/"
    for u in (web_url, other_url):
        db.add_url(conn, u, src["Libération"], qid, date_hint="2026-03-07")
    conn.commit()
    body = "A Grenoble, le candidat aux municipales a installé un agent conversationnel sur son site.\nSes adversaires dénoncent."
    def doc(i, code, title, edition, src_name="Libération (site web)"):
        return {"doc_id": f"news·20260307·{code}·{i}", "source": src_name, "edition": edition, "date": dt.date(2026, 3, 7),
                "also_in": None, "title": title, "author": "J. M.", "lead": "", "body": body if edition == "web" else "Texte d'un article imprimé seulement, sans version web.",
                "section": None, "pages": None, "words_declared": 20, "words_found": 20, "published_at": "2026-03-07"}
    docs = [doc("0abcdefghijklmnopqrstuvwxyz", "LIF", "Municipales : l’IA dans la campagne à Grenoble", "web"),
            doc("2026030799", "LI", "Un tout autre sujet imprimé", "print", "Libération")]
    rep = run_import_europresse(conn, settings, "test", docs=[dict(d) for d in docs])
    assert rep["matched_by_exact_id"] == 1 and rep["not_in_web_list_added"] == 1
    st = {r["url"]: r for r in conn.execute("SELECT * FROM urls")}
    assert st[web_url]["fetched_via"] == "europresse" and st[web_url]["europresse_id"].endswith("0abcdefghijklmnopqrstuvwxyz")
    assert st[other_url]["status"] == "pending"
    assert any(u.startswith("europresse:") for u in st)
    # running it again changes nothing
    rep2 = run_import_europresse(conn, settings, "test", docs=[dict(d) for d in docs])
    assert rep2["matched_by_earlier_import"] == 1 and conn.execute("SELECT COUNT(*) FROM urls").fetchone()[0] == 3


# ------------------------------------------------------------ outlets added for the final run
def test_new_outlets(settings):
    from discover import month_from_text
    from import_europresse import outlet_for_source
    assert month_from_text("https://www.rfi.fr/sitemaps/fr/2026/contents_202603.xml") == (2026, 3)
    rfi = [o for o in settings.outlets if o["name"] == "RFI"][0]
    assert sitemap_decision("https://www.rfi.fr/sitemaps/fr/2026/contents_202603.xml", START, END, rfi)[0]
    assert not sitemap_decision("https://www.rfi.fr/sitemaps/fr/2026/contents_202605.xml", START, END, rfi)[0]
    assert settings.outlet_for_url("https://www.rfi.fr/fr/france/20260310-municipales-x")["name"] == "RFI"
    assert settings.outlet_for_url("https://www.rfi.fr/en/france/20260310-municipal-x") is None     # English edition
    sud = [o for o in settings.outlets if o["name"] == "Sud Radio"][0]
    assert not sitemap_decision("https://www.sudradio.fr/emission-sitemap12.xml", START, END, sud)[0]
    assert sitemap_decision("https://www.sudradio.fr/post-sitemap30.xml", START, END, sud)[0]
    assert date_from_text("https://www.lunion.fr/id794787/article/2026-03-19/les-carolos") == dt.date(2026, 3, 19)
    assert outlet_for_source(settings, "AFP Infos Françaises")["name"] == "AFP"
    assert outlet_for_source(settings, "Agence France-Presse")["name"] == "AFP"
    assert outlet_for_source(settings, "Le Monde (site web)")["name"] == "Le Monde"


def test_saved_documents_format_helpers():
    from import_europresse import _join_lines, _line_text
    # justified text without space characters: a gap > 1.2 pt between letters is a space
    def ch(t, x0):
        return {"text": t, "x0": x0, "x1": x0 + 5}
    letters = [ch("d", 0), ch("e", 5), ch("l", 13), ch("a", 18)]          # gap 3 pt between "de" and "la"
    assert _line_text(letters) == "de la"
    # hyphenated line ends are repaired; real compounds keep their hyphen
    assert _join_lines(["même tru-", "quer une vidéo"]) == "même truquer une vidéo"
    assert _join_lines(["à Saint-", "Etienne, le maire"]) == "à Saint-Etienne, le maire"
    assert _join_lines(["l'intelligence artifi-", "cielle (IA)"]) == "l'intelligence artificielle (IA)"


# ------------------------------------------------------------ fixes after adding the new outlets
def test_ai_basis_labels_influence_only_articles(terms, excl, settings):
    mw = settings.matching["min_weak_distinct"]
    # kept only thanks to influence-operation vocabulary (ingérence + Viginum)
    res = match_article("Municipales : Viginum détecte une ingérence étrangère", "",
                        "Le candidat aux municipales est visé par une ingérence, selon Viginum.",
                        terms, excl, mw)
    assert res["kept"] and res["ai_basis"] == "influence-operation terms only"
    # a real AI term in the same paragraph -> "AI terms", even with influence words around
    res = match_article("Municipales : une vidéo générée par IA vise le candidat", "",
                        "Le candidat aux municipales dénonce une ingérence et un deepfake.",
                        terms, excl, mw)
    assert res["kept"] and res["ai_basis"] == "AI terms"
    # not kept -> no label
    res = match_article("Le marché de Noël", "", "Rien à voir.", terms, excl, mw)
    assert not res["kept"] and res["ai_basis"] is None


def test_lunion_ai_summary_label_is_excluded(terms, excl, settings):
    """L'Union prints 'Résumé par IA, vérifié par la rédaction' above summaries of ordinary
    articles; that label alone must not make a local-election article match."""
    body = ("Résumé par IA, vérifié par la rédaction. Cet outil est en phase de test."
            "1. Gaëlle Lefèvre se présente aux municipales pour devenir maire.")
    res = match_article("Municipales 2026 : Gaëlle Lefèvre présente un programme", "", body,
                        terms, excl, settings.matching["min_weak_distinct"])
    assert "IA" not in found_terms(res)
    assert not res["kept"]


def test_remove_from_page_drops_teaser_boxes(settings):
    """ici: the 'Continuez votre lecture' box teases OTHER articles; it must not end up in the body."""
    from extract import remove_parts
    html = ("<html><body><main><article><h1>Couvre-feu pour les mineurs</h1>"
            "<p>" + "Le maire de Montignac a pris un arrêté pour les mineurs cet été. " * 8 + "</p>"
            "</article><section id='recommendedSection'><ul><li class='IciCard'>"
            "Ce maire crée une affiche avec l'IA pour trouver un médecin</li></ul></section>"
            "</main></body></html>")
    ici = next(o for o in settings.outlets if o["name"].startswith("ici"))
    cleaned = remove_parts(html, ici["remove_from_page"])
    assert "affiche avec l'IA" not in cleaned and "arrêté pour les mineurs" in cleaned
    assert remove_parts(html, None) == html          # outlets without the setting: unchanged
    f = extract(html, "https://www.ici.fr/x", "precision", ici["remove_from_page"])
    assert "IA" not in (f["body_text"] or "")


def test_same_text_as_links_reprints(tmp_path):
    """The same AFP dispatch kept in two outlets is linked, not removed."""
    from match import mark_same_text
    conn = db.connect(tmp_path / "t.db")
    conn.execute("INSERT INTO sources(name, main_domain, domains) VALUES ('AFP','afp',''), ('L''Union','lu','')")
    dispatch = " ".join(f"mot{i}" for i in range(80))
    for sid, body in ((1, dispatch), (2, "Reims (AFP) " + dispatch), (2, "un tout autre texte " * 10)):
        conn.execute("INSERT INTO urls(url, source_id, status) VALUES (?, ?, 'fetched')", (f"u{body[:15]}{sid}", sid))
        uid = conn.execute("SELECT max(id) FROM urls").fetchone()[0]
        conn.execute("INSERT INTO articles(url_id, source_id, url, body_text, kept) VALUES (?,?,?,?,1)",
                     (uid, sid, f"a{uid}", body))
    assert mark_same_text(conn) == 2
    got = dict(conn.execute("SELECT id, same_text_as FROM articles").fetchall())
    assert got[1] == "L'Union #2" and got[2] == "AFP #1" and got[3] is None
