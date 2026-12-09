"""
import_europresse.py — brings Europresse exports into the database.

WHAT YOU EXPORT FROM EUROPRESSE (put both in one folder, e.g. europresse/):
  * the RIS file  (citation export)   -> metadata: title, author, source, date, document ID
  * the PDF file  (print of the texts) -> the FULL TEXT of every article
  The two are joined by the Europresse document ID (news·20260310·LI·…), printed at the
  end of every article in the PDF and contained in every RIS link.

WHAT THIS STEP DOES
  1. Reads the PDF line by line with its layout (font size, bold, position) to rebuild
     each article: title, author, lead ("chapô"), body paragraphs. Page headers/footers,
     illustration captions and copyright notices are left out.
  2. Merges print/web duplicates (the same article in "Le Monde" and "Le Monde (site web)"):
     the web version is kept, the print ID is recorded too.
  3. Matches each article to the web addresses found by `discover` (same outlet, date
     ±3 days, headline words vs. address words).
       - matched: the article is stored on that address. If the address had no text yet,
         or only a paywall-truncated Internet Archive copy, the Europresse text is used
         (downloaded_via = europresse). If a complete web copy already exists, it is kept
         and only the Europresse ID is recorded.
       - not matched (print-only articles, or addresses missing from the sitemaps): added
         as a new article with the address "europresse:<document ID>".
  4. Prints a report: how many read, merged, matched, added, and a word-count check
     (each article's text vs. the word count printed in its Europresse header).
  Then run `python run.py match` and `python run.py export`: the SAME inclusion rules as
  for every other outlet are applied.

Usage:
    python run.py import-europresse --folder europresse
"""
import collections
import datetime as dt
import hashlib
import logging
import re
import urllib.parse
from pathlib import Path

import db
from discover import date_from_text, parse_date
from fetch import store_fields
from terms import normalize

logging.getLogger("pdfminer").setLevel(logging.ERROR)     # silence harmless font warnings

DOC_ID = re.compile(r"^news·\d{8}·[A-Z0-9]+·\S+$")
MONTHS = {m: i for i, m in enumerate(["janvier", "fevrier", "mars", "avril", "mai", "juin", "juillet",
                                       "aout", "septembre", "octobre", "novembre", "decembre"], 1)}
DATE_LINE = re.compile(
    r"^(?:(?P<section>.+?),\s*)?(?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)?\s*"
    r"(?P<d>\d{1,2})(?:er)?\s+(?P<m>[a-z]+)\s+(?P<y>\d{4})(?:\s*-\s*(?P<time>\d{2}:\d{2}(?::\d{2})?))?"
    r"\s+(?P<words>\d+)\s+mots(?:,\s*p\.\s*(?P<pages>[\d,\s]+))?", re.IGNORECASE)
END_MARKERS = ("cet article est paru dans", "illustration(s)", "©", "le present document est protege",
               "note(s) :")
STOPWORDS = set("""le la les de des du un une et a au aux en l d qu que qui quoi pour par sur sous dans
est sont ce cet cette ces se sa son ses il ils elle elles on ne pas plus ou y leur leurs avec sans
mais donc car comme tout tous apres avant entre vers chez""".split())


# --------------------------------------------------------------------------- RIS
def parse_ris(text):
    """RIS citation file -> {document ID: metadata dict}."""
    records, cur, last = [], {}, None
    for line in text.splitlines():
        m = re.match(r"^([A-Z][A-Z0-9])  -\s?(.*)$", line)
        if m:
            tag, val = m.groups()
            if tag == "ER":
                records.append(cur)
                cur, last = {}, None
            else:
                cur.setdefault(tag, []).append(val.strip())
                last = tag
        elif last and line.strip():
            cur[last][-1] += " " + line.strip()
    out = {}
    for r in records:
        link = (r.get("UR") or [""])[0]
        if "/Link/" not in link:
            continue
        doc_id = urllib.parse.unquote(link.split("/Link/", 1)[1].split("/", 1)[-1]).strip()
        d = (r.get("DA") or r.get("OP") or [""])[0]
        m = re.match(r"(\d{2})/(\d{2})/(\d{4})", d)
        out[doc_id] = {
            "doc_id": doc_id,
            "title": (r.get("TI") or r.get("T1") or [""])[0],
            "author": "; ".join(a for a in r.get("AU", []) if a) or None,
            "source": (r.get("JF") or [""])[0],
            "date": dt.date(int(m.group(3)), int(m.group(2)), int(m.group(1))) if m else None,
            "language": (r.get("LA") or [""])[0],
            "europresse_link": link,
        }
    return out


