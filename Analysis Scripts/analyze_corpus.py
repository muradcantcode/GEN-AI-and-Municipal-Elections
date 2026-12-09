#!/usr/bin/env python3
"""Analyse the French municipal-election press corpus. Python 3.10+.

Install: python3 -m pip install pandas numpy scipy matplotlib networkx openpyxl
Run:     python3 analyze_corpus.py --db corpus_temp.db --out results
Check the matching Excel export by adding --xlsx corpus_temp.xlsx.
See --help for sensitivity filters. The SQLite connection is read-only.
The HTML report is self-contained. No article prose or snippets are exported.
"""

import argparse
import base64
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from html import escape
from itertools import combinations
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import unicodedata

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import MaxNLocator
import networkx as nx
import numpy as np
import pandas as pd
import scipy
from scipy.optimize import linear_sum_assignment
from scipy.sparse import csr_matrix


START, END = pd.Timestamp("2025-09-01"), pd.Timestamp("2026-03-31")
FIRST, SECOND = pd.Timestamp("2026-03-15"), pd.Timestamp("2026-03-22")
ONE_DAY = pd.Timedelta(days=1)
AI, INFLUENCE = "AI terms", "influence-operation terms only"
BASIS = {"ai": AI, "influence": INFLUENCE}
CALENDAR = "https://www.elections.interieur.gouv.fr/scrutins/elections-municipales-et-communautaires/elections-municipales-et-communautaires-je-suis-electeur"


def arguments():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", type=Path, default=Path("data/corpus.db"), help="Master SQLite database (opened read-only).")
    p.add_argument("--xlsx", type=Path, help="Optional independent Articles and Matches export to reconcile.")
    p.add_argument("--out", type=Path, default=Path("corpus_analysis"), help="Destination for the report, figures, tables and run settings.")
    p.add_argument("--basis", choices=["all", *BASIS], default="all", help="Publication eligibility by the pipeline's ai_basis field (default: all).")
    p.add_argument("--tier", choices=["all", "central", "mention"], default="all")
    p.add_argument("--outlet", action="append", default=[], help="Exact outlet name. Repeat to combine outlets.")
    p.add_argument("--media", choices=["all", "text", "video", "audio"], default="all")
    p.add_argument("--exclude-live", action="store_true", help="Exclude live blogs from publications as well as text analysis.")
    p.add_argument("--exclude-paywalled", action="store_true", help="Exclude rows flagged 1. Unknown status remains eligible.")
    p.add_argument("--text-basis", choices=["selected", *BASIS], help="Text subset of the publication selection. Default: AI terms when --basis all, otherwise the selected basis.")
    p.add_argument("--include-live-text", action="store_true", help="Admit eligible live blogs to the pool of text representatives.")
    p.add_argument("--round1-start", type=date.fromisoformat, default=date(2026, 3, 2), help="First analytic window start (inclusive). Use 2025-09-01 for the entire lead-up.")
    p.add_argument("--topics", type=int, default=5, help="Requested NMF rank, reduced if necessary for small subsets.")
    p.add_argument("--seed", type=int, default=42, help="First of three consecutive NMF seeds.")
    a = p.parse_args()
    if not START <= pd.Timestamp(a.round1_start) <= FIRST:
        p.error("--round1-start must be between 2025-09-01 and 2026-03-15 inclusive")
    if a.topics < 2 or not 0 <= a.seed < 2**32 - 3:
        p.error("--topics must be at least 2 and --seed must be between 0 and 4294967292")
    a.text_basis = a.text_basis or ("ai" if a.basis == "all" else "selected")
    return a


def read_database(path):
    uri = path.expanduser().resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")  # Keep the input queries on one read snapshot.
        articles = pd.read_sql_query("""
            SELECT a.id AS article_id, v.outlet, a.published_at, a.title, a.subtitle,
                   a.body_text, a.word_count, a.relevance_tier, a.ai_basis, a.is_live_blog,
                   a.same_text_as, a.content_hash, a.is_paywalled, v.media_type, v.downloaded_via
            FROM articles a JOIN article_summary v ON v.article_id = a.id
            WHERE a.kept = 1 ORDER BY a.id""", db)
        matches = pd.read_sql_query("""
            SELECT m.article_id, t.term, t.term_group, t.weak, t.case_sensitive, t.regex,
                   m.count, m.in_title, m.in_lead, m.in_body
            FROM article_terms m JOIN terms t ON t.id = m.term_id
            JOIN articles a ON a.id = m.article_id WHERE a.kept = 1
            ORDER BY m.article_id, t.term_group, t.term""", db)
        outlets = [x[0] for x in db.execute("SELECT name FROM sources ORDER BY name")]
        database_rows = db.execute("SELECT count(*) FROM articles").fetchone()[0]
    if articles.article_id.duplicated().any():
        raise ValueError("Duplicate article_id in the shortlist view")
    for column in ("title", "subtitle", "body_text", "same_text_as", "content_hash"):
        articles[column] = articles[column].fillna("")
    # Keep the original local calendar date, including for timezone-bearing timestamps.
    articles["day"] = pd.to_datetime(articles.published_at.str[:10], format="%Y-%m-%d", errors="raise")
    if articles.day.isna().any():
        raise ValueError("A kept article has no publication date")
    return articles, matches, outlets, database_rows


def check_workbook(path, articles, matches):
    from openpyxl import load_workbook  # Optional for a database-only run.
    def normalized(row):
        return tuple(None if pd.isna(value) or value == "" else value for value in row)
    fields = {"Articles": ["article_id", "outlet", "published_at", "ai_basis", "relevance_tier", "is_live_blog", "is_paywalled", "media_type"],
              "Matches": ["article_id", "term_group", "term", "count", "in_title", "in_lead", "in_body"]}
    with closing(load_workbook(path, data_only=True, read_only=True)) as book:
        sizes = {}
        for sheet, source in (("Articles", articles), ("Matches", matches)):
            rows = iter(book[sheet].values)
            header = next(rows)
            cols = [header.index(name) for name in fields[sheet]]
            excel = Counter(normalized(row[i] for i in cols) for row in rows if row[cols[0]] is not None)
            sql = Counter(normalized(row) for row in source[fields[sheet]].itertuples(index=False, name=None))
            if excel != sql:
                raise ValueError(f"{sheet} differs from SQLite on {', '.join(fields[sheet])}: "
                                 f"{sum((excel - sql).values())} Excel-only and {sum((sql - excel).values())} DB-only rows")
            sizes[sheet] = sum(sql.values())
    return {"file": path.name, "rows": sizes, "fields": fields}


def story_ids(articles):
    """Connected components on the full shortlist, before any analytic filters."""
    graph = nx.Graph()
    graph.add_nodes_from(articles.article_id)
    seen_hash = {}
    unresolved = set()
    for row in articles.itertuples():
        for reference in re.findall(r"#\s*(\d+)", row.same_text_as or ""):
            other = int(reference)
            if other in graph:
                graph.add_edge(row.article_id, other)
            else:
                unresolved.add(other)
        if row.content_hash:
            other = seen_hash.setdefault(row.content_hash, row.article_id)
            graph.add_edge(row.article_id, other)
    mapping = {article: min(component) for component in nx.connected_components(graph) for article in component}
    return articles.article_id.map(mapping), sorted(unresolved)


def select_articles(articles, a, outlets):
    unknown = set(a.outlet) - set(outlets)
    if unknown:
        raise ValueError(f"Unknown outlet(s): {', '.join(sorted(unknown))}. Available: {', '.join(outlets)}")
    keep = articles.day.between(START, END)
    for field, value in (("ai_basis", BASIS.get(a.basis)), ("relevance_tier", a.tier), ("media_type", a.media)):
        if value and value != "all":
            keep &= articles[field].eq(value)
    if a.outlet:
        keep &= articles.outlet.isin(a.outlet)
    if a.exclude_live:
        keep &= ~articles.is_live_blog.eq(1)
    if a.exclude_paywalled:
        keep &= ~articles.is_paywalled.eq(1)
    return articles.loc[keep].sort_values(["day", "article_id"]).copy()


def daily_counts(articles):
    index = pd.date_range(START, END, name="day")
    starts = articles.sort_values(["day", "article_id"]).drop_duplicates("story_id")
    subsets = {"articles": articles, "story_starts": starts,
               "ai_term_articles": articles[articles.ai_basis.eq(AI)],
               "influence_only_articles": articles[articles.ai_basis.eq(INFLUENCE)],
               "central_articles": articles[articles.relevance_tier.eq("central")],
               "live_blogs": articles[articles.is_live_blog.eq(1)]}
    return pd.DataFrame({name: frame.groupby("day").size().reindex(index, fill_value=0)
                         for name, frame in subsets.items()}, index=index)


def binned_counts(daily, unit):
    rows = []
    for period, group in daily.groupby(daily.index.to_period(unit)):
        rows.append({"calendar_period": str(period), "observed_from": group.index.min(),
                     "observed_through": group.index.max(), "observed_days": len(group),
                     **group.sum().to_dict(), "articles_per_day": group.articles.mean()})
    return pd.DataFrame(rows)


