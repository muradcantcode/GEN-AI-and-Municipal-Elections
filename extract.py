"""
extract.py — turns a downloaded web page (HTML) into clean fields:
title, lead, author, dates, section, tags, body text, paywall flag.

Two sources of information are combined:
  1. trafilatura: an open-source library specialised in news pages; it finds
     the main text and removes menus, ads, comments, "read also" boxes...
  2. the page's structured data (JSON-LD and <meta> tags) that news sites embed
     for Google: very reliable for dates, author, section and paywall status.
"""
import hashlib
import html
import json

import trafilatura
from lxml import html as lxml_html


def _jsonld_objects(tree):
    """All JSON-LD objects in the page (flattened)."""
    out = []
    for script in tree.xpath('//script[@type="application/ld+json"]/text()'):
        try:
            data = json.loads(script)
        except (ValueError, TypeError):
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            obj = stack.pop()
            if isinstance(obj, list):
                stack.extend(obj)
            elif isinstance(obj, dict):
                out.append(obj)
                if "@graph" in obj:
                    stack.extend(obj["@graph"] if isinstance(obj["@graph"], list) else [obj["@graph"]])
    return out


def _article_jsonld(tree):
    """The JSON-LD object describing the article (NewsArticle, Article, ...)."""
    for obj in _jsonld_objects(tree):
        t = obj.get("@type")
        types = t if isinstance(t, list) else [t]
        if any(isinstance(x, str) and x.endswith("Article") for x in types):
            return obj
    return {}


def _meta(tree, *names):
    for n in names:
        v = tree.xpath(f'//meta[@property="{n}" or @name="{n}"]/@content')
        if v and v[0].strip():
            return v[0].strip()
    return None


def _names(value):
    """JSON-LD author can be a string, a dict, or a list of them."""
    if not value:
        return None
    items = value if isinstance(value, list) else [value]
    names = [i.get("name") if isinstance(i, dict) else str(i) for i in items]
    return ", ".join(n for n in names if n) or None


def _as_text(value):
    if value is None:
        return None
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    return str(value)


def remove_parts(html_text, xpaths):
    """Delete parts of the page before the text is extracted (config.yaml -> outlet
    `remove_from_page:`). Used for boxes of links to OTHER articles that trafilatura
    mistakes for article text, e.g. ici's "Continuez votre lecture" box: an article about
    a curfew was kept because that box teased another article about an AI poster."""
    if not xpaths:
        return html_text
    tree = lxml_html.fromstring(html_text)
    removed = 0
    for xp in xpaths:
        for el in tree.xpath(xp):
            if el.getparent() is not None:
                el.getparent().remove(el)
                removed += 1
    return lxml_html.tostring(tree, encoding="unicode") if removed else html_text


def extract(html_text, url, mode="precision", remove_xpaths=None):
    """Return a dict of article fields (missing values are None).

    mode (config.yaml -> outlet `extraction:`):
      "precision" (default): strict, keeps only text it is sure belongs to the article.
                  Needed for Le Figaro, where the normal mode also picks up readers'
                  comments and teasers for other articles (= false matches).
      "normal":   less strict. Needed for Politico, where the strict mode stops after
                  ~3 paragraphs.
    remove_xpaths: parts of the page to delete first (see remove_parts above).
    """
    tree = lxml_html.fromstring(html_text)
    ld = _article_jsonld(tree)          # metadata is read from the FULL page
    html_text = remove_parts(html_text, remove_xpaths)

    doc = trafilatura.bare_extraction(html_text, url=url, with_metadata=True,
                                      include_comments=False, include_tables=False,
                                      favor_precision=(mode != "normal"))
    t = {}
    if doc is not None:
        t = doc.as_dict() if hasattr(doc, "as_dict") else dict(doc)

    body = t.get("text") or ""
    free = ld.get("isAccessibleForFree")
    paywalled = None
    if free is not None:
        paywalled = int(str(free).lower() in ("false", "0", "no"))

    fields = {
        "title": ld.get("headline") or _meta(tree, "og:title") or t.get("title"),
        "subtitle": ld.get("description") or _meta(tree, "og:description", "description") or t.get("description"),
        "author": _names(ld.get("author")) or t.get("author") or _meta(tree, "author"),
        "published_at": ld.get("datePublished") or _meta(tree, "article:published_time") or t.get("date"),
        "updated_at": ld.get("dateModified") or _meta(tree, "article:modified_time"),
        "section": _as_text(ld.get("articleSection")) or _meta(tree, "article:section")
                   or _as_text(t.get("categories")),
        "tags": _as_text(ld.get("keywords")) or _as_text(t.get("tags")),
        "canonical_url": (tree.xpath('//link[@rel="canonical"]/@href') or [None])[0] or t.get("url"),
        "language": tree.xpath("string(/html/@lang)") or t.get("language"),
        "body_text": body,
        "word_count": len(body.split()),
        "is_paywalled": paywalled,
        "content_hash": hashlib.sha1(" ".join(body.split()).encode("utf-8")).hexdigest() if body else None,
    }
    for k in ("title", "subtitle", "author"):
        if fields[k]:
            # html.unescape turns codes like "&#8217;" back into characters (’)
            fields[k] = " ".join(html.unescape(str(fields[k])).split())
    return fields