# --------------------------------------------------------------------------- PDF
def pdf_lines(path):
    """Every text line of the PDF with page, position and font (browser header/footer removed)."""
    import pdfplumber
    out = []
    with pdfplumber.open(path) as pdf:
        for pn, page in enumerate(pdf.pages):
            for ln in page.extract_text_lines(return_chars=True, strip=True):
                if ln["top"] < 30 or ln["bottom"] > page.height - 25:
                    continue
                chars = [c for c in ln["chars"] if c["text"].strip()]
                if not chars:
                    continue
                out.append({
                    "page": pn, "top": ln["top"], "x1": ln["x1"], "text": ln["text"],
                    "size": round(max(c["size"] for c in chars), 1),
                    "bold": sum("Bold" in c["fontname"] for c in chars) > len(chars) / 2,
                })
    return out


def split_articles(lines):
    """Cut the line list at each document ID -> [(doc_id, lines of that article)]."""
    arts, cur = [], []
    for ln in lines:
        compact = ln["text"].replace(" ", "")
        if DOC_ID.match(compact):
            arts.append((compact, cur))
            cur = []
        else:
            cur.append(ln)
    return arts


def _paragraphs(body_lines):
    """Join lines into paragraphs: a bigger vertical gap than usual, or a short last line
    before a page break, ends a paragraph."""
    if not body_lines:
        return []
    gaps = [b["top"] - a["top"] for a, b in zip(body_lines, body_lines[1:])
            if a["page"] == b["page"] and b["top"] > a["top"]]
    # normal line spacing = the small gaps (paragraph breaks are the big ones)
    normal = sorted(gaps)[len(gaps) // 4] if gaps else 13.5
    right = sorted(l["x1"] for l in body_lines)[int(len(body_lines) * 0.9)]
    paras, cur = [], [body_lines[0]]
    for a, b in zip(body_lines, body_lines[1:]):
        if a["page"] == b["page"]:
            new_para = (b["top"] - a["top"]) > normal * 1.35
        else:
            new_para = a["x1"] < right - 25            # last line of the page was short
        if new_para:
            paras.append(cur)
            cur = []
        cur.append(b)
    paras.append(cur)
    return [{"text": " ".join(l["text"] for l in p), "bold": all(l["bold"] for l in p)} for p in paras]


def build_article(doc_id, lines, ris=None):
    """Turn the lines of one article into fields (title, author, lead, body...)."""
    ris = ris or {}
    if not lines:
        return None
    source = lines[0]["text"]
    date_i = next((i for i, l in enumerate(lines[:8]) if DATE_LINE.search(normalize(l["text"]))), None)
    dm = DATE_LINE.search(normalize(lines[date_i]["text"])) if date_i is not None else None

    # The article ends at the first end marker ("Cet article est paru dans", "Illustration(s)", "©"...).
    # Text sizes in Europresse prints: title (largest, bold) > body > lead/author/captions.
    # So the body size is the largest size below the title's (more reliable than "the most
    # common size", which fails for short articles, or "the last line", which can be a caption).
    start = date_i + 1 if date_i is not None else 1
    end = next((i for i in range(start, len(lines))
                if normalize(lines[i]["text"]).lower().startswith(END_MARKERS)), len(lines))
    region = lines[start:end] or lines[start:]
    if not region:
        return None
    title_size = max(l["size"] for l in region)
    smaller = [l["size"] for l in region if l["size"] < title_size - 0.3]
    body_size = max(smaller) if smaller else title_size

    header, body, i = [], [], 0
    seen_title = False
    while i < len(region):                     # header: everything up to the first body line after the title
        l = region[i]
        if l["size"] == title_size and l["bold"] and title_size > body_size:
            seen_title = True
        elif seen_title and abs(l["size"] - body_size) < 0.3:
            break
        header.append(l)
        i += 1
    for l in region[i:]:                       # body: the body-size lines before the end marker
        if abs(l["size"] - body_size) < 0.3:
            body.append(l)

    also_in = next((l["text"] for l in header if l["text"].startswith("Aussi paru dans")), None)
    title_lines = [l["text"] for l in header if l["size"] == title_size and l["bold"]]
    author_norm = normalize(ris.get("author") or "").lower()
    lead, authors, kickers = [], [], []
    after_title = False
    for l in header:
        t = l["text"]
        if l["size"] == title_size and l["bold"]:
            after_title = True
            continue
        if t.startswith("Aussi paru dans") or l["size"] < body_size - 1.2:      # small metadata lines
            continue
        tn = normalize(t).lower()
        if not after_title:
            kickers.append(t)
        elif author_norm and (tn in author_norm or author_norm in tn):
            authors.append(t)
        elif l["bold"] or len(t.split()) >= 6:
            lead.append(t)
        else:
            authors.append(t)

    paras = _paragraphs(body)
    if not lead and paras and paras[0]["bold"] and len(paras) > 1:      # Le Monde web: lead in bold at the top
        lead = [paras.pop(0)["text"]]
    lead_text = " ".join(lead).strip()
    body_text = "\n".join(p["text"] for p in paras)
    words_declared = int(dm.group("words")) if dm else None
    section = (dm.group("section") if dm and dm.group("section") else None) or (kickers[0] if kickers else None)
    date = ris.get("date")
    if date is None and dm:
        date = dt.date(int(dm.group("y")), MONTHS.get(dm.group("m").lower(), 1), int(dm.group("d")))
    when = date.isoformat() if date else None
    if when and dm and dm.group("time"):
        when += "T" + dm.group("time")
    return {
        "doc_id": doc_id,
        "source": ris.get("source") or source,
        "edition": "web" if "site web" in (ris.get("source") or source).lower() else "print",
        "date": date,
        "also_in": also_in,
        "title": ris.get("title") or " ".join(title_lines),
        "author": ris.get("author") or (" ".join(authors) or None),
        "lead": lead_text,
        "body": body_text,
        "section": section,
        "pages": dm.group("pages").strip() if dm and dm.group("pages") else None,
        "words_declared": words_declared,
        "words_found": len((lead_text + " " + body_text).split()),
        "published_at": when,
    }


# --------------------------------------------------------------------------- PDF, format 2
# Europresse's own "Documents sauvegardés" PDF export (cover page, table of contents,
# then one article per page block: logo + metadata table + document ID at the TOP,
# big title, text in 3 justified columns, large first letter, hyphenated line ends).
# Detected automatically; the browser print of the reading view (format 1) is above.

def is_saved_documents_pdf(path):
    import pdfplumber
    with pdfplumber.open(path) as pdf:
        text = " ".join((pg.extract_text() or "") for pg in pdf.pages[:3])
    return "Documents sauvegard" in text and "Sommaire" in text


def _line_text(chars, space_gap=1.2):
    """Letters of one line -> text. Justified text has no space characters: a gap
    wider than `space_gap` points between two letters is a space."""
    out, prev = [], None
    for c in sorted(chars, key=lambda c: c["x0"]):
        if prev is not None and c["text"] != " " and prev["text"] != " " and c["x0"] - prev["x1"] > space_gap:
            out.append(" ")
        out.append(c["text"])
        prev = c
    return re.sub(r"\s+", " ", "".join(out)).strip()


def _join_lines(lines):
    """Join the lines of a paragraph, repairing words split at a line end
    ("tru-" + "quer" -> "truquer"; "Saint-" + "Etienne" -> "Saint-Etienne")."""
    text = ""
    for t in lines:
        if not text:
            text = t
        elif text.endswith("-") and t[:1].islower():
            text = text[:-1] + t
        elif text.endswith("-"):
            text = text + t
        else:
            text = text + " " + t
    return text


def parse_saved_documents_pdf(path, ris):
    import pdfplumber
    docs, cur = [], None
    with pdfplumber.open(path) as pdf:
        for page in pdf.pages:
            chars = page.chars
            # page header ("Documents sauvegardés") and footer ("Ce document est réservé…")
            foot = [c["top"] for c in chars if c["text"] == "C" and c["size"] < 7.5 and c["top"] > page.height * 0.85]
            footer_top = (min(foot) - 3) if foot else page.height - 45
            header_bottom = 42.0
            text_top = " ".join(_line_text([c for c in chars if abs(c["top"] - t) < 1])
                                for t in sorted({round(c["top"]) for c in chars if c["top"] < 180}))
            starts = "Nom de la source" in text_top
            if starts:
                ids = re.findall(r"news·\d{8}·[A-Z0-9]+·\S+", _line_text([c for c in chars if c["size"] < 6 and c["top"] < 200], 0.6))
                # title = bold 15-30 pt (the large first letter of the text is bigger and is not title)
                title_chars = [c for c in chars if 15 <= c["size"] <= 30 and c["top"] < 320]
                title_bottom = max((c["bottom"] for c in title_chars), default=200)
                # date and "SOURCE • 713 mots" are in the header's right-hand block
                right = [c for c in chars if c["x0"] > page.width * 0.53 and c["top"] < (min((c["top"] for c in title_chars), default=200))]
                header_txt = " ".join(_line_text([c for c in right if abs(c["top"] - t) < 1])
                                      for t in sorted({round(c["top"]) for c in right}))
                m = re.search(r"(\d[\d\s]*)\s*mots", header_txt)
                cur = {"doc_id": ids[0].replace(" ", "") if ids else None, "words_declared": int(m.group(1).replace(" ", "")) if m else None,
                       "title_pdf": _line_text(title_chars), "lines": [], "drop": None}
                docs.append(cur)
                body_top = title_bottom + 2
            elif cur is None:
                continue                                       # cover page, table of contents
            else:
                body_top = header_bottom
            body = [c for c in chars if body_top < c["top"] < footer_top and 8.5 <= c["size"] <= 12.5]
            drop = [c for c in chars if body_top < c["top"] < footer_top and c["size"] > 25 and c["text"].strip()]
            if starts and drop:
                cur["drop"] = drop[0]["text"]
            # lines, split into column segments (a gap > 12 pt is a gutter)
            by_line = collections.defaultdict(list)
            for c in body:
                by_line[round(c["top"])].append(c)
            segs = []
            for top, cs in by_line.items():
                cs.sort(key=lambda c: c["x0"])
                group = [cs[0]]
                for a, b in zip(cs, cs[1:]):
                    if b["x0"] - a["x1"] > 12:
                        segs.append((top, group)); group = []
                    group.append(b)
                segs.append((top, group))
            col_starts = []
            for x in sorted(g[0]["x0"] for _, g in segs):
                if not col_starts or x - col_starts[-1] > 60:
                    col_starts.append(x)
            col_of = lambda x: max(i for i, c0 in enumerate(col_starts) if x >= c0 - 30) if col_starts else 0
            cols = collections.defaultdict(list)
            for top, g in segs:
                cols[col_of(g[0]["x0"])].append({"top": top, "x0": g[0]["x0"], "x1": g[-1]["x1"], "text": _line_text(g)})
            for ci in sorted(cols):
                cur["lines"].extend(sorted(cols[ci], key=lambda l: l["top"]) + [{"col_break": True}])
    out = []
    for d in docs:
        if not d["doc_id"]:
            continue
        lines = [l for l in d["lines"] if not l.get("col_break")]
        if not lines:
            continue
        gaps = [b["top"] - a["top"] for a, b in zip(lines, lines[1:]) if b["top"] > a["top"]]
        normal = sorted(gaps)[len(gaps) // 4] if gaps else 14.5
        widths = sorted(l["x1"] - l["x0"] for l in lines)
        full = widths[int(len(widths) * 0.75)]                 # width of a full justified line
        paras, cur_p, prev, after_break = [], [], None, False
        for l in d["lines"]:
            if l.get("col_break"):
                after_break = True
                continue
            if prev is None:
                new = False
            elif after_break:      # new column/page: continue the paragraph unless the last line was short
                new = (prev["x1"] - prev["x0"]) < full * 0.85 and not prev["text"].endswith("-")
            else:
                new = (l["top"] - prev["top"]) > normal * 1.35
            if new and cur_p:
                paras.append(cur_p)
                cur_p = []
            cur_p.append(l["text"])
            prev, after_break = l, False
        if cur_p:
            paras.append(cur_p)
        texts = [_join_lines(p) for p in paras]
        if d["drop"] and texts:
            texts[0] = d["drop"] + texts[0]
        r = ris.get(d["doc_id"], {})
        body = "\n".join(t for t in texts if t)
        date = r.get("date")
        out.append({
            "doc_id": d["doc_id"], "source": r.get("source") or "", "edition": "web" if "site web" in (r.get("source") or "").lower() else "print",
            "date": date, "also_in": None, "title": r.get("title") or d["title_pdf"], "author": r.get("author"),
            "lead": "", "body": body, "section": None, "pages": None,
            "words_declared": d["words_declared"], "words_found": len(body.split()),
            "published_at": date.isoformat() if date else None,
        })
    return out


# --------------------------------------------------------------------------- matching
def _tokens(text):
    """Content words of a headline or web address, accents removed; glued elisions
    ("lorigine" = "l'origine") are added so both spellings match."""
    words = re.findall(r"[a-z0-9]+", normalize(text).lower())
    out = {w for w in words if len(w) > 2 and w not in STOPWORDS}
    for a, b in zip(words, words[1:]):
        if a in ("l", "d", "qu", "s", "n", "j") and len(b) > 2:
            out.add(a + b)
    return out


def slug_tokens(url):
    path = urllib.parse.unquote(urllib.parse.urlparse(url).path).rstrip("/")
    last = path.split("/")[-1]
    last = re.sub(r"(_\d+)+\.html?$", "", last)               # Le Monde: _6667519_823448.html
    last = re.sub(r"-\d{8}_[A-Z0-9]+$", "", last)            # Libération: -20260320_EFZMFC...
    return _tokens(last.replace("-", " "))


def match_score(title, url):
    st, tt = slug_tokens(url), _tokens(title)
    shared = st & tt
    if len(shared) < 3 or not st:
        return 0.0
    return len(shared) / len(st)


def web_key_from_doc(doc_id):
    """Europresse IDs of WEB articles contain the outlet's own article ID:
       Le Monde (site web):  news·…·LMF·edd×cmofr×c20250919×c6641861823448 -> "6641861823448"
       Libération (site web): news·…·LIF·0ubwigpxvrre2lab6gnssdvywai     -> "UBWIGPXVRRE2LAB6GNSSDVYWAI" """
    parts = doc_id.split("·")
    if len(parts) < 4:
        return None
    code, key = parts[2], parts[3]
    if code == "LMF":
        m = re.search(r"c(\d{10,})$", key)
        return ("Le Monde", m.group(1)) if m else None
    if code == "LIF" and len(key) == 27 and key.startswith("0"):
        return ("Libération", key[1:].upper())
    return None


def web_key_from_url(url):
    m = re.search(r"lemonde\.fr/.+_(\d+)_(\d+)\.html?$", url)
    if m:
        return ("Le Monde", m.group(1) + m.group(2))
    m = re.search(r"liberation\.fr/.+_([A-Z0-9]{26})/?$", url)
    if m:
        return ("Libération", m.group(1))
    return None


def text_overlap(web_body, europresse_body, n=6):
    """Share of the web copy's 6-word sequences (from its first 200 words) that also appear
    in the Europresse text. Used to recognise a print article whose web version has another
    headline. Sequences, not single words: two different articles quoting the same speech
    share many words but few long identical passages."""
    w = re.findall(r"\w+", (web_body or "").lower())[:200]
    e = re.findall(r"\w+", (europresse_body or "").lower())
    web_grams = {tuple(w[i:i + n]) for i in range(len(w) - n + 1)}
    if len(web_grams) < 10:
        return 0.0
    ep_grams = {tuple(e[i:i + n]) for i in range(len(e) - n + 1)}
    return len(web_grams & ep_grams) / len(web_grams)


def _remove_europresse_only_rows(conn, doc_ids):
    """An article first added as 'europresse:<id>' has now been matched to its web address:
    remove the stand-alone copy so it is not counted twice."""
    for i in doc_ids:
        r = conn.execute("SELECT id FROM urls WHERE url=?", ("europresse:" + i,)).fetchone()
        if r:
            conn.execute("DELETE FROM article_terms WHERE article_id IN (SELECT id FROM articles WHERE url_id=?)", (r["id"],))
            conn.execute("DELETE FROM articles WHERE url_id=?", (r["id"],))
            conn.execute("DELETE FROM query_hits WHERE url_id=?", (r["id"],))
            conn.execute("DELETE FROM urls WHERE id=?", (r["id"],))


def is_duplicate(a, b):
    """Same article in print and web? Same outlet, dates within 3 days, and same headline
    or mostly the same text."""
    if a["outlet"] != b["outlet"] or not a["date"] or not b["date"] or abs((a["date"] - b["date"]).days) > 3:
        return False
    ta, tb = _tokens(a["title"]), _tokens(b["title"])
    if ta and tb and len(ta & tb) / min(len(ta), len(tb)) >= 0.8:
        return True
    wa, wb = set(a["body"].lower().split()), set(b["body"].lower().split())
    return bool(wa and wb) and len(wa & wb) / len(wa | wb) >= 0.6


# --------------------------------------------------------------------------- import
def outlet_for_source(settings, source):
    """Which outlet a Europresse source belongs to: its name, or one of its
    `europresse_names` in config.yaml (e.g. AFP's sources have several names)."""
    s = normalize(source).lower()
    for o in settings.outlets:
        names = [o["name"]] + list(o.get("europresse_names") or [])
        if any(s.startswith(normalize(n).lower()) for n in names):
            return o
    return None


def read_folder(folder):
    folder = Path(folder)
    ris, lines_by_pdf = {}, []
    for p in sorted(folder.glob("*.ris")):
        ris.update(parse_ris(p.read_text(encoding="utf-8", errors="replace")))
    docs = []
    for p in sorted(folder.glob("*.pdf")):
        if is_saved_documents_pdf(p):
            print(f"  reading {p.name} (Europresse 'Documents sauvegardés' format) …")
            docs.extend(parse_saved_documents_pdf(p, ris))
        else:
            print(f"  reading {p.name} (printed reading view) …")
            lines_by_pdf.append(pdf_lines(p))
    for lines in lines_by_pdf:
        for doc_id, ls in split_articles(lines):
            a = build_article(doc_id, ls, ris.get(doc_id))
            if a:
                docs.append(a)
    return ris, docs


def run_import_europresse(conn, settings, folder, docs=None, ris=None):
    if docs is None:
        print(f"Reading Europresse files in {folder}/ …")
        ris, docs = read_folder(folder)
    ris = ris or {}
    run_id = db.start_run(conn, settings, "import_europresse", {"folder": str(folder), "documents": len(docs)})
    source_ids = db.sync_sources(conn, settings)
    report = collections.Counter()
    print(f"  {len(ris)} documents in RIS, {len(docs)} articles in PDF")
    missing_text = [d for d in ris if d not in {a['doc_id'] for a in docs}]
    if missing_text:
        print(f"  ! {len(missing_text)} RIS documents have no text in the PDF (e.g. {missing_text[0]})")

    # 1. outlet of each article
    kept = []
    for a in docs:
        o = outlet_for_source(settings, a["source"])
        if o is None:
            report["unknown_outlet"] += 1
            continue
        a["outlet"] = o["name"]
        kept.append(a)

    # 2. merge print/web duplicates (web version first)
    kept.sort(key=lambda a: (a["edition"] != "web", a["date"] or dt.date.min))
    groups = []
    for a in kept:
        for g in groups:
            if is_duplicate(g[0], a):
                g.append(a)
                break
        else:
            groups.append([a])
    report["articles"] = len(kept)
    report["unique_after_merging_print_web"] = len(groups)

    # 3. web addresses of each outlet, indexed by date, for matching
    by_outlet_date = collections.defaultdict(list)
    by_key, by_eid = {}, {}
    for r in conn.execute("""SELECT u.*, s.name AS outlet, a.body_text AS web_body, a.word_count AS web_words
                             FROM urls u JOIN sources s ON s.id=u.source_id
                             LEFT JOIN articles a ON a.url_id=u.id
                             WHERE u.url NOT LIKE 'europresse:%'"""):
        d = parse_date(r["date_hint"]) or date_from_text(r["url"])
        if d:
            by_outlet_date[(r["outlet"], d)].append(r)
        k = web_key_from_url(r["url"])
        if k:
            by_key[k] = r
        for i in (r["europresse_id"] or "").split(" | "):
            if i:
                by_eid[i] = r                   # linked by an earlier import: keep that link

    qid = db.get_or_create_query(conn, "europresse", f"Europresse export: {Path(str(folder)).name}",
                                 settings.start_date.isoformat(), settings.end_date.isoformat(), run_id)
    word_warnings = []
    for rank, g in enumerate(groups, 1):
        a = g[0]
        ids = " | ".join(x["doc_id"] for x in g)
        if a["words_declared"] and a["words_found"] < 0.7 * a["words_declared"]:
            word_warnings.append(a)
        # (a) exact: the web article's own ID is inside the Europresse ID
        best, how = None, None
        for x in g:
            if x["doc_id"] in by_eid:
                best, how = by_eid[x["doc_id"]], "earlier_import"
                break
            k = web_key_from_doc(x["doc_id"])
            if k and k in by_key:
                best, how = by_key[k], "exact_id"
                break
        if best is None:
            dates = {x["date"] for x in g if x["date"]}
            for x in g:                     # print version: "Aussi paru dans 20 février 2026 - Le Monde (site web)"
                m = re.search(r"(\d{1,2}) (\w+) (\d{4})", normalize(x["also_in"] or ""))
                if m and m.group(2).lower() in MONTHS:
                    dates.add(dt.date(int(m.group(3)), MONTHS[m.group(2).lower()], int(m.group(1))))
            candidates = [r for base in dates for delta in range(-3, 4)
                          for r in by_outlet_date.get((a["outlet"], base + dt.timedelta(days=delta)), [])]
            # (b) the web copy is already downloaded and its text is the same article
            best_overlap = 0.0
            for r in candidates:
                if r["fetched_via"] == "europresse":      # compare with genuine web copies only
                    continue
                o = text_overlap(r["web_body"], a["body"])
                if o > best_overlap:
                    best_overlap, best = o, r
            if best_overlap >= 0.5:
                how = "same_text"
            else:
                # (c) nearly identical headline and address
                best, best_score = None, 0.0
                for r in candidates:
                    sc = max(match_score(x["title"], r["url"]) for x in g)
                    if sc > best_score:
                        best, best_score = r, sc
                how = "headline" if best_score >= 0.8 else None
        f = {
            "title": a["title"], "subtitle": a["lead"] or None, "author": a["author"],
            "published_at": a["published_at"], "updated_at": None,
            "section": a["section"], "tags": None, "canonical_url": None, "language": "fr",
            "body_text": a["body"], "word_count": len(a["body"].split()), "is_paywalled": 0,
            "content_hash": hashlib.sha1(" ".join(a["body"].split()).encode("utf-8")).hexdigest() if a["body"] else None,
        }
        if best is not None and how:
            report[f"matched_by_{how}"] += 1
            _remove_europresse_only_rows(conn, [x["doc_id"] for x in g])
            row = best
            existing = conn.execute("SELECT word_count, is_paywalled FROM articles WHERE url_id=?", (row["id"],)).fetchone()
            row = conn.execute("SELECT * FROM urls WHERE id=?", (row["id"],)).fetchone()
            use_europresse = (existing is None or row["status"] != "fetched" or existing["is_paywalled"] == 1
                              or (existing["word_count"] or 0) < 0.8 * f["word_count"])
            if use_europresse:
                store_fields(conn, settings, row, f, row["url"])
                conn.execute("""UPDATE urls SET status='fetched', fetched_via='europresse', europresse_id=?,
                                fetched_at=COALESCE(fetched_at, ?) WHERE id=?""", (ids, db.now(), row["id"]))
                report["matched_to_web_address_text_from_europresse"] += 1
            else:
                conn.execute("UPDATE urls SET europresse_id=? WHERE id=?", (ids, row["id"]))
                report["matched_to_web_address_web_text_kept"] += 1
            conn.execute("INSERT OR IGNORE INTO query_hits(query_id, url_id, rank) VALUES (?,?,?)", (qid, row["id"], rank))
        else:
            url = "europresse:" + a["doc_id"]
            url_id = db.add_url(conn, url, source_ids[a["outlet"]], qid, rank,
                                a["date"].isoformat() if a["date"] else None, a["title"], 1)
            conn.execute("""UPDATE urls SET status='fetched', fetched_via='europresse', europresse_id=?, fetched_at=?
                            WHERE id=?""", (ids, db.now(), url_id))
            row = conn.execute("SELECT * FROM urls WHERE id=?", (url_id,)).fetchone()
            store_fields(conn, settings, row, f, url)
            report["not_in_web_list_added"] += 1
    db.set_query_count(conn, qid, len(groups))
    conn.commit()
    db.finish_run(conn, run_id, dict(report))

    print("Europresse import done:")
    for k, v in report.items():
        print(f"  {k.replace('_', ' '):<45} {v}")
    if word_warnings:
        print(f"  ! {len(word_warnings)} articles have much less text than their Europresse word count "
              f"(check them): " + "; ".join(w["doc_id"] for w in word_warnings[:5]))
    print("Now run:  python run.py match   and   python run.py export")
    return dict(report)