def time_tables(articles, a):
    raw = daily_counts(articles)
    r1 = pd.Timestamp(a.round1_start)
    bounds = [("Before round windows", START, r1 - ONE_DAY), ("Round 1", r1, FIRST),
              ("Round 2", FIRST + ONE_DAY, SECOND), ("After round 2", SECOND + ONE_DAY, END)]
    shared = min((FIRST - r1).days + 1, (SECOND - FIRST).days)
    windows = [("partition", *v) for v in bounds if v[1] <= v[2]]
    windows += [("matched", name, end - (shared - 1) * ONE_DAY, end)
                for name, end in [("Round 1", FIRST), ("Round 2", SECOND)]]
    windows += [("entire lead-up", "Round 1", START, FIRST),
                ("entire lead-up", "Round 2", FIRST + ONE_DAY, SECOND)]
    period_rows, aligned = [], []
    for kind, name, begin, end in windows:
        days = raw.loc[begin:end]
        period_rows.append({"comparison": kind, "period": name, "from": begin, "through": end,
                            "days": len(days), **days.sum().to_dict(), "articles_per_day": days.articles.mean(),
                            "story_starts_per_day": days.story_starts.mean()})
        if kind == "partition" and name in ("Round 1", "Round 2"):
            block = days.reset_index().copy()
            block.insert(0, "round", name)
            block["day_relative_to_ballot"] = (block.day - end).dt.days
            block["within_round_3d_mean"] = block.articles.rolling(3).mean()
            aligned.append(block)
    daily = raw.copy()
    daily["articles_7d_trailing_mean"] = daily.articles.rolling(7).mean()
    daily["story_starts_7d_trailing_mean"] = daily.story_starts.rolling(7).mean()
    for name, begin, end in bounds:
        daily.loc[begin:end, "period"] = name
    active = daily.articles[daily.articles.gt(0)].sort_values()
    threshold = max(2, int(active.iloc[math.ceil(0.9 * len(active)) - 1])) if len(active) else 2
    local_max = daily.articles.rolling(7, center=True, min_periods=1).max()
    peaks = daily[daily.articles.ge(threshold) & daily.articles.eq(local_max)].copy()
    peaks["outlets"] = articles.groupby("day").outlet.nunique().reindex(peaks.index)
    peaks["days_to_first_ballot"] = (FIRST - peaks.index).days
    return {"daily": daily.reset_index(), "weekly": binned_counts(raw, "W-SUN"),
            "monthly": binned_counts(raw, "M"), "periods": pd.DataFrame(period_rows),
            "aligned": pd.concat(aligned, ignore_index=True), "peaks": peaks.reset_index()}, threshold


def outlet_and_sensitivity(articles, outlets, a):
    r1 = pd.Timestamp(a.round1_start)
    def measures(group):
        n1 = group.day.between(r1, FIRST).sum()
        n2 = group.day.between(FIRST + ONE_DAY, SECOND).sum()
        return {"articles": len(group), "distinct_stories": group.story_id.nunique(),
                "round1_articles": n1, "round1_per_day": n1 / ((FIRST - r1).days + 1),
                "round2_articles": n2, "round2_per_day": n2 / (SECOND - FIRST).days}
    rows = []
    months = pd.period_range(START, END, freq="M")
    monthly = []
    for outlet in sorted(set(a.outlet) or set(outlets)):
        group = articles[articles.outlet.eq(outlet)]
        rows.append({"outlet": outlet, **measures(group),
                     "share_of_selected_pct": 100 * len(group) / len(articles) if len(articles) else np.nan,
                     "ai_term_articles": group.ai_basis.eq(AI).sum(), "influence_only_articles": group.ai_basis.eq(INFLUENCE).sum(),
                     "central": group.relevance_tier.eq("central").sum(), "mentions": group.relevance_tier.eq("mention").sum(),
                     "live_blogs": group.is_live_blog.eq(1).sum(), "paywall_flagged": group.is_paywalled.eq(1).sum(),
                     "paywall_unknown": group.is_paywalled.isna().sum(), "text": group.media_type.eq("text").sum(),
                     "video": group.media_type.eq("video").sum(), "audio": group.media_type.eq("audio").sum(),
                     "europresse": group.downloaded_via.eq("europresse").sum()})
        for month, n in group.groupby(group.day.dt.to_period("M")).size().reindex(months, fill_value=0).items():
            monthly.append({"outlet": outlet, "month": str(month), "articles": n})
    is_ai = articles.ai_basis.eq(AI)
    central = articles.relevance_tier.eq("central")
    nonlive = ~articles.is_live_blog.eq(1)
    samples = [("Selected publications", articles), ("AI terms", articles[is_ai]),
               ("Influence-operation terms only", articles[articles.ai_basis.eq(INFLUENCE)]),
               ("Central", articles[central]), ("Exclude live blogs", articles[nonlive]),
               ("AI terms, central, exclude live blogs", articles[is_ai & central & nonlive])]
    sensitivity = []
    for name, group in samples:
        counts = group.groupby("day").size()
        maximum = int(counts.max()) if len(counts) else 0
        dates = [d.date().isoformat() for d in counts.index[counts.eq(maximum)]]
        sensitivity.append({"subset_within_selection": name, **measures(group), "daily_max": maximum,
                            "max_dates": " | ".join(dates)})
    return {"outlets": pd.DataFrame(rows).sort_values(["articles", "outlet"], ascending=[False, True]),
            "outlets_monthly": pd.DataFrame(monthly), "sensitivity": pd.DataFrame(sensitivity)}


def dictionary_matches(matches, articles):
    tally = matches[matches.article_id.isin(articles.article_id)]
    return tally.groupby(["term_group", "term"], as_index=False).agg(
        articles=("article_id", "nunique"), occurrences=("count", "sum"),
        articles_in_title=("in_title", "sum"), articles_in_lead=("in_lead", "sum"),
        articles_in_body=("in_body", "sum")).sort_values(["term_group", "articles", "occurrences", "term"],
                                                         ascending=[True, False, False, True])


APOSTROPHES = str.maketrans({"’": "'", "‘": "'", "ʼ": "'", "‐": "-", "‑": "-", "\u00ad": ""})
WORD = re.compile(r"[^\W\d_]+", re.UNICODE)
STOP = set("""
a à abord afin ai aie aient aies ait allez alors an ans après assez au aucun aucune aujourd aujourd'hui
auprès auquel aura auraient aurait aurais aurez auront aussi autant autour autre autres autrement aux
avaient avais avait avant avec avez avons ayant bien bientôt bon car ce ceci cela celle celles celui cent
cependant certain certaine certaines certains ces cet cette ceux chacun chacune chaque chez ci cinq comme
comment contre d dans de debout depuis derrière des désormais desquelles desquels deux devant devra devrait
devraient doivent doit donc dont du durant dès déjà elle elles en encore entre environ envers est et
eu eue eues eux existe explique fois font fort furent fut faire fais faisait faisant faisaient fait faite
faites faits façon grâce grand grande grands grandes hors ici il ils importe j jamais je jusque jusqu juste
l la laquelle le lequel les lesquelles lesquels leur leurs lui lorsque lorsqu là malgré ma mais matin me
mes mieux mille moi moins moment mon monsieur mme même mêmes n ne ni nombreux nombreuses non nos notamment
notre nous nouveau nouvelle nouveaux nouvelles nul néanmoins on ont or ou où oui outre par parce parfois
parmi part pas pendant peut peu peuvent peux peut-être plupart plus plusieurs plutôt pour pourquoi pourtant
pourra pourrait pourraient pouvons précisément presque puis puisque puisqu qu quand quant quatre que quel
quelle quelles quelqu quelque quelques quels qui quoi quiconque rien s sa sans sauf se selon semble sera
seraient serais serait seront ses seul seule seulement si sien soit soient sommes son sont sous souvent
soyez suis suite sujet sur surtout t ta tandis tant tard te tel telle telles tels tes toi ton toujours
tous tout toute toutes très trop trois tu un une unes uns va vais vaut vers via vient voici voilà voire
voir vont vos votre vous vs y ça été étant êtes être étions était étaient étais étions étiez être avoir
aurai aurons eût eûmes eussent soi moyen dit dire disait disent ajoute ajouté indique ajoute-t-il
publie publié publiée mise mis jour lire également enfin eux-mêmes puis-là celui-ci celle-ci
""".split())
SHORT = {"RN", "LR", "PS", "UE"}
BOILERPLATE = re.compile(r"^(?:(?:publie|mis a jour) le(?:\s+(?:mis a jour le|a|\d.*))?|"
                         r"(?:a lire (?:aussi|egalement)|lire (?:aussi|egalement))\s*[:\-].*|"
                         r"(?:publicite|partager(?: cet article)?|ecouter cet article|temps de lecture(?:\s*:.*)?))$", re.I)


def fold(s):
    s = unicodedata.normalize("NFKD", s.translate(APOSTROPHES))
    return "".join(c for c in s if not unicodedata.combining(c))


def token(word):
    if word in ("IA", "AI") or word in SHORT:
        return word
    word = word.lower()
    if len(word) < 3 or word in STOP:
        return None
    return word


def frequencies(paragraphs):
    words, pairs = Counter(), Counter()
    for line in paragraphs:
        last, end = None, 0
        for match in WORD.finditer(line):
            term = token(match.group())
            if term:
                words[term] += 1
                # Only true neighbours. Punctuation, elisions and stopwords break adjacency.
                if last and re.fullmatch(r"[\s-]+", line[end:match.start()]):
                    pairs[last + " " + term] += 1
            last, end = term, match.end()
    return words, pairs


