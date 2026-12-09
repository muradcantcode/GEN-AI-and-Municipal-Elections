"""
match.py — the "AI AND election" filter.

For every downloaded article it:
  1. looks for every term of config.yaml in the title, lead and body,
  2. decides whether group "ai" and group "election" are satisfied,
  3. marks the article as kept (in the corpus) or not,
  4. stores every term found (with count, location and a snippet).

This step only reads the database — it never downloads anything — so you can
change the term lists and re-run it as often as you like:
    python run.py match
"""
import collections
import math
import re

import db
from terms import (compile_exclusions, find_all, load_terms, mask_exclusions,
                   normalize, prepare_original, snippet)


def paragraph_key(paragraph):
    """Normalised form of a paragraph, used to spot clutter repeated across articles."""
    return " ".join(normalize(paragraph).lower().split())


def match_article(title, lead, body, terms, exclusions, min_weak_distinct=2, snippet_chars=120,
                  boilerplate=frozenset(), require_proximity=True):
    """Pure function (no database): analyse one article. Returns a dict.

    This is the heart of the method — read it to know exactly what "matches" means.

    An article is KEPT when ALL of these are true:
      1. group "ai" is satisfied:       1 strong AI term, or N different weak ones
      2. group "election" is satisfied: 1 strong election term, or N different weak ones
         (N per group = `min_weak_distinct`, e.g. {ai: 2, election: 3}).
         Terms marked `record_only` are listed in the results but never count here.
      3. proximity (if require_proximity): an AI term and an election term appear in
         the SAME PARAGRAPH, or BOTH appear in the title/lead. This removes articles
         where AI is only mentioned in passing, far from anything about the election.
    (The date-range condition is applied in run_match.)

    `boilerplate` = paragraphs found word-for-word in many articles of the same outlet
    (news tickers, "read also" teasers...). They are ignored, because they are not part
    of the article itself.
    """
    if body and boilerplate:
        body = "\n".join(p for p in body.split("\n") if paragraph_key(p) not in boilerplate)
    fields = {"title": title or "", "lead": lead or "", "body": body or ""}
    norm = {k: mask_exclusions(normalize(v), exclusions) for k, v in fields.items()}
    orig = {k: prepare_original(v) for k, v in fields.items()}

    found = []            # one entry per term that appears at least once
    for t in terms:
        hits = {k: find_all(t, norm[k]) for k in fields}
        total = sum(len(h) for h in hits.values())
        if total == 0:
            continue
        # snippet from the first field where the term appears
        snip = ""
        for k in ("title", "lead", "body"):
            if hits[k]:
                s, e = hits[k][0]
                snip = snippet(orig[k], s, e, snippet_chars)
                break
        found.append({
            "term": t, "count": total,
            "in_title": int(bool(hits["title"])),
            "in_lead": int(bool(hits["lead"])),
            "in_body": int(bool(hits["body"])),
            "snippet": snip,
        })

    body_paragraphs = norm["body"].split("\n")

    def decide(found):
        """Rules 1-3 for one list of found terms. Returns the pieces of the decision."""
        def group_ok(group):
            counting = [f for f in found if f["term"].group == group and not f["term"].record_only]
            strong = [f for f in counting if not f["term"].weak]
            weak = {f["term"].term for f in counting if f["term"].weak}
            need = min_weak_distinct.get(group, 2) if isinstance(min_weak_distinct, dict) else min_weak_distinct
            return bool(strong) or len(weak) >= need

        # Proximity: paragraphs of the body containing at least one term of each group.
        ai_terms = [f["term"] for f in found if f["term"].group == "ai" and not f["term"].record_only]
        el_terms = [f["term"] for f in found if f["term"].group == "election" and not f["term"].record_only]
        paragraphs_both = 0
        for para in body_paragraphs:
            if any(t.compiled.search(para) for t in ai_terms) and any(t.compiled.search(para) for t in el_terms):
                paragraphs_both += 1
        in_head = lambda g: any(f["in_title"] or f["in_lead"] for f in found
                                if f["term"].group == g and not f["term"].record_only)
        ai_in_head = in_head("ai")
        proximity_ok = paragraphs_both >= 1 or (ai_in_head and in_head("election"))
        ok = group_ok("ai") and group_ok("election") and (proximity_ok or not require_proximity)
        return group_ok("ai"), group_ok("election"), paragraphs_both, ai_in_head, proximity_ok, ok

    ai_ok, election_ok, paragraphs_both, ai_in_head, proximity_ok, kept = decide(found)

    # ai_basis: would the article ALSO be kept without the influence-operation terms
    # (config.yaml: `family: influence` — désinformation, ingérence, Viginum...)?
    # If not, it is labelled "influence-operation terms only": it is about foreign
    # interference / disinformation, which may or may not involve AI.
    if kept:
        core = [f for f in found if not (f["term"].group == "ai" and f["term"].family == "influence")]
        ai_basis = "AI terms" if decide(core)[-1] else "influence-operation terms only"
    else:
        ai_basis = None

    # Tier, to help you read/code: "central" = AI in the title/lead (and the article
    # passes the proximity rule) or 2+ paragraphs mixing AI and the election;
    # "mention" = only one such paragraph.
    tier = "central" if ((ai_in_head and proximity_ok) or paragraphs_both >= 2) else "mention"

    # Relevance score — ONLY for sorting/prioritising reading. It does not decide inclusion.
    #   +5 if an AI term is in the title, +5 if an election term is in the title,
    #   +2 per paragraph mentioning both, + up to 3 points for how often terms occur.
    ai_count = sum(f["count"] for f in found if f["term"].group == "ai")
    el_count = sum(f["count"] for f in found if f["term"].group == "election")
    score = (
        5 * any(f["in_title"] for f in found if f["term"].group == "ai")
        + 5 * any(f["in_title"] for f in found if f["term"].group == "election")
        + 2 * paragraphs_both
        + 1.5 * math.log1p(min(ai_count, 20)) / math.log1p(20)
        + 1.5 * math.log1p(min(el_count, 20)) / math.log1p(20)
    )

    return {
        "found": found,
        "ai_ok": ai_ok,
        "election_ok": election_ok,
        "proximity_ok": proximity_ok,
        "kept": kept,
        "tier": tier if kept else None,
        "ai_basis": ai_basis,
        "paragraphs_both": paragraphs_both,
        "relevance_score": round(score, 2),
    }


