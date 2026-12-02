"""Fetch the favicon of a launcher app, so tiles can show the real icon. Results are cached in memory."""
import re
import threading
import time
from urllib.parse import urljoin, urlsplit

import requests

# SVG is left out on purpose: served from our own origin it could carry script.
KINDS = {"image/png", "image/x-icon", "image/vnd.microsoft.icon", "image/jpeg", "image/gif", "image/webp"}
LIMIT = 256 * 1024
LINK = re.compile(r"<link\b[^>]*>", re.I)
ATTR = re.compile(r"""([a-z-]+)\s*=\s*["']([^"']*)["']""", re.I)


def candidates(base, html=""):
    """Possible icon URLs for a page: the ones it declares first, then the usual places."""
    found = []
    for tag in LINK.findall(html or ""):
        attrs = {k.lower(): v for k, v in ATTR.findall(tag)}
        if "icon" in attrs.get("rel", "").lower() and attrs.get("href"):
            found.append(urljoin(base, attrs["href"]))
    root = "{0.scheme}://{0.netloc}".format(urlsplit(base))
    found += [root + "/favicon.ico", root + "/favicon.png", root + "/apple-touch-icon.png"]
    return [u for u in dict.fromkeys(found) if urlsplit(u).scheme in ("http", "https")][:6]


def _download(url):
    with requests.get(url, timeout=4, verify=False, stream=True) as r:
        r.raise_for_status()
        body = b""
        for chunk in r.iter_content(8192):
            body += chunk
            if len(body) > LIMIT:
                break
        return body, r.headers.get("Content-Type", "").split(";")[0].strip().lower(), r.url


class Icons:
    def __init__(self, download=_download):
        self.download = download
        self.cache = {}
        self._lock = threading.Lock()

    def get(self, url):
        """(content, content type) for the app at ``url``, or None."""
        with self._lock:
            hit = self.cache.get(url)
        if hit and time.time() - hit[0] < (86400 if hit[1] else 3600):
            return hit[1]
        found = self._find(url)
        with self._lock:
            if len(self.cache) > 200:
                self.cache.clear()
            self.cache[url] = (time.time(), found)
        return found

    def _find(self, url):
        html, base = "", url
        try:
            body, kind, base = self.download(url)
            if kind == "text/html":
                html = body.decode("utf-8", "replace")
        except requests.RequestException:
            pass
        for candidate in candidates(base, html):
            try:
                body, kind, _ = self.download(candidate)
            except requests.RequestException:
                continue
            if kind in KINDS and 0 < len(body) <= LIMIT:
                return body, kind
        return None