def unique_paragraphs(row):
    def clean(value):
        return " ".join(unicodedata.normalize("NFC", value).translate(APOSTROPHES).split())
    def key(value):
        return " ".join(re.findall(r"[^\W_]+", fold(value).lower()))
    body = [clean(p) for p in (row.body_text or "").splitlines() if p.strip()]
    body_keys = " " + " ".join(key(p) for p in body) + " "
    extra = [clean(s) for s in (row.title, row.subtitle) if s and " " + key(s) + " " not in body_keys]
    seen, lines = set(), []
    for line in extra + body:
        normalized = key(line)
        if normalized and normalized not in seen and not BOILERPLATE.fullmatch(fold(line)):
            lines.append(line)
            seen.add(normalized)
    return lines


@dataclass
class TextStory:
    story_id: int
    article_id: int
    outlet: str
    day: str
    full: list
    context: list


def text_stories(articles, matches, a):
    eligible = articles.copy()
    if a.text_basis != "selected":
        eligible = eligible[eligible.ai_basis.eq(BASIS[a.text_basis])]
    if not a.include_live_text:
        eligible = eligible[~eligible.is_live_blog.eq(1)]
    # Prefer the longest available extraction in each retained component, then the lowest ID.
    eligible = eligible.assign(length=eligible.body_text.fillna("").str.len())
    reps = eligible.sort_values(["length", "article_id"], ascending=[False, True]).drop_duplicates("story_id")
    terms = matches[matches.term_group.eq("ai")]
    compiled = {(t.term, t.case_sensitive): re.compile(t.regex, 0 if t.case_sensitive else re.I)
                for t in terms.drop_duplicates(["term", "case_sensitive"]).itertuples()}
    patterns = {i: [compiled[t.term, t.case_sensitive] for t in group.itertuples()]
                for i, group in terms.groupby("article_id")}
    docs = []
    for row in reps.sort_values("story_id").itertuples():
        lines, context = unique_paragraphs(row), []
        for line in lines:
            folded = re.sub(r"\b(?:ia|ai)\b", lambda m: m[0] if m[0] in ("IA", "AI") else "§", fold(line), flags=re.I)
            if any(rx.search(folded) for rx in patterns.get(row.article_id, ())):
                context.append(line)
        docs.append(TextStory(row.story_id, row.article_id, row.outlet, row.day.date().isoformat(), lines, context))
    return docs, len(eligible)


def vocabulary(docs):
    rows, context_counts = [], []
    for scope in ("full", "context"):
        totals, supports = [Counter(), Counter()], [Counter(), Counter()]
        for doc in docs:
            counters = frequencies(getattr(doc, scope))
            for i, items in enumerate(counters):
                totals[i].update(items)
                supports[i].update(items.keys())
            if scope == "context":
                context_counts.append(counters[0] + counters[1])
        for i, unit in enumerate(("word", "bigram")):
            denominator = sum(totals[i].values())
            ranked = sorted(totals[i], key=lambda t: (-totals[i][t], -supports[i][t], t))
            retained = [t for t in ranked if supports[i][t] >= 2][:200]
            for term in retained:
                rows.append([scope, unit, term, totals[i][term], supports[i][term], denominator,
                             10000 * totals[i][term] / denominator])
    return pd.DataFrame(rows, columns=["scope", "unit", "term", "occurrences", "stories", "eligible_tokens_or_pairs", "per_10000"]), context_counts


# Codebook patterns run over accent-folded French. Each concept or frame is counted
# once per story. Adding a bare election or AI anchor to a frame would bias that measure.
CONCEPTS = {
    "Affiches": r"affiches?|affichage",
    "Algorithmes": r"algorithmes?|algorithmiques?",
    "Candidats": r"candidat(?:e|es|s)?",
    "ChatGPT": r"chatgpt",
    "Chatbots": r"chatbots?|agents? conversationnels?|robots? conversationnels?",
    "Coûts": r"couts?|economies?|budgets?",
    "Deepfakes": r"deep[ -]?fakes?|hypertrucages?|videos? truquees?",
    "Données": r"donnees personnelles|donnees (?:publiques|numeriques)",
    "Désinformation": r"desinformation|mesinformation|infox|fausses? informations?|fake news",
    "Images": r"images?|photos?|photographies?|illustrations?",
    "Ingérences": r"ingerences?|manipulation de l'information",
    "Programmes": r"programmes? (?:electoraux|electoral|municipal|municipaux)|programmes? (?:du|des) candidats?",
    "Régulation": r"regulation|reglementation|charte|cnil|arcom|code electoral",
    "Réseaux sociaux": r"reseaux? socia(?:l|ux)|plateformes? (?:en ligne|numeriques?)",
    "Sécurité": r"securite|surete",
    "Services publics": r"services? (?:publics?|municipa(?:l|ux))",
    "Surveillance": r"videosurveillance|videoprotection|reconnaissance faciale|surveillance",
    "Tracts": r"tracts?|professions? de foi",
    "Vidéos": r"videos?|clips?",
    "Viginum": r"viginum",
    "Électeurs": r"electeurs?|electrices?|electorats?",
}
FRAMES = {
    "Election integrity and deception": r"desinformation|mesinformation|infox|fake news|fausses? informations?|ingerences?|deep[ -]?fakes?|hypertrucages?|faux comptes|manipulation de l'information|usurpation",
    "Campaign communication": r"tracts?|affiches?|slogans?|professions? de foi|materiel de campagne|clips? de campagne|communication (?:politique|electorale|de campagne)|rediger (?:un |le |son )?programme",
    "Rules and accountability": r"regul(?:ation|er)|reglementation|encadr(?:er|ement)|code electoral|cnil|rgpd|arcom|transparence|chartes? (?:ethiques?|de bonne conduite)|droits? d'auteur",
    "Policing and surveillance": r"videosurveillance|videoprotection|reconnaissance faciale|cameras? (?:de surveillance|intelligentes?|augmentees?)|police municipale",
    "Municipal services": r"services? (?:publics?|municipa(?:l|ux))|demarches? administratives?|gestion (?:des dechets|du trafic|municipale)|agents? municipaux|relation (?:aux|avec les) usagers",
    "Efficiency and cost": r"gain(?:s)? de temps|gagn(?:er|e|ent) (?:du |un temps)|moindre cout|moins (?:cher|couteu)\w*|economis\w*|redui\w* les couts|productivite|automatis\w*",
}
TONE = {
    "positive": r"util(?:e|es|ite)|benefi\w*|opportunites?|prometteu\w*|efficac\w*|amelior\w*|facilit\w*|avantages?|fiables?|fiabilite|reussi\w*|reussite|innovant\w*|rassur\w*",
    "negative": r"menac\w*|risqu\w*|danger\w*|inquiet\w*|nuis\w*|noci\w*|tromp\w*|malveill\w*|manipul\w*|harcel\w*|diffam\w*|craign\w*|crain(?:t|te|tes)|problemati\w*|contestabl\w*|fraud\w*|abus(?:if|ifs|ive|ives)?|nefaste\w*",
}


def compile_codes(codebook):
    return {name: re.compile(r"(?<!\w)(?:" + expr + r")(?!\w)", re.I) for name, expr in codebook.items()}


def sentiment_hits(lines, patterns):
    hits = Counter({"positive": 0, "negative": 0})
    nwords = 0
    for line in lines:
        for clause in re.split(r"[.!?;,:…]+|\b(?:mais|pourtant)\b", fold(line).lower()):
            words = WORD.findall(clause)
            nwords += len(words)
            for i, word in enumerate(words):
                for label, pattern in patterns.items():
                    if not pattern.fullmatch(word):
                        continue
                    prior = words[max(0, i - 3):i]
                    negated = bool(set(prior) & {"pas", "sans", "aucun", "aucune", "jamais", "ni", "guere", "nullement"})
                    # Handle French post-verbal negation, e.g. « ne menace pas ».
                    negated |= bool({"ne", "n"} & set(prior) and {"pas", "jamais"} & set(words[i + 1:i + 3]))
                    result = ("negative" if label == "positive" else "positive") if negated else label
                    hits[result] += 1
    return hits["positive"], hits["negative"], nwords


