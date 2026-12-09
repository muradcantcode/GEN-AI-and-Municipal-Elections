"""
terms.py — turns the plain term list from config.yaml into search patterns
("regular expressions" / regex) and finds them in a text.

A regex is a precise search pattern. Examples of what this file builds:
    "IA" (case_sensitive)          ->  \\bIA\\b       (whole word, capital letters only)
    "intelligence* artificielle*"  ->  \\bintelligence\\w*[\\s\\-]+artificielle\\w*\\b
      \\b      = word boundary (start/end of a word)
      \\w*     = any letters (the * you wrote)
      [\\s\\-]+ = one or more spaces or hyphens

Accents: before searching, accents are removed from BOTH the text and the
term, so "election" finds "élection". Removing accents does not change the
length of the text, so positions (used for snippets) stay correct.
"""
import re
import unicodedata
from dataclasses import dataclass

# Typographic characters normalised to plain ones (same length: 1 char -> 1 char)
_PUNCT = str.maketrans({
    "’": "'", "‘": "'", "ʼ": "'",      # curly apostrophes
    "‐": "-", "‑": "-", "–": "-", "—": "-",  # dashes
    " ": " ", " ": " ",                      # non-breaking spaces
})


def normalize(text):
    """Prepare text for matching: unify apostrophes/dashes/spaces and drop accents.
    The result has exactly the same length as unicodedata.normalize('NFC', text)."""
    text = unicodedata.normalize("NFC", text or "").translate(_PUNCT)
    out = []
    for ch in text:
        decomposed = unicodedata.normalize("NFD", ch)
        base = "".join(c for c in decomposed if not unicodedata.combining(c))
        # keep exactly one character per original character
        out.append(base[0] if len(base) == 1 else ch)
    return "".join(out)


def prepare_original(text):
    """The original text in the same 'shape' as normalize() (used for snippets)."""
    return unicodedata.normalize("NFC", text or "").translate(_PUNCT)


@dataclass
class Term:
    term: str            # as written in config.yaml
    group: str           # "ai" or "election"
    weak: bool
    case_sensitive: bool
    lang: str
    regex: str           # the generated pattern (stored in the database for transparency)
    compiled: re.Pattern
    url_prefilter: bool = True   # also used to pre-filter web addresses (see discover/__init__.py)
    record_only: bool = False    # recorded in the results, but never counts for inclusion
    family: str = ""             # optional label, e.g. "influence" (see match.py -> ai_basis)


def term_to_regex(term):
    """Convert a user-friendly term into a regex string."""
    if term.startswith("re:"):
        return term[3:]                       # advanced users: raw regex
    t = normalize(term)
    words = re.split(r"[\s\-]+", t.strip())
    parts = []
    for w in words:
        star = w.endswith("*")
        w = w.rstrip("*")
        piece = re.escape(w)
        if star:
            piece += r"\w*"
        parts.append(piece)
    body = r"[\s\-]+".join(parts)
    # (?<!\w) / (?!\w) work like \b but also behave correctly next to symbols like "-" in "DALL-E"
    return r"(?<!\w)" + body + r"(?!\w)"


def load_terms(matching_config):
    """Read the `matching.groups` section and return a list of Term objects."""
    terms = []
    for group, items in matching_config["groups"].items():
        for item in items:
            if isinstance(item, str):
                item = {"term": item}
            text = item["term"]
            cs = bool(item.get("case_sensitive", False))
            regex = term_to_regex(text)
            flags = 0 if cs else re.IGNORECASE
            terms.append(Term(
                term=text, group=group, weak=bool(item.get("weak", False)),
                case_sensitive=cs, lang=item.get("lang", "fr"),
                regex=regex, compiled=re.compile(regex, flags),
                url_prefilter=bool(item.get("url_prefilter", True)),
                record_only=bool(item.get("record_only", False)),
                family=str(item.get("family", "") or ""),
            ))
    return terms


def compile_exclusions(matching_config):
    return [re.compile(term_to_regex(e), re.IGNORECASE) for e in matching_config.get("exclude", [])]


def mask_exclusions(norm_text, exclusions):
    """Replace excluded phrases with spaces (same length) so they cannot match."""
    for rx in exclusions:
        norm_text = rx.sub(lambda m: " " * len(m.group(0)), norm_text)
    return norm_text


def find_all(term, norm_text):
    """Return a list of (start, end) positions of `term` in the normalized text."""
    return [m.span() for m in term.compiled.finditer(norm_text)]


def snippet(original, start, end, width=120):
    """A piece of the original text around a match, with the match in [brackets]."""
    a = max(0, start - width // 2)
    b = min(len(original), end + width // 2)
    s = original[a:start] + "[" + original[start:end] + "]" + original[end:b]
    s = " ".join(s.split())
    return ("…" if a > 0 else "") + s + ("…" if b < len(original) else "")
