"""
settings.py — reads config.yaml and gives the rest of the program
easy access to the settings.

You normally do not need to edit this file: edit config.yaml instead.
"""
import datetime as dt
import hashlib
import json
from pathlib import Path

import yaml

# The folder this file lives in. All relative paths are resolved from here,
# so the program works no matter which folder you launch it from.
PROJECT_DIR = Path(__file__).resolve().parent


class _NoDuplicatesLoader(yaml.SafeLoader):
    """Like yaml.safe_load, but refuses a setting written twice at the same level
    (YAML would otherwise silently keep only the last one)."""


def _construct_mapping(loader, node, deep=False):
    keys = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in keys:
            raise ValueError(f"config.yaml line {key_node.start_mark.line + 1}: "
                             f"the setting '{key}' appears twice at the same level")
        keys.add(key)
    return loader.construct_mapping(node, deep)


_NoDuplicatesLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)


class Settings:
    def __init__(self, config_path=None):
        self.config_path = Path(config_path or PROJECT_DIR / "config.yaml")
        with open(self.config_path, encoding="utf-8") as f:
            self.raw = yaml.load(f, Loader=_NoDuplicatesLoader)

        c = self.raw
        self.project_name = c["project"]["name"]
        self.term_list_version = str(c["project"]["term_list_version"])

        self.start_date = dt.date.fromisoformat(c["dates"]["start"])
        self.end_date = dt.date.fromisoformat(c["dates"]["end"])
        if self.end_date < self.start_date:
            raise ValueError("config.yaml: dates.end is before dates.start")

        p = c["paths"]
        self.database = PROJECT_DIR / p["database"]
        self.html_dir = PROJECT_DIR / p["html_dir"]
        self.export_excel = PROJECT_DIR / p["export_excel"]
        self.export_csv_dir = PROJECT_DIR / p["export_csv_dir"]

        self.http = c["http"]
        self.outlets = c["outlets"]
        self.discovery = c["discovery"]
        self.matching = c["matching"]

    def config_fingerprint(self):
        """A short code that changes whenever the search strategy changes.
        Stored with every run so you can prove which settings produced which data."""
        relevant = {
            "dates": self.raw["dates"],
            "matching": self.raw["matching"],
            "discovery": self.raw["discovery"],
        }
        text = json.dumps(relevant, sort_keys=True, ensure_ascii=False)
        return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]

    def outlet_for_url(self, url):
        """Return the outlet dict a URL belongs to, or None."""
        from urllib.parse import urlparse

        host = urlparse(url).netloc.lower()
        for outlet in self.outlets:
            if host in [d.lower() for d in outlet["domains"]]:
                must = outlet.get("url_must_contain") or []
                if must and not any(m in url for m in must):
                    continue
                return outlet
        return None

    def url_is_excluded(self, outlet, url):
        """True if the URL contains one of the outlet's url_must_not_contain parts."""
        return any(bad in url for bad in (outlet.get("url_must_not_contain") or []))