def content_codes(docs):
    concepts, frames, tone = map(compile_codes, (CONCEPTS, FRAMES, TONE))
    nodes, pairs = Counter(), Counter()
    stories, frame_rows = [], []
    for doc in docs:
        present, edges, detected = set(), set(), set()
        for line in doc.context:
            line = fold(line)
            found = {name for name, rx in concepts.items() if rx.search(line)}
            present.update(found)
            edges.update(combinations(sorted(found), 2))
            detected.update(name for name, rx in frames.items() if rx.search(line))
        nodes.update(present)
        pairs.update(edges)
        pos, neg, words = sentiment_hits(doc.context, tone)
        if not doc.context:
            category = "No matched passage"
        elif not pos and not neg:
            category = "No tone cue"
        elif pos == neg:
            category = "Equal nonzero cues"
        else:
            category = "More positive cues" if pos > neg else "More negative cues"
        stories.append([doc.story_id, doc.article_id, doc.day, doc.outlet, len(doc.full), len(doc.context), words,
                        pos, neg, 1000 * (pos - neg) / words if words else None, category, " | ".join(sorted(detected))])
        if doc.context:
            frame_rows.extend([doc.story_id, doc.outlet, name, int(name in detected)] for name in frames)
    coding = pd.DataFrame(stories, columns=["story_id", "representative_article_id", "representative_day", "representative_outlet",
                          "paragraphs", "context_paragraphs", "context_words", "positive_cues", "negative_cues",
                          "net_cues_per_1000_words", "tone", "frames"])
    framed = pd.DataFrame(frame_rows, columns=["story_id", "representative_outlet", "frame", "detected"])
    frame_table = framed.groupby("frame").detected.agg(stories="sum", stories_with_context="size").reindex(FRAMES, fill_value=0)
    frame_table["pct_of_stories_with_context"] = 100 * frame_table.stories / frame_table.stories_with_context.replace(0, np.nan)
    frame_outlet = framed.groupby(["representative_outlet", "frame"]).detected.agg(stories="sum", stories_with_context="size").reset_index()
    frame_outlet["pct_of_stories_with_context"] = 100 * frame_outlet.stories / frame_outlet.stories_with_context
    tone_table = coding.groupby("tone").size().reindex(["More negative cues", "More positive cues", "Equal nonzero cues", "No tone cue", "No matched passage"], fill_value=0).reset_index(name="stories")
    tone_table["pct_of_text_stories"] = 100 * tone_table.stories / len(coding) if len(coding) else np.nan
    node_table = pd.DataFrame([[n, nodes[n]] for n in concepts], columns=["concept", "stories"])
    edge_table = pd.DataFrame([[u, v, n, n / math.sqrt(nodes[u] * nodes[v])] for (u, v), n in pairs.items() if n >= 3],
                              columns=["concept_a", "concept_b", "stories_same_paragraph", "normalized_weight"])
    edge_table = edge_table.sort_values(["stories_same_paragraph", "normalized_weight", "concept_a", "concept_b"], ascending=[False, False, True, True])
    weighted_degree = Counter()
    for edge in edge_table.itertuples():
        weighted_degree[edge.concept_a] += edge.stories_same_paragraph
        weighted_degree[edge.concept_b] += edge.stories_same_paragraph
    node_table["weighted_degree"] = node_table.concept.map(weighted_degree).fillna(0).astype(int)
    book = [[kind, name, expr] for kind, group in (("concept", CONCEPTS), ("frame", FRAMES), ("tone", TONE)) for name, expr in group.items()]
    return {"story_coding": coding, "frames": frame_table.sort_values("stories", ascending=False).reset_index(),
            "frames_by_outlet": frame_outlet, "sentiment": tone_table, "network_nodes": node_table,
            "network_edges": edge_table, "codebook": pd.DataFrame(book, columns=["measure", "label", "accent_folded_regex"])}


MODEL_STOP = {"IA", "AI", "intelligence", "artificielle", "artificielles", "intelligence artificielle",
              "municipale", "municipales", "élection", "élections", "élections municipales",
              "élection municipale", "franceinfo", "newsletter", "lire", "abonnés", "partager"}


def fit_nmf(x, k, seed, max_iter=400):
    """Multiplicative updates for non-negative least squares with Frobenius loss."""
    rng = np.random.default_rng(seed)
    w, h = rng.random((x.shape[0], k)) + 0.1, rng.random((k, x.shape[1])) + 0.1
    norm2, previous = x.multiply(x).sum(), np.inf
    for step in range(1, max_iter + 1):
        h *= np.asarray(x.T @ w).T / np.maximum((w.T @ w) @ h, 1e-12)
        w *= np.asarray(x @ h.T) / np.maximum(w @ (h @ h.T), 1e-12)
        if step % 20 == 0:
            err2 = norm2 + ((w.T @ w) * (h @ h.T)).sum() - 2 * (w * (x @ h.T)).sum()
            error = math.sqrt(max(0, err2) / norm2)
            if abs(previous - error) < 1e-5:
                break
            previous = error
    scales = np.maximum(np.linalg.norm(h, axis=1), 1e-12)
    return error, w * scales, h / scales[:, None], step


