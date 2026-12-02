"""Live statistics from other self-hosted apps (Jellyfin, Seerr, Sonarr, Radarr, Lidarr, Transmission, Pi-hole).

Each widget is configured as ``{name, type, url, link, key_env, user}``. The secret (API key or password) is read
from the environment variable named by ``key_env`` (or from ``key``, discouraged), so secrets never live in the
configuration file. Widgets are polled in the background and cached; a failing widget never affects the others.

A widget result is ``{name, type, link, ok, stats: [{label, value}], items: [{title, sub, pct}], actions: [..]}``.
"""
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

from purrmox.links import safe_url

ITEM_LIMIT = 5


def _request(method, url, headers=None, timeout=4, **kw):
    r = requests.request(method, url, headers=headers, timeout=timeout, verify=False, **kw)
    r.raise_for_status()
    return r


def _get(url, headers=None, timeout=4):
    return _request("GET", url, headers, timeout).json()


def _stat(label, value):
    return {"label": label, "value": value}


def _item(title, sub="", pct=None):
    return {"title": str(title)[:80], "sub": str(sub)[:80], "pct": pct}


def _pct(size, left):
    return round(100 * (1 - left / size)) if size else 0


def _rate(bytes_per_s):
    mb = bytes_per_s / 1_000_000
    return f"{mb:.1f} MB/s" if mb >= 0.1 else f"{bytes_per_s / 1000:.0f} kB/s"


# --- Jellyfin -----------------------------------------------------------------------------------------------------

def jellyfin(base, key, user=None):
    headers = {"X-Emby-Token": key}
    counts = _get(base + "/Items/Counts", headers)
    sessions = _get(base + "/Sessions", headers)
    playing = [s for s in sessions if s.get("NowPlayingItem")]
    items = [_item(s["NowPlayingItem"].get("Name", "?"), s.get("UserName", "")) for s in playing[:ITEM_LIMIT]]
    stats = [_stat("Films", counts.get("MovieCount", 0)), _stat("Series", counts.get("SeriesCount", 0)),
             _stat("Nummers", counts.get("SongCount", 0)), _stat("Speelt nu", len(playing))]
    return stats, items


def jellyfin_scan(base, key, user=None):
    _request("POST", base + "/Library/Refresh", {"X-Emby-Token": key})


# --- Seerr --------------------------------------------------------------------------------------------------------

REQUEST_STATUS = {1: "wacht op akkoord", 2: "goedgekeurd", 3: "geweigerd"}
MEDIA_STATUS = {3: "bezig", 4: "deels beschikbaar", 5: "beschikbaar"}


def seerr(base, key, user=None):
    headers = {"X-Api-Key": key}
    c = _get(base + "/api/v1/request/count", headers)
    stats = [_stat("Wacht op akkoord", c.get("pending", 0)), _stat("Bezig", c.get("processing", 0)),
             _stat("Beschikbaar", c.get("available", 0))]
    items = []
    recent = _get(base + f"/api/v1/request?take={ITEM_LIMIT}&sort=added", headers).get("results", [])
    for r in recent:
        media = r.get("media") or {}
        kind = "movie" if r.get("type") == "movie" else "tv"
        title = f"#{media.get('tmdbId')}"
        try:
            info = _get(base + f"/api/v1/{kind}/{media.get('tmdbId')}", headers)
            title = info.get("title") or info.get("name") or title
        except (requests.RequestException, ValueError):
            pass
        status = MEDIA_STATUS.get(media.get("status")) if r.get("status") == 2 else None
        items.append(_item(title, status or REQUEST_STATUS.get(r.get("status"), "")))
    return stats, items


# --- Sonarr / Radarr / Lidarr -------------------------------------------------------------------------------------

def _arr(version, title_of, params):
    def fetch(base, key, user=None):
        headers = {"X-Api-Key": key}
        queue = _get(f"{base}/api/{version}/queue?pageSize={ITEM_LIMIT}&{params}", headers)
        missing = _get(f"{base}/api/{version}/wanted/missing?pageSize=1", headers)
        stats = [_stat("In wachtrij", queue.get("totalRecords", 0)), _stat("Ontbrekend", missing.get("totalRecords", 0))]
        items = [_item(title_of(r), r.get("status", ""), _pct(r.get("size", 0), r.get("sizeleft", 0)))
                 for r in queue.get("records", [])]
        return stats, items
    return fetch


def _movie(r):
    return (r.get("movie") or {}).get("title") or r.get("title", "?")


def _episode(r):
    s = (r.get("series") or {}).get("title") or r.get("title", "?")
    e = r.get("episode") or {}
    return f"{s} S{e.get('seasonNumber', 0):02d}E{e.get('episodeNumber', 0):02d}" if e else s