# Live blogs ("EN DIRECT", "LIVE") are long pages of many short news items, so they
# mention everything. They are flagged (column is_live_blog) so you can filter them in
# Excel, but NOT removed: some of their items are genuinely relevant.
LIVE_TITLE = re.compile(r"^\s*(EN DIRECT|DIRECT|LIVE)\b", re.IGNORECASE)
LIVE_TEXT = re.compile(r"(ce direct est termin|ce live est termin|merci (de l'avoir|d'avoir) suivi)", re.IGNORECASE)
LIVE_MIN_WORDS = 5000     # longer pages are almost always live blogs or compilations


def is_live_blog(title, url, body=None, word_count=None):
    url = url or ""
    return int(bool(LIVE_TITLE.search(title or "")) or "/live/" in url or "/direct-" in url
               or bool(LIVE_TEXT.search((body or "").replace("\u2019", "'")))
               or (word_count or 0) >= LIVE_MIN_WORDS)


def find_boilerplate(conn, min_articles):
    """Paragraphs (40+ characters) that appear in at least `min_articles` different
    articles of the same outlet: tickers, teasers, newsletter boxes, legal notices..."""
    counts = collections.Counter()
    for r in conn.execute("SELECT source_id, body_text FROM articles WHERE body_text IS NOT NULL"):
        keys = {paragraph_key(p) for p in r["body_text"].split("\n") if len(p) >= 40}
        counts.update((r["source_id"], k) for k in keys)
    per_source = collections.defaultdict(set)
    for (src, k), n in counts.items():
        if n >= min_articles:
            per_source[src].add(k)
    return per_source


def _six_word_sequences(text):
    words = re.findall(r"\w+", (text or "").lower())
    return {tuple(words[i:i + 6]) for i in range(len(words) - 5)}