def model_topics(docs, counts, a):
    topic_cols = ["topic", "top_features", "dominant_stories", "pct_of_modeled_stories", "seed_stability", "illustrative_article_ids"]
    assign_cols = ["story_id", "representative_article_id", "dominant_topic", "dominant_weight_share"]
    topics, assignments = pd.DataFrame(columns=topic_cols), pd.DataFrame(columns=assign_cols)
    info = {"method": "TF-IDF NMF", "requested_rank": a.topics, "first_seed": a.seed, "starts": 3}
    df = Counter(term for doc in counts for term in doc)
    nonempty = sum(bool(doc) for doc in counts)
    min_df = 3 if nonempty >= 30 else 2
    vocab = sorted((t for t, n in df.items() if min_df <= n <= .65 * nonempty and t not in MODEL_STOP),
                   key=lambda t: (-df[t], t))[:1000]
    idx = {t: j for j, t in enumerate(vocab)}
    data, rows, cols, ids = [], [], [], []
    for i, doc in enumerate(counts):
        features = [(idx[t], (1 + math.log(n)) * (1 + math.log((1 + nonempty) / (1 + df[t]))))
                    for t, n in doc.items() if t in idx]
        if not features:
            continue
        scale = math.sqrt(sum(weight**2 for _, weight in features))
        for j, weight in features:
            rows.append(len(ids))
            cols.append(j)
            data.append(weight / scale)
        ids.append(i)
    info.update(eligible_feature_vectors=len(ids), features=len(vocab), min_document_frequency=min_df)
    if len(ids) < 10 or len(vocab) < 15:
        info.update(rank=0, modeled_stories=0, reason="Topic fitting requires at least 10 usable stories and 15 repeated features.")
        return topics, assignments, info
    k = min(a.topics, len(ids) // 5, len(vocab))
    x = csr_matrix((data, (rows, cols)), shape=(len(ids), len(vocab)))
    fits = [fit_nmf(x, k, a.seed + j) for j in range(3)]
    best = min(range(len(fits)), key=lambda j: fits[j][0])
    error, w, h, iterations = fits[best]
    agreements = []
    for j, (_, _, other, _) in enumerate(fits):
        if j != best:
            cos = h @ other.T
            left, right = linear_sum_assignment(-cos)
            agreements.append(cos[left, right])
    stability = np.mean(agreements, axis=0)
    dominant = w.argmax(axis=1)
    sizes = np.bincount(dominant, minlength=k)
    order = sorted(range(k), key=lambda j: (-sizes[j], j))
    numbers = {old: new for new, old in enumerate(order, 1)}
    fractions = w / np.maximum(w.sum(axis=1, keepdims=True), 1e-12)
    topic_rows = []
    for j in order:
        terms = [vocab[v] for v in np.argsort(-h[j], kind="stable")[:8]]
        examples = sorted(np.flatnonzero(dominant == j), key=lambda i: -fractions[i, j])[:3]
        topic_rows.append([numbers[j], " · ".join(terms), int(sizes[j]), 100 * sizes[j] / len(ids), stability[j],
                           " | ".join(str(docs[ids[i]].article_id) for i in examples)])
    assignment_rows = [[docs[i].story_id, docs[i].article_id, numbers[dominant[n]], fractions[n, dominant[n]]]
                       for n, i in enumerate(ids)]
    info.update(rank=k, modeled_stories=len(ids), chosen_seed=a.seed + best, iterations=iterations, relative_frobenius_error=error,
                mean_seed_stability=float(stability.mean()))
    return pd.DataFrame(topic_rows, columns=topic_cols), pd.DataFrame(assignment_rows, columns=assign_cols), info


# Case selection is fixed for this election. Counts follow the current publication filters.
# The two regexes must both match the title, standfirst or first 120 body words collectively.
CASES = [
    ("2026-03-06", "The operation targeting Pierre-Yves Bournazel in Paris",
     r"bournazel", r"ingerenc|attaque informationnelle|operation (?:de |d')?desinformation|storm.1516",
     "VIGINUM dates the first circulation to 2 March and amplification to 4 March. The election protection network subsequently described the operation in bulletin 6.",
     "VIGINUM election report, pp. 9–10", "https://www.sgdsn.gouv.fr/files/files/viginum/Publications/20260611_SGDSN_VIGINUM_Rapport-public_Elections-municipales.pdf#page=11"),
    ("2026-03-10", "Suspected interference in Marseille and Toulouse",
     r"delogu|piquemal|candidats? (?:de la france insoumise|lfi|insoumis)|marseille et (?:de |a )?toulouse",
     r"ingerenc|desinformation|campagne malveillante|faux sites?",
     "The election protection network met on 9 March. Its 10 March bulletin described suspicious online activity targeting candidates in Marseille and Toulouse. The investigation was ongoing that day.",
     "SGDSN / RCPE bulletin 7, 10 March", "https://www.sgdsn.gouv.fr/files/files/Publications/202603009_SGDSN_RCPE_Bulletin%20d%27information%207%20VF.pdf#page=1"),
    ("2026-03-28", "The challenge to the Toulouse result",
     r"piquemal", r"recours|annul|contest",
     "François Piquemal discussed his challenge to the Toulouse election result in a 28 March interview. His lawyers filed the challenge that day.",
     "La Dépêche du Midi, interview with Piquemal", "https://www.ladepeche.fr/2026/03/28/municipales-a-toulouse-au-juge-dannuler-lelection-ou-pas-francois-piquemal-sexplique-sur-son-recours-contre-lelection-de-jean-luc-moudenc-13297732.php"),
]


def event_checks(articles):
    rows = []
    for day, event, subject, action, summary, title, url in CASES:
        group = articles[articles.day.eq(pd.Timestamp(day))]
        ids = []
        for row in group.itertuples():
            lead = " ".join((row.title or "", row.subtitle or "", " ".join((row.body_text or "").split()[:120])))
            lead = fold(lead).lower()
            if re.search(subject, lead) and re.search(action, lead):
                ids.append(row.article_id)
        matched = group[group.article_id.isin(ids)]
        rows.append([day, event, len(group), group.outlet.nunique(), group.ai_basis.eq(AI).sum(), len(ids),
                     matched.story_id.nunique(), " | ".join(map(str, sorted(ids))), subject, action, summary, title, url])
    return pd.DataFrame(rows, columns=["day", "event", "articles", "outlets", "ai_term_articles",
                        "event_matching_articles", "event_matching_stories", "matching_article_ids",
                        "subject_pattern", "event_pattern", "source_context", "source_title", "source_url"])


INK, MUTED, TEAL, ORANGE, GRID = "#192f39", "#47616c", "#00766c", "#a94e25", "#dce5e6"


def coverage_timeline(daily, dest):
    """Render Figure 1 at manuscript width, with a vector and a print-resolution export."""
    title = "Daily Coverage of AI and Influence Operations in the 2026 French Municipal Elections"
    style = {"font.family": "sans-serif", "font.sans-serif": ["Arial", "Liberation Sans", "DejaVu Sans"],
             "font.serif": ["Times New Roman", "Liberation Serif", "STIXGeneral"], "font.size": 9,
             "text.color": "black", "axes.labelcolor": "black", "axes.edgecolor": "0.12",
             "xtick.color": "0.12", "ytick.color": "0.12", "axes.linewidth": .65,
             "axes.spines.top": False, "axes.spines.right": False, "axes.grid": False,
             "axes.facecolor": "white", "figure.facecolor": "white", "pdf.fonttype": 42,
             "svg.fonttype": "none", "svg.hashsalt": "elections-2026"}
    with plt.rc_context(style):
        fig, ax = plt.subplots(figsize=(6.5, 4.05))
        fig.subplots_adjust(left=.094, right=.972, bottom=.268, top=.785)
        manuscript = {"family": "serif", "size": 12, "ha": "left", "va": "baseline"}
        double_space = 24 / (72 * fig.get_figheight())
        left = .017
        fig.text(left, .948, "Figure 1", weight="bold", **manuscript)
        fig.text(left, .948 - double_space, title, style="italic", **manuscript)

        bars = ax.bar(daily.day, daily.articles, width=.86, color="0.57", linewidth=0,
                      label="Daily Article Count", zorder=1)
        mean, = ax.plot(daily.day, daily.articles_7d_trailing_mean, color="0.06", lw=1.35,
                        solid_capstyle="round", label="7-Day Trailing Mean", zorder=3)
        for day, label in ((FIRST, "R1"), (SECOND, "R2")):
            ax.axvline(day, color="0.28", ls=(0, (3, 2.4)), lw=.7, zorder=2)
            ax.annotate(label, (day, 1), xycoords=("data", "axes fraction"), xytext=(0, 3),
                        textcoords="offset points", ha="center", va="bottom", fontsize=8.5)
        ax.set(xlim=(START - ONE_DAY, END + ONE_DAY), ylim=(0, max(2, daily.articles.max() * 1.075)),
               xlabel="Publication Date", ylabel="Number of Articles")
        months = pd.date_range(START, END, freq="MS")
        month_labels = [m.strftime("%b %Y" if m == months[0] or m.month == 1 else "%b") for m in months]
        ax.set_xticks(months, month_labels)
        ax.yaxis.set_major_locator(MaxNLocator(nbins=8, integer=True, steps=[1, 2, 4, 5, 10]))
        ax.tick_params(direction="out", length=2.6, width=.65, pad=3)
        ax.xaxis.labelpad = 6
        ax.yaxis.labelpad = 5
        ax.legend(handles=[bars, mean], loc="upper left", frameon=False, ncol=2, fontsize=9,
                  handlelength=1.8, handletextpad=.5, columnspacing=1.4, borderaxespad=.45)

        count = int(daily.articles.sum())
        unit = "article" if count == 1 else "articles"
        note = f"AI = artificial intelligence. The series includes {count:,} {unit} across {len(daily)} days."
        fig.text(left, .122, r"$\it{Note.}$ " + note, math_fontfamily="stix", **manuscript)
        fig.text(left, .122 - double_space,
                 "The mean includes days with no articles. R1 and R2 mark the 15 and 22 March ballots.", **manuscript)
        fig.savefig(dest / "coverage_timeline.png", dpi=600)
        fig.savefig(dest / "coverage_timeline.svg", metadata={"Title": title, "Date": None})
        fig.savefig(dest / "coverage_timeline.pdf", metadata={"Title": title, "CreationDate": None})
        plt.close(fig)


def charts(t, dest):
    dest.mkdir(parents=True, exist_ok=True)
    plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 10, "text.color": INK,
                         "axes.labelcolor": MUTED, "axes.edgecolor": GRID, "xtick.color": MUTED,
                         "ytick.color": MUTED, "svg.fonttype": "none", "svg.hashsalt": "elections-2026",
                         "axes.spines.top": False, "axes.spines.right": False,
                         "figure.facecolor": "white", "axes.facecolor": "white"})

    def canvas(title, size=(9.0, 3.65)):
        fig, ax = plt.subplots(figsize=size, layout="constrained")
        ax.set_title(title, fontsize=15, color=INK, fontweight="bold", loc="left", pad=14)
        ax.set_axisbelow(True)
        ax.tick_params(length=0, pad=5)
        return fig, ax

    def save(fig, name):
        fig.savefig(dest / f"{name}.svg", metadata={"Date": None}, bbox_inches="tight", pad_inches=.18)
        fig.savefig(dest / f"{name}.png", dpi=180, bbox_inches="tight", pad_inches=.18)
        plt.close(fig)

    coverage_timeline(t["daily"], dest)

    periods = t["periods"].query("comparison == 'partition' and period in ['Round 1', 'Round 2']")
    fig, ax = canvas("Publication rate from window opening to ballot", (8.5, 2.95))
    y = [1, 0]
    rates = periods.articles_per_day.to_numpy()
    ax.barh(y, rates, color=[TEAL, ORANGE], height=.44)
    longest = max(1, rates.max())
    for yy, row in zip(y, periods.itertuples(index=False)):
        ax.text(row.articles_per_day + longest * .025, yy,
                f"{row.articles_per_day:.2f}  ({row.articles} / {row.days} days)", va="center", fontsize=10)
    labels = []
    for _, row in periods.iterrows():
        begin, end = row["from"], row["through"]
        span = f"{begin.day}–{iso_day(end)}" if begin.to_period("M") == end.to_period("M") else f"{iso_day(begin)}–{iso_day(end)}"
        labels.append(f"{row['period']}\n{span}")
    ax.set_yticks(y, labels)
    ax.set(xlabel="Articles per calendar day", xlim=(0, longest * 1.55), ylim=(-.55, 1.55))
    ax.grid(axis="x", color=GRID, lw=.7)
    save(fig, "round_rates")

    fig, ax = canvas("Daily publications relative to each ballot")
    aligned = t["aligned"]
    common = min(aligned.groupby("round").size())
    ax.axvspan(1 - common, 0, color="#f0f5f4", zorder=0)
    ax.axvline(0, color=MUTED, lw=.9, ls=":")
    for (name, group), color, marker, style in zip(aligned.groupby("round"), [TEAL, ORANGE], ["o", "D"], ["-", "--"]):
        ax.plot(group.day_relative_to_ballot, group.articles, color=color, marker=marker, markersize=4.8,
                lw=1.9, ls=style, label=f"{name} · {group.day.max().strftime('%d %b')}")
    earliest = int(aligned.day_relative_to_ballot.min())
    if earliest >= -20:
        ax.set_xticks(range(earliest, 1))
    else:
        ax.xaxis.set_major_locator(MaxNLocator(nbins=12, integer=True))
    ax.set(xlabel="Days relative to polling day (0)", ylabel="Articles", xlim=(earliest - .4, .45),
           ylim=(-.35, max(2, aligned.articles.max() * 1.22)))
    ax.yaxis.set_major_locator(MaxNLocator(nbins=6, integer=True))
    ax.grid(axis="y", color=GRID, lw=.7)
    ax.legend(loc="upper left", frameon=False, ncol=2)
    save(fig, "election_day_alignment")

    outlets = t["outlets"].iloc[::-1]
    fig, ax = canvas("Publications by outlet and inclusion basis", (8.8, max(2.4, len(outlets) * .34 + 1.25)))
    ys = np.arange(len(outlets))
    ax.barh(ys, outlets.ai_term_articles, color=TEAL, label="AI terms", height=.62)
    ax.barh(ys, outlets.influence_only_articles, left=outlets.ai_term_articles, color="#da9c6a",
            label="Influence-operation terms only", height=.62)
    totals = outlets.articles
    lim = max(1, totals.max()) if len(totals) else 1
    for y, n in zip(ys, totals):
        ax.text(n + .015 * lim, y, str(n), va="center", fontsize=9, color=INK)
    ax.set_yticks(ys, outlets.outlet)
    ax.set(xlabel="Selected publications", xlim=(0, lim * 1.12))
    ax.xaxis.set_major_locator(MaxNLocator(nbins=6, integer=True))
    ax.legend(loc="upper left", bbox_to_anchor=(0, -.16), ncol=2, frameon=False, fontsize=9)
    save(fig, "outlet_coverage")

    fig, ax = canvas("Concepts appearing in the same paragraph", (8.8, 4.9))
    edges = t["network_edges"].head(14)
    if edges.empty:
        ax.text(.5, .5, "No pair appeared together in at least three stories.", ha="center", transform=ax.transAxes)
    else:
        g = nx.Graph()
        for row in edges.itertuples():
            g.add_edge(row.concept_a, row.concept_b, weight=row.stories_same_paragraph)
        # A layout-only bridge keeps disconnected components on the same spatial scale.
        # Only the observed edges in g are drawn or counted.
        layout = nx.Graph()
        layout.add_edges_from((u, v, {"distance": 1.0}) for u, v in g.edges())
        components = sorted(nx.connected_components(g), key=lambda nodes: (-len(nodes), min(nodes)))
        hubs = [min(nodes, key=lambda n: (-g.degree(n), n)) for nodes in components]
        for hub in hubs[1:]:
            layout.add_edge(hubs[0], hub, distance=1.8)
        pos = nx.kamada_kawai_layout(layout, weight="distance", pos=nx.circular_layout(layout))
        support = t["network_nodes"].set_index("concept").stories
        sizes = [200 + 590 * support[n] / support.max() for n in g]
        widths = [1.1 + 4 * g[u][v]["weight"] / edges.stories_same_paragraph.max() for u, v in g.edges()]
        nx.draw_networkx_edges(g, pos, width=widths, alpha=.62, edge_color="#86a4ae", ax=ax)
        nx.draw_networkx_nodes(g, pos, node_size=sizes, node_color="#d2e8e4", edgecolors=TEAL, linewidths=1.3, ax=ax)
        # A small offset keeps labels clear of the nodes.
        labels = {n: (xy[0], xy[1] + .105) for n, xy in pos.items()}
        nx.draw_networkx_labels(g, labels, font_size=9, font_color=INK, ax=ax,
                                bbox={"facecolor": "white", "alpha": .88, "edgecolor": "none", "pad": 1})
        ax.margins(.18, .16)
    ax.axis("off")
    save(fig, "concept_network")


