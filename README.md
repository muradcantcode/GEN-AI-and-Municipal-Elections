# GEN-AI-and-Municipal-Elections
This is a github repo for the code and data* for Marie &amp; Mastrouk's forthcoming paper "Gen-AI in the 2026 French Municipal Elections: A nuanced perspective on communicative innovations" 

*data is tentative to confirming institutional licensing of europresse and outlet rules. 

Standard spiel:
Data availability. Code, search terms and aggregate results are in this repository. Full article texts are protected by copyright and cannot be redistributed. A list of the articles (title, outlet, date, URL or Europresse identifier) is available on request; access to texts for verification purposes depends on Paris Cité institutions licensing terms. Contact: mastroukmurad [at] gmail [dot] com, subject "Data Request Elections 2026".


---

# AI in the 2026 French municipal elections: press corpus builder

This program collects French press articles published between **1 Sept 2025 and 31 March 2026** that talk about **artificial intelligence** and the **municipal elections**. It stores them in a database and exports them to Excel. It covers eleven outlets: Le Monde, Libération, Le Figaro, franceinfo, France 3 régions, ici (formerly France Bleu), Politico Europe, RFI, Sud Radio, L'Union and AFP. The AFP comes only through Europresse, because it has no public website of dispatches.

The method is **rule-based and reproducible**, and no AI model is involved in the language processing. An article is in the corpus when:
- it contains at least one **AI** term **AND** at least one **election** term (from `config.yaml`),
- **AND** its publication date is inside the date range.

---

## 1. Installation (once)

**You need Python 3.10 or newer.** Download it from https://www.python.org/downloads/. On Windows, tick **"Add Python to PATH"** in the installer.

Open a terminal (Mac: *Terminal*; Windows: *PowerShell*) in this folder. Then:

**Mac / Linux**
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

