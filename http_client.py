"""
http_client.py — "polite" downloading.

Rules applied to every request:
  * identify ourselves with a clear User-Agent (set in config.yaml),
  * wait at least `delay_seconds` between two requests to the same website,
  * obey robots.txt (the site's rules for automated programs),
  * retry failed requests a few times, waiting longer each time
    (2s, 4s, 8s...), including when the site answers 429 "too many requests".
"""
import time
import urllib.robotparser
from urllib.parse import urlparse

import httpx
from tenacity import (retry, retry_if_exception, stop_after_attempt,
                      wait_exponential)


class RetryableStatus(Exception):
    """Raised for HTTP answers worth retrying (429 and 5xx)."""


def _should_retry(exc):
    return isinstance(exc, (httpx.TransportError, RetryableStatus))


class PoliteClient:
    def __init__(self, http_settings):
        self.delay = float(http_settings.get("delay_seconds", 2.0))
        # slower pace for sites that rate-limit (config.yaml -> http.slower_sites)
        self.site_delay = {k: float(v) for k, v in (http_settings.get("slower_sites") or {}).items()}
        self.respect_robots = bool(http_settings.get("respect_robots_txt", True))
        self.user_agent = http_settings["user_agent"]
        self.max_retries = int(http_settings.get("max_retries", 4))
        self.client = httpx.Client(
            headers={"User-Agent": self.user_agent,
                     "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.5"},
            timeout=float(http_settings.get("timeout_seconds", 30)),
            follow_redirects=True,
        )
        self._last_request = {}   # domain -> time of last request
        self._robots = {}         # domain -> RobotFileParser (or None if unavailable)

    # ------------------------------------------------------------ robots.txt
    def robots(self, url):
        """Download and cache the robots.txt of the URL's site."""
        parts = urlparse(url)
        key = f"{parts.scheme}://{parts.netloc}"
        if key not in self._robots:
            rp = urllib.robotparser.RobotFileParser()
            try:
                resp = self._get_raw(key + "/robots.txt")
                if resp.status_code == 200:
                    rp.parse(resp.text.splitlines())
                    rp.raw_text = resp.text
                else:
                    rp = None   # no robots.txt => everything allowed
            except Exception as e:
                print(f"  ! could not read {key}/robots.txt: {e}")
                rp = None
            self._robots[key] = rp
        return self._robots[key]

    def allowed(self, url):
        if not self.respect_robots:
            return True
        rp = self.robots(url)
        return True if rp is None else rp.can_fetch(self.user_agent, url)

    def sitemaps_from_robots(self, domain):
        """The 'Sitemap:' lines listed in robots.txt."""
        rp = self.robots(f"https://{domain}/")
        if rp is None:
            return []
        return [line.split(":", 1)[1].strip()
                for line in getattr(rp, "raw_text", "").splitlines()
                if line.lower().startswith("sitemap:")]

    # ------------------------------------------------------------ requests
    def _wait_turn(self, url):
        domain = urlparse(url).netloc
        last = self._last_request.get(domain)
        if last is not None:
            pause = self.site_delay.get(domain, self.delay) - (time.monotonic() - last)
            if pause > 0:
                time.sleep(pause)
        self._last_request[domain] = time.monotonic()

    def _get_raw(self, url):
        @retry(retry=retry_if_exception(_should_retry),
               wait=wait_exponential(multiplier=2, min=2, max=60),
               stop=stop_after_attempt(self.max_retries), reraise=True)
        def _do():
            self._wait_turn(url)
            resp = self.client.get(url)
            if resp.status_code == 429:
                # "too many requests": wait as long as the site asks (Retry-After), max 5 min
                wait = resp.headers.get("Retry-After", "")
                time.sleep(min(int(wait), 300) if wait.isdigit() else 30)
                raise RetryableStatus(f"HTTP 429 for {url}")
            if resp.status_code >= 500:
                raise RetryableStatus(f"HTTP {resp.status_code} for {url}")
            return resp
        return _do()

    def get(self, url):
        """Polite GET. Returns an httpx.Response, or None if robots.txt forbids it."""
        if not self.allowed(url):
            return None
        return self._get_raw(url)

    def close(self):
        self.client.close()