def iso_day(value):
    return pd.Timestamp(value).strftime("%d %b %Y").lstrip("0")


def short_day(value):
    return pd.Timestamp(value).strftime("%d %b").lstrip("0")


def html_table(frame, columns, formats=None):
    formats = formats or {}
    headings = "".join(f'<th scope="col">{escape(h)}</th>' for h in columns.values())
    body = []
    for _, row in frame.iterrows():
        cells = []
        for field in columns:
            v = row[field]
            if pd.isna(v):
                value = "—"
            elif field in formats:
                value = formats[field](v)
            else:
                value = str(v)
            cells.append("<td>" + escape(value) + "</td>")
        body.append("<tr>" + "".join(cells) + "</tr>")
    return '<div class="scroll"><table><thead><tr>' + headings + "</tr></thead><tbody>" + "".join(body) + "</tbody></table></div>"


def report(t, info, a, dest):
    def image(name, alt, caption=None):
        data = base64.b64encode((dest / "figures" / f"{name}.svg").read_bytes()).decode()
        note = f'<figcaption>{escape(caption)}</figcaption>' if caption else ""
        return f'<figure><img alt="{escape(alt)}" src="data:image/svg+xml;base64,{data}">{note}</figure>'
    def link(label, url):
        return f'<a href="{escape(url, quote=True)}">{escape(label)}</a>'
    pct = lambda n: f"{n:.1f}%"
    dec = lambda n: f"{n:.2f}"
    def section(anchor, title, content):
        return f'<section id="{anchor}"><h2>{title}</h2>{content}</section>'

    n = info["selected_articles"]
    periods = t["periods"]
    partition = periods[periods.comparison.eq("partition")].copy()
    per = partition.set_index("period")
    matched = periods[periods.comparison.eq("matched")].set_index("period")
    long = periods[periods.comparison.eq("entire lead-up")].set_index("period")
    p1, p2 = per.loc["Round 1"], per.loc["Round 2"]
    common = matched.loc["Round 1", "days"]
    full = info["all_kept_in_window"]
    filters = []
    if a.basis != "all":
        filters.append(BASIS[a.basis])
    if a.tier != "all":
        filters.append(a.tier + " tier")
    if a.media != "all":
        filters.append(a.media + " pages")
    if a.outlet:
        filters.append(", ".join(a.outlet))
    if a.exclude_live:
        filters.append("Live blogs excluded")
    if a.exclude_paywalled:
        filters.append("Flagged paywalls excluded")
    filtered = "This selection uses " + escape(", ".join(filters)) + ". " if filters else ""
    header = f"""<header><p class="date">1 September 2025 – 31 March 2026</p>
    <h1>AI coverage in the French municipal elections</h1>
    <p class="deck">How often the selected outlets published, which events appeared on peak days, and how the coverage described AI.</p>
    <div class="metrics"><div><strong>{n}</strong>publications</div><div><strong>{info['selected_stories']}</strong>distinct story clusters</div><div><strong>{info['active_outlets']}</strong>outlets represented</div></div>
    <p class="small">{filtered}The original pipeline kept {full:,} articles in the study period from {info['database_article_rows']:,} downloaded articles.</p></header>"""
    calendar_link = link("Interior Ministry election calendar", CALENDAR)
    timeline = f"""<p>From {short_day(p1['from'])} through the first ballot on 15 March, the selected outlets published
    <b>{p1.articles} articles in {p1.days} days</b> ({p1.articles_per_day:.2f} per day). From 16 March through the second ballot on 22 March,
    they published <b>{p2.articles} in {p2.days} days</b> ({p2.articles_per_day:.2f} per day).</p>"""
    timeline += image("coverage_timeline", f"Figure 1. Daily coverage across {n} selected articles. Gray bars show daily counts and the black line shows the seven-day trailing mean, including days with no publications. Dashed lines mark the ballots on 15 and 22 March 2026.")
    month = t["monthly"].copy()
    month["month_label"] = month.observed_from.dt.strftime("%b %Y")
    timeline += '<div class="months">' + "".join(f'<div><span>{r.month_label}</span><b>{r.articles}</b></div>' for r in month.itertuples()) + "</div>"
    if n:
        leading_months = month[month.articles.eq(month.articles.max())]
        if len(leading_months) == 1:
            lead = leading_months.iloc[0]
            timeline += f"<p>{lead.observed_from.strftime('%B %Y')} was the busiest month, with <b>{lead.articles} of {n} articles</b> ({100 * lead.articles / n:.1f}%).</p>"
    weeks = t["weekly"]
    high = weeks[weeks.articles.eq(weeks.articles.max())]
    if n:
        week_text = ", ".join(short_day(w.observed_from) + "–" + iso_day(w.observed_through) for w in high.itertuples())
        timeline += f"<p>The highest Monday–Sunday weekly count was <b>{int(high.articles.iloc[0])}</b> ({week_text}). The daily, weekly and monthly tables include all calendar days. The final week contains two observed days.</p>"
    timeline += "<h3>How the round windows affect the answer</h3>"
    timeline += (f"<p>The default windows start on the official campaign-opening dates and include the quiet day and polling day. "
                 f"The campaign itself closed at midnight at the start of 14 and 21 March. The remaining days form the before- and after-round periods. {calendar_link}.</p>")
    if pd.Timestamp(a.round1_start) != pd.Timestamp("2026-03-02"):
        timeline += f"<p>This run uses the custom round-one start of {iso_day(a.round1_start)}.</p>"
    timeline += image("round_rates", "Bar chart of publications per observed day in each election-round window.",
                      "Bar length measures articles per day. Each label gives the publication count and the calendar-day denominator.")
    timeline += html_table(partition, {"period":"Period", "from":"From", "through":"Through", "days":"Days", "articles":"Articles",
                                      "story_starts":"Story starts", "articles_per_day":"Articles / day"}, {"from":short_day, "through":short_day, "articles_per_day":dec})
    timeline += (f"<p>On equal footing, the {common} days ending on each ballot produced "
                 f"<b>{matched.loc['Round 1','articles']} versus {matched.loc['Round 2','articles']} articles</b> "
                 f"({matched.loc['Round 1','articles_per_day']:.2f} versus {matched.loc['Round 2','articles_per_day']:.2f} per day). "
                 f"If round one begins on 1 September, its {long.loc['Round 1','articles']} articles cover {long.loc['Round 1','days']} days, "
                 f"giving {long.loc['Round 1','articles_per_day']:.2f} per day against {p2.articles_per_day:.2f} in round two.</p>")
    if (p1.articles_per_day - p2.articles_per_day) * (long.loc["Round 1","articles_per_day"] - p2.articles_per_day) < 0:
        timeline += "<p><b>Including the quieter months before the campaign reverses which round has the higher daily rate.</b></p>"
    timeline += image("election_day_alignment", "Two publication series aligned to day zero, each series stopping at its own ballot.",
                      f"Day 0 is each round’s polling day. Shading marks the {common} calendar days shared on this relative scale. Each article belongs to one round window.")

    peaks = t["peaks"].sort_values(["articles", "day"], ascending=[False, True])
    peak_text = (f"<p>A peak equals or exceeds every count within three calendar days on either side and reaches the nearest-rank 90th percentile of positive days "
                 f"(minimum two). This run’s threshold is {info['peak_threshold']} articles. Tied peaks are retained.</p>")
    peak_text += html_table(peaks, {"day":"Peak date", "articles":"Articles", "outlets":"Outlets", "story_starts":"Story starts",
                                    "ai_term_articles":"AI terms", "influence_only_articles":"Influence only"}, {"day":iso_day})
    peak_text += "<h3>What appeared in coverage on three March dates</h3>"
    for event in t["event_checks"].itertuples():
        if event.articles == 0:
            continue
        peak_text += (f"<p><b>{short_day(event.day)} · {escape(event.event)}.</b> {escape(event.source_context)} "
                      f"The candidate and event terms appeared in the opening of {event.event_matching_articles} of {event.articles} selected publications "
                      f"({event.event_matching_stories} linked story clusters). {link(event.source_title, event.source_url)}.</p>")
    peak_text += ("<p class='small'>Checks use the title, standfirst and first 120 body words. The event table gives the search expressions and matching article IDs. "
                  "Timing and textual overlap support an association. Causal effects and audience reach would require additional evidence.</p>")
    sens = t["sensitivity"]
    peak_text += "<h3>How selection changes the peaks</h3>" + html_table(sens, {"subset_within_selection":"Within selected publications", "articles":"Articles",
                    "distinct_stories":"Distinct stories", "daily_max":"Daily max.", "max_dates":"Date(s) of maximum"})

    outlet_text = image("outlet_coverage", "Shortlisted publications per outlet, split by AI or influence-operation basis.",
                        "A reprint counts once for each outlet that published it. Outlet size, archive access and retrieval method can all affect these totals.")
    outlet_text += html_table(t["outlets"], {"outlet":"Outlet", "articles":"Articles", "share_of_selected_pct":"Corpus share", "distinct_stories":"Stories within outlet",
                    "central":"Central", "round1_articles":"R1", "round2_articles":"R2"}, {"share_of_selected_pct":pct})
    outlet_text += "<p class='small'>A story can appear in more than one outlet row. The outlet tables also give month, round rates, media type, access and acquisition counts. A share measures representation in this shortlist. Each outlet’s total election output would be needed to compare editorial attention.</p>"

    vocab = t["vocabulary"]
    sample = info["text_sample"]
    text_basis = {"ai":"AI terms", "influence":"influence-operation terms only", "selected":"the selected publication basis"}[a.text_basis]
    live = "Live blogs were eligible" if a.include_live_text and not a.exclude_live else "Live blogs were excluded"
    language = (f"<p>The text sample contains <b>{sample['stories']} story representatives</b> from {sample['eligible_articles']} eligible publications, using {escape(text_basis)}. "
                f"{live}. Repeated copies contribute one representative. {sample['with_context']} stories contained at least one matched passage.</p>")
    language += "<h3>Words and adjacent word pairs</h3><div class='cols'>"
    for unit, name in (("word", "Words"), ("bigram", "Word pairs")):
        view = vocab[vocab.scope.eq("full") & vocab.unit.eq(unit)].head(8)
        language += f"<div><h4>{name} in the full selected texts</h4>" + html_table(view, {"term":"Term", "occurrences":"Hits", "stories":"Stories"}) + "</div>"
    language += "</div><p>Accents are retained, French elisions are split and uppercase IA is counted as a whole token. Inflected forms remain distinct. The vocabulary table also gives passage-level frequencies and rates per 10,000 retained words or eligible adjacent pairs.</p>"
    language += "<h3>Terms used by the selection pipeline</h3>"
    term_table = t["matched_terms"]
    language += html_table(term_table.groupby("term_group", sort=False).head(3), {"term_group":"Dictionary", "term":"Pattern label", "articles":"Articles", "occurrences":"Recorded hits", "articles_in_title":"In title"})
    language += "<p class='small'>These counts use the selected publication sample and the original Matches table. Asterisks are pipeline wildcards. Inclusion rules favor these terms and overlapping patterns can count the same phrase.</p>"

    codes = t["frames"]
    modeling = ("<p>For interpretive measures, each story contributes paragraphs that contain a recorded AI-side pattern for that article. "
                "The dictionary includes influence terms. Articles with several subjects can still put unrelated material in the same paragraph.</p>")
    model = info["topic_model"]
    modeling += "<h3>Topics in the matched passages</h3>"
    if model["rank"]:
        modeling += (f"<p>Non-negative matrix factorization grouped the language of {model['modeled_stories']} stories into {model['rank']} components. "
                     f"Each row shows the eight features with the largest weights. A story is counted under its largest component.</p>")
        modeling += html_table(t["topics"], {"topic":"Topic", "top_features":"Highest-weight French features", "dominant_stories":"Stories",
                                             "seed_stability":"Agreement across starts"}, {"seed_stability":dec})
        modeling += (f"<p class='small'>TF–IDF uses words and adjacent pairs. Three seeded fits were compared. "
                     f"The selected fit’s relative reconstruction error was {model['relative_frobenius_error']:.3f}. "
                     "Agreement is the mean cosine similarity after aligning components with the two other fits. Topics may capture people and places as well as policy themes.</p>")
    else:
        modeling += f"<p>{escape(model['reason'])}</p>"
    modeling += "<h3>Semantic co-occurrence network</h3>"
    modeling += image("concept_network", "Network of the most frequent same-paragraph concept pairs across selected story representatives.",
                      "The diagram shows up to 14 edges by story count, with a minimum of three stories per edge. Node area increases with story reach and line width with same-paragraph co-occurrence.")
    modeling += html_table(t["network_edges"].head(5), {"concept_a":"Concept", "concept_b":"Linked concept", "stories_same_paragraph":"Stories with pair", "normalized_weight":"Normalized weight"}, {"normalized_weight":dec})
    modeling += "<p class='small'>Each story contributes at most one count per pair. Normalized weight divides shared-paragraph support by the geometric mean of the two concepts’ story counts.</p>"
    modeling += "<h3>Framing and sentiment cues</h3><div class='cols'><div><h4>Multi-label frame cues</h4>"
    modeling += html_table(codes, {"frame":"Frame", "stories":"Stories", "pct_of_stories_with_context":"Share"}, {"pct_of_stories_with_context":pct})
    modeling += "</div><div><h4>Balance of positive and negative cues</h4>"
    modeling += html_table(t["sentiment"], {"tone":"Lexical tone", "stories":"Stories", "pct_of_text_stories":"Share"}, {"pct_of_text_stories":pct}) + "</div></div>"
    nframe = t["story_coding"].frames.fillna("").ne("").sum()
    modeling += (f"<p>{nframe} of {sample['with_context']} stories with matched passages triggered at least one frame. A story can trigger several. "
                 "Sentiment compares positive and negative cue counts inside those passages, using a local French negation rule. "
                 "Reported speech, quotations and words describing harmful events can carry the score. Attributing a stance toward AI to an author or outlet requires manual coding.</p>")

    check = info["workbook_check"]
    audit = ""
    if check:
        audit = (f"<p>The independent export matched SQLite on all {check['rows']['Articles']} shortlist IDs and their checked metadata "
                 f"and all {check['rows']['Matches']:,} article–term rows, counts and location flags.</p>")
    methods = audit + (f"<ul><li><b>Observation.</b> {len(t['daily'])} calendar days. The script uses the first 10 characters of published_at and counts kept = 1. "
              "Daily zeros describe retrieval in this corpus. Sitemaps, URL keywords and subscription archives determine which items could enter it.</li>"
              "<li><b>Unit.</b> Story clusters connect same_text_as references transitively and merge identical nonempty content hashes. Each cluster starts on its earliest eligible calendar date. For text, the longest eligible extraction represents the cluster, with lowest article ID breaking ties. "
              "Unlinked accounts of the same event can form separate clusters.</li>"
              f"<li><b>Access.</b> The publication sample includes {info['live_blogs']} live blogs, {info['video']} video pages and {info['audio']} audio pages. "
              f"{info['paywall_flagged']} have a paywall flag and {info['paywall_unknown']} have unknown paywall status. Media summaries and truncated bodies offer different amounts of text.</li>"
              "<li><b>Interpretation.</b> The stored AI basis and central/mention tiers are decisions made by the selection pipeline. Corpus rates and lexical counts describe this selected collection. Keyword frames, tone scores and model components are exploratory measures. Story and article IDs support review against the local master.</li>"
              "<li><b>Reproduction.</b> The Python script runs offline on the local read-only database. Its command-line filters, sample sizes, model seeds and package versions are recorded in run.json. The tables directory contains aggregate CSVs and derived story codes. The figures directory contains PNG and SVG versions.</li></ul>")
    nav = '<nav aria-label="Report contents">' + "".join(f'<a href="#{i}">{n}</a>' for i,n in [
                ("timing","Timing"),("peaks","Peaks"),("outlets","Outlets"),("language","Language"),
                ("models","Topics and frames"),("methods","Methods")]) + "</nav>"
    sections = [section("timing","Publication timing",timeline), section("peaks","Coverage peaks and events",peak_text),
                section("outlets","Comparing outlets",outlet_text), section("language","Language of the coverage",language),
                section("models","Topics, networks and framing",modeling), section("methods","Data and methods",methods)]
    css = """
    :root{color-scheme:light;--ink:#172e36;--muted:#47616b;--green:#00675e;--line:#cfdcdb}
    *{box-sizing:border-box}body{margin:0;color:var(--ink);background:#f7f8f5;font:16px/1.53 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
    main{max-width:1060px;margin:0 auto;background:#fff;padding:44px clamp(18px,5vw,68px) 60px}
    header{border-top:5px solid var(--green);padding-top:18px}.date,h4{color:var(--green);font-weight:650}
    h1,h2,h3{line-height:1.13;letter-spacing:-.025em}h1,h2{font-family:Georgia,serif;font-weight:500}
    h1{font-size:clamp(36px,6.1vw,65px);margin:7px 0 15px;max-width:850px}h2{font-size:clamp(27px,4vw,36px);margin:0 0 16px}
    h3{margin:29px 0 10px;font-size:22px}h4{margin:8px 0;font-size:15px}.deck{font-size:19px;max-width:760px;color:var(--muted)}
    p{margin:12px 0 16px}.metrics,.months{display:flex;flex-wrap:wrap;gap:12px 40px}.metrics{margin:25px 0 14px;padding:14px 0;border-block:1px solid var(--line);color:var(--muted)}
    .metrics strong,.months b{display:block;color:var(--ink);font-variant-numeric:tabular-nums}.metrics strong{font-family:Georgia,serif;font-size:33px;font-weight:500;line-height:1.12}
    nav{display:flex;gap:7px 20px;flex-wrap:wrap;margin:15px 0 25px}a{color:var(--green);text-underline-offset:3px}
    section{border-top:1px solid var(--line);padding:26px 0 12px}.small,figcaption{font-size:14px;color:var(--muted)}
    figure{margin:19px 0 20px}figure img{display:block;width:100%;height:auto}figcaption{margin-top:5px}
    .months{justify-content:space-between;gap:12px;background:#eff5f3;padding:11px 16px}.months span{font-size:13px;color:var(--muted)}.months b{font-size:19px}
    .scroll{overflow-x:auto;margin:8px 0 16px}table{width:100%;border-collapse:collapse;line-height:1.4;font-size:14px;font-variant-numeric:tabular-nums}
    th,td{padding:7px 9px;border-bottom:1px solid #e1e9e9;text-align:left;vertical-align:top}th{background:#edf4f2;color:#23484a;font-size:13px}
    tr:nth-child(even) td{background:#fafbf9}.cols{display:grid;grid-template-columns:1fr 1fr;gap:18px}.cols>div{min-width:0}li{margin:9px 0}
    @media(max-width:720px){.cols{grid-template-columns:1fr}.metrics{gap:12px 22px}.metrics div{font-size:14px}th,td{padding:6px}.months{justify-content:flex-start}}
    @media print{body{background:white}main{padding:0;max-width:none}nav{display:none}figure,.months,tr{break-inside:avoid}h2,h3,h4{break-after:avoid}}
    """
    page = '<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
    page += '<title>AI coverage in the French municipal elections</title><style>' + css + '</style><body><main>'
    (dest / "report.html").write_text(page + header + nav + "".join(sections) + "</main></body></html>", encoding="utf-8")