**Windows**
```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

A *virtual environment* (`.venv`) is a private copy of Python for this project, so its libraries don't interfere with anything else. Each time you open a new terminal, re-run the `activate` line.

Check everything works (no internet needed):
```bash
python -m pytest -q
```

## 2. Before your first real run

**Updating from an earlier version of this program?** Delete (or rename) the file `data/corpus.db` first. The old version saved about 100,000 wrong candidate URLs (election-results pages, old sitemaps). Nothing had been downloaded yet, so nothing is lost; `discover` rebuilds the list correctly.


1. Open `config.yaml` and put your real contact (e.g. your institutional email) in `http.user_agent`, instead of `CHANGE-ME@example.org`.
2. Do a small test (a few minutes):
```bash
python run.py discover --method sitemaps
```
```bash
python run.py fetch --limit 30 --outlet "Le Figaro"
```
```bash
python run.py match
```
```bash
python run.py export
```
Then open `data/corpus.xlsx` and check what you got. Section 8 says what to expect for each outlet.

## 3. The steps

| Command | What it does | Internet? |
|---|---|---|
| `python run.py discover` | Finds **candidate URLs**: sitemaps, archive pages, Media Cloud (add `--outlet "Le Figaro"` for one outlet) | yes |
| `python run.py fetch` | Downloads candidates politely, saves raw pages and extracts title, date, author, text, etc. | yes |
| `python run.py fetch --via-archive --outlet "Le Monde"` | For sites that block downloads: gets the Internet Archive copy instead, recorded as `downloaded_via = wayback` (see `fetch_archive.py`) | yes |
| `python run.py import-europresse --folder europresse` | Reads Europresse exports (RIS + PDF) for Le Monde, Libération, AFP (and L'Union if you export it), merges print/web duplicates, links them to the web addresses (see §9) | no |
| `python run.py match` | Applies the AI AND election filter | no |
| `python run.py export` | Writes `data/corpus.xlsx` and `data/csv/*.csv` | no |
| `python run.py import-coding` | Reads your manual coding back from the Excel "Coding" tab | no |
| `python run.py reextract` | Re-parses saved pages, e.g. after editing `extract.py` or `remove_from_page` (add `--outlet "ici (ex-France Bleu)"` for one outlet). Articles whose text came from Europresse are left alone. Then run `match` and `export`. | no |
| `python run.py status` | Shows counts | no |
| `python run.py all` | Runs discover + fetch + match + export | yes |

- **Everything is resumable.** Press Ctrl+C at any time, then run the same command again.
- **After you change the term lists,** only `match` and `export` need to be re-run. Nothing is downloaded again. Also change `project.term_list_version` so the log records which version produced which data.

**How long will it take?** These are real numbers from a test run in November 2026, for Sept 2025 – March 2026:
- **discover:** about 45–60 minutes. It finds about 310,000 candidate articles across the 10 web outlets.
- **fetch:** about 19,600 of them pass the address pre-filter and get downloaded, which takes about 5–6 hours with the polite 2-second pause. L'Union alone is about 2,800 pages, roughly 1.5 hours.
- **import-europresse, match, export:** a few minutes in total.
- With `prefilter: "none"`, all 235,000 are downloaded, which can take several days but gives the best completeness.

You can leave it running overnight; Ctrl+C and rerunning the same command resumes.

## 4. Files

```
config.yaml            ← YOU EDIT THIS: dates, outlets, terms, politeness settings
run.py                 ← the commands above
settings.py            reads config.yaml
db.py                  database tables (SQLite) – read the top comment for the diagram
discover/              finding candidate URLs
   sitemaps.py           XML sitemaps (main method)
   archives.py           daily archive pages
   google_news.py        Google News, week by week (complement)
   mediacloud_src.py     Media Cloud (optional, free API key)
http_client.py         polite downloading (delay, robots.txt, retries)
fetch.py               download + save + extract
fetch_archive.py       Internet Archive copies, for sites that block downloads
import_europresse.py   reads Europresse exports (RIS + PDF): Le Monde, Libération, AFP…
extract.py             HTML → title, lead, author, dates, section, tags, text, paywall
terms.py               turns your terms into search patterns (regex)
match.py               the AI AND election rule  ← read this to know exactly what "match" means
export.py              Excel / CSV export and coding import
tests/                 automatic checks (python -m pytest -q)
Analysis Scripts/      analysis and plotting scripts (see §10)
data/                  created when you run: corpus.db, corpus.xlsx, csv/, html/  (not published, see §11)
europresse/            your Europresse exports, RIS + PDF  (not published, see §11)
```

## 5. Editing the search terms

Everything is in `config.yaml` → `matching`. A few rules:
- **Accents and case:** accents are ignored, and case too, unless you add `case_sensitive: true`. Use that for `IA`, `AI`, `Claude`… so that "j'ai" or "via" are not counted.
- **Whole words only:** `IA` never matches inside a longer word.
- **Wildcard:** `*` at the end of a word means any ending, so `municipale*` finds municipale and municipales.
- **Weak terms:** terms marked `weak: true` are ambiguous, e.g. maire, candidat, désinformation. On its own, a weak term does **not** satisfy its group. A group is satisfied by **1 strong term**, or by several **different** weak terms: 2 for AI, 3 for the election (`min_weak_distinct`).
- **Record-only terms:** `record_only: true` means the term is listed in the results but never counts for inclusion.
- **Exclusions:** phrases listed under `exclude` are removed before matching, e.g. "Claude Bartolone", or L'Union's label "Résumé par IA, vérifié par la rédaction". That label sits above the AI-written summaries L'Union adds to some articles, and on its own made 7 ordinary local-election articles match.
- **Family:** `family: influence` marks the influence-operation terms (désinformation, ingérence, Viginum…). They still count, but see the `ai_basis` column below.
- **Raw regex:** a term starting with `re:` is used as a regular expression as-is (advanced).

### The exact inclusion rule (`match.py`)

An article is in the corpus when **all** of these hold:
1. **AI group satisfied:** at least 1 strong AI term, or 2 different weak ones.
2. **Election group satisfied:** at least 1 strong election term, or **3** different weak ones. The thresholds are set per group in `min_weak_distinct`. The election threshold is 3 because local news says "maire" and "mairie" all the time.
   - Terms marked `record_only` (Claude, Mistral, Gemini, Le Chat, Sora, Copilot) are listed in the results but never count, because they are also first names or common words ("Jean-Claude", the mistral wind).
3. **Proximity** (`require_proximity: true`): an AI term and an election term are in the **same paragraph**, or **both** are in the title/lead. This removes articles where AI is only mentioned in passing, e.g. a book title, a minister's job title in a results article, or an AI article with one stray "municipales".
4. **Date:** the publication date is inside the period.

Before matching, **page clutter is removed**. A paragraph found word-for-word in 5 or more articles of the same outlet is ignored (`boilerplate_min_articles`). This catches news tickers and "À lire aussi" teasers. In a test, one franceinfo ticker line about AI had made 4 unrelated election articles match.

Some clutter isn't repeated word-for-word, so it's removed from the page **before** the text is read, using `remove_from_page` in the outlet's settings (XPath expressions). This is set for ici, whose "Continuez votre lecture" and "Autour de chez vous" boxes tease other articles. Without it, 8 unrelated articles were kept, e.g. a curfew article whose box teased another article about an AI poster.

Two columns help you read and code the corpus:
- `relevance_tier`:
  - `central`: AI in the title or lead, or in 2+ paragraphs that also talk about the election;
  - `mention`: only 1 such paragraph.
- `ai_basis`:
  - `AI terms`: the article would be kept even without the influence-operation terms;
  - `influence-operation terms only`: kept only thanks to désinformation, ingérence, Viginum… These articles are about foreign interference or disinformation, which may or may not involve AI, e.g. the Piquemal and Bournazel interference stories, but also elections in Moldova or Georgia. In the Nov 2026 test this was 54 of 204 articles. Filter on this column to report both counts, or to drop them.
- `same_text_as`: other kept articles with mostly the same text (at least half of the 6-word passages in common), e.g. `AFP #812; Le Figaro #77`. This is usually the same AFP dispatch published by several outlets. Nothing is removed. Use it if you want to count **stories** rather than articles: 23 of 204 in the test.
- `is_live_blog`: live pages ("EN DIRECT", "ce direct est terminé", or 5,000+ words). They're kept, because some of their items are relevant, but you may want to filter or code them separately.

After editing, run `python -m pytest -q`, then `python run.py match` and `python run.py export`.

## 6. The database

`data/corpus.db` is a SQLite file. To look inside:
- **DB Browser for SQLite** (free app): https://sqlitebrowser.org
- **Datasette**, in your web browser:
```bash
pip install datasette
```
```bash
datasette data/corpus.db
```

Main tables:
- `articles`: one row per downloaded article; `kept = 1` means it is in the corpus
- `article_terms`: every term found in each article (count, title/lead/body, snippet)
- `terms`: the term list used
- `urls`: every candidate URL and its download status
- `queries` and `query_hits`: which discovery method found which URL
- `coding`: your manual annotations
- `runs`: a log of every step (date, settings fingerprint, counts), for your methods section
- `article_summary` (a view): what the Excel "Articles" tab shows
- `articles_fts`: full-text search. Example:
  `SELECT title FROM articles_fts WHERE articles_fts MATCH 'deepfake AND maire';`

## 7. For your methods section

Things to report and check:
- **Search strategy:** the term lists (the Excel "Terms" tab), the AND rule, the weak-term rule, the date range and `term_list_version`.
- **Collection:** outlets, discovery methods and dates of collection (the "Runs" tab), plus failed and blocked URLs (the "Sources" tab).
- **Precision:** mark the "Validation" tab (a random sample of 30 articles with a fixed seed; change the size with `--sample`). Precision = number marked "yes" / sample size.
- **Recall:** compare per-outlet counts with an independent search (Media Cloud, Europresse, or the outlet's own search engine) for the same query and period. The "Discovery" tab shows what each method contributed.
- **Limits:**
  - Paywalled articles (`is_paywalled = 1`) may contain only the lead. Consider getting their full text from Europresse via your library.
  - Google News results aren't fully reproducible.
  - Sitemaps may omit some articles.
- **Legal and ethics:** French law (CPI art. L122-5-3) allows text and data mining for scientific research. Check with your institution, respect robots.txt (on by default), and don't redistribute full texts. Share URLs, metadata and code instead.

## 8. What each outlet looks like (checked Nov 2026)

| Outlet | How articles are found | Notes |
|---|---|---|
| Le Monde | one sitemap per week (+ one per month) | Its pages may answer with a **bot-protection page** ("Client Challenge"). The script detects it, marks the URL `blocked_bot_protection`, and stops that outlet after 10 in a row. Its other URLs stay pending, so you can retry later. |
| Libération | per-section sitemaps, read page by page | The main sitemap only covers the last few months, so the script reads the sections listed in `config.yaml` instead. The article pages are behind bot protection (DataDome) from some networks. |
| Le Figaro | one sitemap per day | The election-results sitemap (35,000 commune pages per election) is skipped. |
| franceinfo | one sitemap per month for articles + one per month for **videos** (TV reports, e.g. JT France 2) | francetvinfo.fr now redirects to franceinfo.fr. Video pages have a title, lead and written summary, so they're filtered like articles; the `media_type` column says text or video. Audio and live-TV sitemaps are skipped. |
| France 3 régions | one sitemap per region per **year** | Only the 2025 and 2026 files are read. The program can't tell an article's month before downloading it, so the date is checked after download. |
| ici (ex-France Bleu) | one sitemap per month | francebleu.fr now redirects to ici.fr. Sitemaps for communes, candidate lists, events, etc. are skipped. Its boxes of links to other articles are removed before reading (`remove_from_page`). |
| Politico Europe | monthly archive pages (politico.eu/2026/03/page/2/…) | Politico has no archive sitemap. Its addresses are in English, so its pre-filter also uses "ai", "municipal", "mayor"… (`prefilter_extra_terms`). It rate-limits fast visitors, so it gets a slower pace (`http.slower_sites`). It uses `extraction: "normal"`, because the strict text extraction keeps only its first 3 paragraphs. |
| RFI | one sitemap per month (`contents_202603.xml`), French edition only | Only the French sitemap index in `config.yaml` is read (`robots_sitemaps: false`), because robots.txt also lists the English, Spanish, etc. editions. Podcast pages (e.g. *Les dessous de l'infox*) have a written summary, so they're kept, with `media_type = audio`. Test: 21,700 found, 552 downloaded. |
| Sud Radio | sitemaps without dates (`read_undated_sitemaps: true`) | Programme, schedule, presenter and podcast sitemaps are skipped. The undated sitemaps also list older articles, which are dropped after download because of their date: 175 of 293 in the test. |
| L'Union | archive sitemaps without dates; the date is in each article's address | **About half of its articles are for subscribers only** (51% in the test, average 224 words), so only the first lines are read and AI mentioned further down is missed. Export L'Union from Europresse as well to get the full texts (§9); the importer recognises it. Test: 34,000 found, 2,800 downloaded. |
| AFP | **Europresse only** (`europresse_only: true`) | There's no public website of AFP dispatches, so discover and fetch skip it. Export it from Europresse (§9); `europresse_names` lists the names Europresse uses for its AFP sources. AFP dispatches are often republished by Le Figaro, L'Union or Libération: see `same_text_as`. |

**Which sitemaps are read?** (`discover/sitemaps.py`)
- Sitemaps whose address contains a skip word are never read: election results, communes, videos, promo codes, tags…
- Sitemaps with a date in their address (day, month or year) are read only if that date is inside your period.
- Sitemaps with no date are skipped, unless the outlet has `read_undated_sitemaps: true`.

**If a site blocks you** (the `blocked_bot_protection` status, and the "Not_downloaded" tab in Excel):
- Le Monde and Libération block automated downloads even from a home connection (tested Nov 2026). Run `python run.py fetch --via-archive --outlet "Le Monde"`, and the same for `"Libération"`. This downloads the **Internet Archive** copy closest to each publication date.
  - Each article records `downloaded_via = wayback` and the copy's address (`archive_copy` column), which you can report in your methods.
  - Articles without a copy get the status `no_archive_copy`; running the command again later retries them.
  - Copies of subscriber-only articles usually stop at the paywall (`is_paywalled = 1`).
  - Then run `match` and `export`.
- Don't try to get around it. Wait and retry later, or from your university network.
- For those articles, get the full text from **Europresse** through your library. The "Not_downloaded" tab lists exactly which articles you need.

**Google News is switched off.** Google's robots.txt forbids automated Google News searches, and this program obeys robots.txt. The allowed alternative is **Media Cloud** (free research account, see `discover/mediacloud_src.py`). It searches by keyword across outlets and is a good independent check of how complete your corpus is (recall).

## 9. Le Monde, Libération, AFP (and L'Union): Europresse + Internet Archive

**AFP** is only available through Europresse. **L'Union** can be downloaded, but half of its articles are paywalled, so its Europresse export fills in the full texts. The importer works the same way for all of them: put every export (RIS + PDF) in the same `europresse/` folder and run `import-europresse` once.

Le Monde and Libération block automated downloads, so their articles come from two complementary sources:
- **Europresse** gives the full text, including paywalled articles, but misses some web-only pieces (e.g. some "Le Monde avec AFP" dispatches).
- **Internet Archive copies** of the web pages cover those web-only pieces, but subscriber articles stop at the paywall.

**Recommended order:**
1. Get the Internet Archive copies (about 4 hours, run from your own computer):
```bash
python run.py fetch --via-archive --outlet "Le Monde"
```
```bash
python run.py fetch --via-archive --outlet "Libération"
```
2. In Europresse (through your library), run the query below. Sources: *Le Monde, lemonde.fr, Libération, liberation.fr*; dates: 01/09/2025 – 31/03/2026. Export:
   - the **RIS** file (citation export) → metadata;
   - the **PDF** of the full texts → text.

   Put both files in a folder called `europresse/` inside this project. Export by hand: Europresse's terms forbid automated downloading. Note the export date for your methods.
3. Import them, then filter and export as usual:
```bash
python run.py import-europresse --folder europresse
```
```bash
python run.py match
```
```bash
python run.py export
```

If you import Europresse **before** the archive step, simply run `import-europresse` again afterwards. Re-running is safe and doesn't create duplicates.

**What the importer does** (`import_europresse.py`):
- **Reads the PDF using its layout**, and recognises both kinds of Europresse PDF automatically:
  - the **printed reading view**: the title is the largest bold text, the body is the largest text below it, and lead and author are smaller. Captions, copyright lines and page headers are left out. In our test, the extracted length was a median 95% of the word count printed by Europresse;
  - the **"Documents sauvegardés" PDF** (cover page, table of contents, text in 3 columns), used for the AFP export. The columns are read in order, words split across lines are rejoined, and the large first letter is put back. In our test: 69 of 69 dispatches, median 99% of the printed word count.
- **Merges print/web duplicates** (e.g. *Le Monde* and *Le Monde (site web)*): same outlet, dates within 3 days, and the same headline or mostly the same text. In our test, 188 documents became 155 articles.
- **Links each article to its web address**, in this order:
  1. **exact ID:** Europresse's web IDs contain the outlet's own article ID;
  2. **same text:** at least half of the web copy's 6-word passages appear in the Europresse text, so a print version with another headline is still recognised, while two different articles quoting the same speech are not merged;
  3. **nearly identical headline.**

  Articles not linked (mostly print-only) get the address `europresse:<document ID>`.
- **Chooses the text:** Europresse's text is used unless a complete web copy already exists. The Excel columns `downloaded_via`, `europresse_id` and `archive_copy` show the source of each article, and the **Coverage** tab summarises it, including kept articles **missing from Europresse**.

**The same inclusion rules as for every other outlet are then applied by `match`.** Only the way articles are collected differs. Note for your methods: Europresse searches the full text, whereas for the other outlets the address pre-filter decides what is downloaded. So Le Monde and Libération may be slightly more complete.

**Europresse query used** (expert mode; `|` = OR, `&` = AND):
```
TEXT= (IA | "intelligence artificielle" | "intelligences artificielles" | LLM | "modèle de langage" | "modèles de langage" | "agent conversationnel" | "agents conversationnels" | chatbot* | "robot conversationnel" | "robots conversationnels" | ChatGPT | OpenAI | Anthropic | "Mistral AI" | Grok | Perplexity | Midjourney | "DALL-E" | deepfake* | "deep fake" | "deep fakes" | hypertrucage* | "vidéo truquée" | "vidéos truquées" | "image truquée" | "images truquées" | "voix clonée" | "voix clonées" | "clonage de voix" | "contenu synthétique" | "contenus synthétiques" | astroturfing | algorithme* | "assistant virtuel" | "assistants virtuels" | désinformation | mésinformation | "manipulation de l'information" | ingérence* | bots | "fermes à trolls" | "faux comptes" | Viginum | "Storm-1516" | Doppelgänger | Doppelganger | Matriochka) & (municipales | "élection municipale" | "élections municipales" | "scrutin municipal" | "entre-deux-tours" | "candidat à la mairie" | "candidate à la mairie" | "candidats à la mairie" | "candidates à la mairie" | "course à la mairie" | "brigue la mairie" | "briguer la mairie" | "conquête de la mairie" | "campagne municipale" | "campagnes municipales")
```
It returned 188 documents on 26/11/2026 for Le Monde and Libération, and 69 for the AFP (sources *AFP*, *Journal Internet AFP*; 30/11/2026). For L'Union, use the same query with the sources *L'Union*.

In the test, the importer turned these 257 documents into 212 articles (print/web and updated-dispatch duplicates merged): 126 were linked to a downloaded web page, and 86 were added as Europresse-only. Of the 57 AFP dispatches, 24 pass the inclusion rule. Most of the others mention AI and the elections in different paragraphs, e.g. a candidate's programme that also mentions AI further down.

**Copyright:** the database then contains Europresse full texts. Keep it for your own research and don't publish it. To share data, use the article list (titles, dates, addresses, Europresse IDs) rather than the texts.

## 10. Analysis and plotting scripts (`Analysis Scripts/`)

These scripts only **read** the corpus, never change it, and run offline. Install their libraries once, inside the activated `.venv`:
```bash
pip install pandas numpy scipy matplotlib networkx openpyxl
```

| Script | Reads | Produces |
|---|---|---|
| `daily_coverage.py` | the database (`articles` table, `kept = 1`), opened read-only | `daily_all_articles.png`, `daily_influence_only.png`, `daily_ai_terms.png`, next to the script: daily counts with a 7-day trailing mean and the 15 and 22 March ballots marked, all on the same scale |
| `cleaned_daily_coverage.py` | the hand-checked Excel export (`Articles` tab, `kept = 1`) | the folder `cleaned_coverage/`: the same three daily charts, one daily chart per outlet (`outlets/`), `outlet_totals.png`, the `outlet_monthly.png` heat map and `outlet_monthly.csv` |
| `analyze_corpus.py` | the database, read-only (optionally the Excel export with `--xlsx`, to cross-check counts) | a folder (default `corpus_analysis/`) with `report.html` (self-contained), `figures/` (PNG + SVG), `tables/` (aggregate CSVs) and `run.json` (filters, seeds, package versions) |

**Where the input files are.** The first two scripts have the input path written at the top. Edit that line if your files are elsewhere:
- `daily_coverage.py`: `database = Path.home() / "Desktop" / "corpus_temp.db"`
- `cleaned_daily_coverage.py`: `workbook = Path.home() / "Desktop/ai_municipales_possible_final/data/corpus.xlsx"`

`analyze_corpus.py` takes the paths as options instead:

```bash
cd "Analysis Scripts"
```
```bash
python daily_coverage.py
```
```bash
python cleaned_daily_coverage.py
```
```bash
python analyze_corpus.py --db ../data/corpus.db --xlsx ../data/corpus.xlsx --out results
```

`python analyze_corpus.py --help` lists the sensitivity filters: `--basis`, `--tier`, `--outlet`, `--media`, `--exclude-live`, `--exclude-paywalled`, `--round1-start`, `--topics` and `--seed`.

`analyze_corpus.py` exports no article text or snippets, only counts, scores and figures. The plotting scripts export only counts.

**Which corpus.** `cleaned_daily_coverage.py` uses the Excel file after the manual relevance check (irrelevant articles deleted by hand). The other two read the database, which still contains every article kept by the automatic rule. Say in your methods which version each figure comes from.

## 11. What this repository contains (and what it doesn't)

The code, documentation and test fixtures are published. The test fixtures are invented articles, not real ones. The **article texts are not published**, because they are protected by copyright: the Europresse texts in particular may be used for text and data mining (CPI art. L122-5-3) but not redistributed. `.gitignore` keeps these out of the repository automatically:

- `data/`: the database, Excel and CSV exports, and the saved web pages;
- `europresse/`, `*.ris`, `*.pdf`: the Europresse exports;
- any `*.db` or `*.xlsx` file elsewhere, e.g. `corpus_temp.db`;
- analysis files that could contain excerpts (names containing `kwic`, `annotate` or `INTERNAL`, and `cache/` folders).

To rebuild the corpus, run the steps in §3 with your own access, especially Europresse via your library. The search terms, date range and Europresse query are in `config.yaml` and §9. A list of article metadata (title, outlet, date, URL or Europresse ID) can be shared on request, subject to the institution's answer on what may be shared.

**Before every push**, check what would be included:
```bash
git status --ignored
```