def _album(r):
    return f"{(r.get('artist') or {}).get('artistName', '?')} - {(r.get('album') or {}).get('title', r.get('title', '?'))}"


# --- Transmission -------------------------------------------------------------------------------------------------

def transmission(base, key, user=None):
    url = base + "/transmission/rpc"
    auth = (user or "", key) if user else None
    body = {"method": "torrent-get", "arguments": {"fields": ["name", "percentDone", "rateDownload", "rateUpload",
                                                             "status", "error"]}}
    r = requests.post(url, json=body, auth=auth, timeout=4, verify=False)
    if r.status_code == 409:
        r = requests.post(url, json=body, auth=auth, timeout=4, verify=False,
                          headers={"X-Transmission-Session-Id": r.headers.get("X-Transmission-Session-Id", "")})
    r.raise_for_status()
    ts = r.json()["arguments"]["torrents"]
    down = [t for t in ts if t.get("status") == 4]
    stats = [_stat("Downloaden", len(down)), _stat("Omlaag", _rate(sum(t.get("rateDownload", 0) for t in ts))),
             _stat("Omhoog", _rate(sum(t.get("rateUpload", 0) for t in ts))), _stat("Totaal", len(ts))]
    items = [_item(t["name"], _rate(t.get("rateDownload", 0)), round(t.get("percentDone", 0) * 100))
             for t in down[:ITEM_LIMIT]]
    return stats, items


# --- Pi-hole (v6) -------------------------------------------------------------------------------------------------

def pihole(base, key, user=None):
    auth = _request("POST", base + "/api/auth", json={"password": key}).json()["session"]
    sid = auth["sid"]
    try:
        s = _get(base + "/api/stats/summary", {"sid": sid})
    finally:
        try:
            requests.delete(base + "/api/auth", headers={"sid": sid}, timeout=3, verify=False)
        except requests.RequestException:
            pass
    q = s.get("queries", {})
    return [_stat("Queries vandaag", q.get("total", 0)), _stat("Geblokkeerd", f"{round(q.get('percent_blocked', 0))}%"),
            _stat("Domeinen op lijst", s.get("gravity", {}).get("domains_being_blocked", 0))], []


TYPES = {
    "jellyfin": jellyfin,
    "seerr": seerr,
    "sonarr": _arr("v3", _episode, "includeSeries=true&includeEpisode=true"),
    "radarr": _arr("v3", _movie, "includeMovie=true"),
    "lidarr": _arr("v1", _album, "includeArtist=true&includeAlbum=true"),
    "transmission": transmission,
    "pihole": pihole,
}
ACTIONS = {"jellyfin": {"scan": ("Scan bibliotheek", jellyfin_scan)}}


class Widgets:
    """Poll the configured widgets on a fixed interval and cache the results."""

    def __init__(self, widgets, interval=60):
        self.widgets = [w for w in (widgets or []) if isinstance(w, dict) and w.get("type") in TYPES and w.get("url")
                        and (not w.get("key_env") or os.environ.get(w["key_env"]))]   # hidden until its secret is set
        self.interval = interval
        self.results = []
        self._lock = threading.Lock()

    def start(self):
        if self.widgets:
            threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            self.refresh()
            time.sleep(self.interval)

    @staticmethod
    def _key(w):
        env = w.get("key_env")
        return os.environ.get(env, "") if env else (w.get("key") or "")

    def _one(self, w):
        base = w["url"].rstrip("/")
        res = {"name": w.get("name") or w["type"], "type": w["type"], "link": safe_url(w.get("link") or base),
               "ok": False, "stats": [], "items": [],
               "actions": [{"id": k, "label": v[0]} for k, v in ACTIONS.get(w["type"], {}).items()]}
        try:
            res["stats"], res["items"] = TYPES[w["type"]](base, self._key(w), w.get("user"))
            res["ok"] = True
        except (requests.RequestException, ValueError, KeyError, TypeError):
            pass
        return res

    def refresh(self):
        if not self.widgets:
            return
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(self._one, self.widgets))
        with self._lock:
            self.results = results

    def get(self):
        with self._lock:
            return list(self.results)

    def run_action(self, name, action):
        """Run a quick action (for example a Jellyfin library scan). Returns False for unknown widget/action."""
        for w in self.widgets:
            if (w.get("name") or w["type"]) == name and action in ACTIONS.get(w["type"], {}):
                ACTIONS[w["type"]][action][1](w["url"].rstrip("/"), self._key(w), w.get("user"))
                return True
        return False