def verify_totals(tables, articles, docs):
    n = len(articles)
    stories = articles.story_id.nunique()
    for key in ("daily", "weekly", "monthly"):
        frame = tables[key]
        if frame.articles.sum() != n or frame.story_starts.sum() != stories:
            raise RuntimeError(f"{key} totals failed to reconcile")
    partition = tables["periods"].query("comparison == 'partition'")
    if partition.days.sum() != len(tables["daily"]) or partition.articles.sum() != n:
        raise RuntimeError("The disjoint periods do not cover the calendar and publication sample")
    rounds = partition[partition.period.isin(["Round 1", "Round 2"])]
    aligned = tables["aligned"]
    if (aligned.day.duplicated().any() or aligned.articles.sum() != rounds.articles.sum()
            or not aligned.groupby("round").day_relative_to_ballot.max().eq(0).all()):
        raise RuntimeError("Day-zero alignment failed")
    if tables["outlets"].articles.sum() != n or tables["outlets_monthly"].articles.sum() != n:
        raise RuntimeError("Outlet counts failed to reconcile")
    if len({d.story_id for d in docs}) != len(docs) or tables["sentiment"].stories.sum() != len(docs):
        raise RuntimeError("Text story counts failed to reconcile")
    if tables["topics"].dominant_stories.sum() != len(tables["topic_assignments"]):
        raise RuntimeError("Topic counts failed to reconcile")