def mark_same_text(conn, min_share=0.5):
    """Kept articles that are (mostly) the same text: an AFP dispatch republished by
    Le Figaro or L'Union, an article updated under a new address... Two articles are
    "the same text" when at least `min_share` (50%) of the 6-word sequences of the shorter
    one are also in the other. Fills articles.same_text_as with e.g. "AFP #812; Le Figaro #77".
    Nothing is removed: use the column to count stories rather than articles if you wish."""
    conn.execute("UPDATE articles SET same_text_as=NULL")
    rows = conn.execute("""SELECT a.id, s.name, a.body_text FROM articles a JOIN sources s ON s.id=a.source_id
                           WHERE a.kept=1""").fetchall()
    seqs = {r["id"]: _six_word_sequences(r["body_text"]) for r in rows}
    links = collections.defaultdict(list)
    for i, a in enumerate(rows):
        for b in rows[i + 1:]:
            sa, sb = seqs[a["id"]], seqs[b["id"]]
            if sa and sb and len(sa & sb) / min(len(sa), len(sb)) >= min_share:
                links[a["id"]].append(f"{b['name']} #{b['id']}")
                links[b["id"]].append(f"{a['name']} #{a['id']}")
    for aid, others in links.items():
        conn.execute("UPDATE articles SET same_text_as=? WHERE id=?", ("; ".join(others), aid))
    return len(links)


def run_match(conn, settings):
    cfg = settings.matching
    terms = load_terms(cfg)
    exclusions = compile_exclusions(cfg)
    run_id = db.start_run(conn, settings, "match", {"n_terms": len(terms)})

    # Rebuild the terms table from config.yaml (the term list may have changed).
    conn.execute("DELETE FROM article_terms")
    conn.execute("DELETE FROM terms")
    term_ids = {}
    for t in terms:
        cur = conn.execute(
            """INSERT INTO terms(term, term_group, weak, case_sensitive, lang, regex, term_list_version)
               VALUES (?,?,?,?,?,?,?)""",
            (t.term, t.group, int(t.weak), int(t.case_sensitive), t.lang, t.regex, settings.term_list_version),
        )
        term_ids[(t.term, t.group)] = cur.lastrowid

    min_bp = int(cfg.get("boilerplate_min_articles", 5))
    boilerplate = find_boilerplate(conn, min_bp) if min_bp > 0 else {}
    n_bp = sum(len(v) for v in boilerplate.values())
    print(f"  {n_bp} repeated paragraphs (tickers, teasers...) will be ignored")
    require_proximity = bool(cfg.get("require_proximity", True))

    rows = conn.execute("SELECT id, source_id, url, title, subtitle, body_text, word_count, in_date_range FROM articles").fetchall()
    n_kept = 0
    for i, r in enumerate(rows, 1):
        res = match_article(r["title"], r["subtitle"], r["body_text"], terms, exclusions,
                            cfg.get("min_weak_distinct", 2), cfg.get("snippet_chars", 120),
                            boilerplate.get(r["source_id"], frozenset()), require_proximity)
        kept = int(res["kept"] and bool(r["in_date_range"]))
        n_kept += kept
        conn.execute(
            """UPDATE articles SET ai_ok=?, election_ok=?, kept=?, relevance_score=?,
               paragraphs_both=?, relevance_tier=?, ai_basis=?, is_live_blog=?, matched_at=? WHERE id=?""",
            (int(res["ai_ok"]), int(res["election_ok"]), kept, res["relevance_score"],
             res["paragraphs_both"], res["tier"] if kept else None, res["ai_basis"] if kept else None,
             is_live_blog(r["title"], r["url"], r["body_text"], r["word_count"]), db.now(), r["id"]),
        )
        for f in res["found"]:
            conn.execute(
                """INSERT INTO article_terms(article_id, term_id, count, in_title, in_lead, in_body, snippet)
                   VALUES (?,?,?,?,?,?,?)""",
                (r["id"], term_ids[(f["term"].term, f["term"].group)], f["count"],
                 f["in_title"], f["in_lead"], f["in_body"], f["snippet"]),
            )
        if i % 1000 == 0:
            conn.commit()
            print(f"  matched {i}/{len(rows)} articles…")

    n_reprints = mark_same_text(conn)
    # refresh the full-text search index
    conn.execute("INSERT INTO articles_fts(articles_fts) VALUES('rebuild')")
    conn.commit()
    if n_reprints:
        print(f"  {n_reprints} kept articles share most of their text with another kept article "
              f"(e.g. the same AFP dispatch in two outlets): see the same_text_as column")
    summary = {"articles_analysed": len(rows), "articles_kept": n_kept, "same_text_articles": n_reprints,
               "boilerplate_paragraphs_ignored": n_bp, "require_proximity": require_proximity}
    db.finish_run(conn, run_id, summary)
    print(f"Match done: {n_kept} of {len(rows)} articles are in the corpus (AI AND election, in date range).")
    return summary