def analyze(a):
    source, matches, outlets, database_rows = read_database(a.db)
    workbook_check = check_workbook(a.xlsx.expanduser(), source, matches) if a.xlsx else None
    source["story_id"], unresolved = story_ids(source)
    articles = select_articles(source, a, outlets)
    t, threshold = time_tables(articles, a)
    t.update(outlet_and_sensitivity(articles, outlets, a))
    t["matched_terms"] = dictionary_matches(matches, articles)
    t["event_checks"] = event_checks(articles)
    docs, eligible = text_stories(articles, matches, a)
    t["vocabulary"], counts = vocabulary(docs)
    t.update(content_codes(docs))
    t["topics"], t["topic_assignments"], model = model_topics(docs, counts, a)
    mapping = articles[["article_id", "story_id", "day", "outlet", "ai_basis", "relevance_tier", "is_live_blog",
                        "media_type", "is_paywalled"]].copy()
    mapping["text_representative"] = mapping.article_id.isin(d.article_id for d in docs).astype(int)
    mapping["first_selected_copy"] = (~mapping.story_id.duplicated()).astype(int)
    t["story_membership"] = mapping
    verify_totals(t, articles, docs)
    info = {"input": a.db.name, "study_start": START.date().isoformat(), "study_end": END.date().isoformat(),
            "first_ballot": FIRST.date().isoformat(), "second_ballot": SECOND.date().isoformat(),
            "database_article_rows": database_rows, "all_kept": len(source),
            "all_kept_in_window": int(source.day.between(START, END).sum()),
            "selected_articles": len(articles), "selected_stories": articles.story_id.nunique(),
            "active_outlets": articles.outlet.nunique(), "live_blogs": int(articles.is_live_blog.eq(1).sum()),
            "video": int(articles.media_type.eq("video").sum()), "audio": int(articles.media_type.eq("audio").sum()),
            "paywall_flagged": int(articles.is_paywalled.eq(1).sum()), "paywall_unknown": int(articles.is_paywalled.isna().sum()),
            "links_outside_shortlist": unresolved, "peak_threshold": threshold, "workbook_check": workbook_check,
            "text_sample": {"eligible_articles": eligible, "stories": len(docs), "with_context": sum(bool(d.context) for d in docs),
                            "context_paragraphs": sum(len(d.context) for d in docs)},
            "topic_model": model, "options": {k:str(v) if isinstance(v, (Path, date)) else v for k,v in vars(a).items()
                                              if k not in ("db", "xlsx", "out")},
            "versions": {"python": sys.version.split()[0], "pandas": pd.__version__, "numpy": np.__version__,
                         "scipy": scipy.__version__, "matplotlib": matplotlib.__version__, "networkx": nx.__version__,
                         "sqlite": sqlite3.sqlite_version}}
    return t, info


def main():
    a = arguments()
    t, info = analyze(a)
    destination = a.out.expanduser().resolve()
    destination.parent.mkdir(exist_ok=True, parents=True)
    # Finish the analysis before publishing the replacement files of a rerun.
    with tempfile.TemporaryDirectory(prefix=".election-analysis-", dir=destination.parent) as tmp:
        staged = Path(tmp)
        (staged / "tables").mkdir()
        for name, frame in t.items():
            frame.to_csv(staged / "tables" / f"{name}.csv", index=False, encoding="utf-8-sig",
                         date_format="%Y-%m-%d", float_format="%.8g")
        charts(t, staged / "figures")
        report(t, info, a, staged)
        (staged / "run.json").write_text(json.dumps(info, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if destination.exists():
            # Only replace files with names produced in this run.
            if not destination.is_dir():
                raise ValueError(f"Output destination is a file: {destination}")
            for path in sorted(staged.rglob("*")):
                target = destination / path.relative_to(staged)
                if path.is_dir():
                    target.mkdir(exist_ok=True)
                else:
                    os.replace(path, target)
        else:
            staged.rename(destination)
    print(f"{info['selected_articles']} publications; {info['selected_stories']} distinct story clusters; "
          f"{info['text_sample']['stories']} text representatives.")
    print(f"Report: {destination / 'report.html'}")


if __name__ == "__main__":
    main()
