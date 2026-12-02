"""The Media tab: what is playing, new, requested and coming up, plus checks on the film library.

Everything is built from the ``jellyfin``, ``seerr`` and ``sonarr`` widgets, so no extra configuration is needed.
Results are cached; a source that fails is reported and never hides the others.
"""
import datetime
import re
import threading
import time

import requests

from purrmox.integrations import _get, _request

ITEM_ID = re.compile(r"^[0-9a-f]{32}$")
LANGUAGES = {"nl": {"nl", "nld", "dut"}, "en": {"en", "eng"}, "de": {"de", "deu", "ger"}, "fr": {"fr", "fra", "fre"}}


def _date(text):
    """Unix time of an ISO date string from an API, or 0."""
    try:
        return int(datetime.datetime.fromisoformat(str(text)[:19]).replace(tzinfo=datetime.timezone.utc).timestamp())
    except ValueError:
        return 0


def _title(i):
    if i.get("Type") == "Episode":
        return (f"{i.get('SeriesName', '?')} S{i.get('ParentIndexNumber') or 0:02d}"
                f"E{i.get('IndexNumber') or 0:02d}")
    year = i.get("ProductionYear")
    return f"{i.get('Name', '?')} ({year})" if year else str(i.get("Name", "?"))


def _size(i):
    return sum(s.get("Size") or 0 for s in i.get("MediaSources") or [])


def now_playing(sessions):
    out = []
    for s in sessions:
        item = s.get("NowPlayingItem")
        if not item:
            continue
        state, total = s.get("PlayState") or {}, item.get("RunTimeTicks") or 0
        out.append({"title": _title(item), "user": s.get("UserName", ""), "device": s.get("DeviceName", ""),
                    "paused": bool(state.get("IsPaused")),
                    "pct": round(100 * (state.get("PositionTicks") or 0) / total) if total else 0,
                    "transcoding": state.get("PlayMethod") == "Transcode"})
    return out


def recent(items):
    out, seen = [], set()
    for i in items:
        # one entry per series: the newest episode stands for the rest
        key = i.get("SeriesId") or i.get("Id")
        if key in seen:
            continue
        seen.add(key)
        out.append({"title": _title(i), "image": i.get("SeriesId") or i.get("Id"), "added": _date(i.get("DateCreated"))})
    return out[:12]


def unwatched(movies, played, days, now=None):
    """Films added more than ``days`` ago that nobody played in that time, largest first."""
    limit = (now or time.time()) - days * 86400
    out = []
    for m in movies:
        added, last = _date(m.get("DateCreated")), played.get(m.get("Id"))
        if added < limit and (last is None or 0 < last < limit):
            out.append({"title": _title(m), "size": _size(m), "added": added, "last": last})
    return sorted(out, key=lambda m: m["size"], reverse=True)


def duplicates(movies):
    groups = {}
    for m in movies:
        tmdb = (m.get("ProviderIds") or {}).get("Tmdb")
        key = tmdb or (str(m.get("Name", "")).casefold(), m.get("ProductionYear"))
        groups.setdefault(key, []).append(m)
    out = []
    for found in groups.values():
        versions = [{"path": s.get("Path") or m.get("Path", ""), "size": s.get("Size") or 0}
                    for m in found for s in (m.get("MediaSources") or [{}])]
        if len(versions) > 1:
            out.append({"title": _title(found[0]), "versions": versions})
    return out


def missing_subtitles(movies, wanted):
    out = []
    for m in movies:
        streams = [s for src in m.get("MediaSources") or [] for s in src.get("MediaStreams") or []]
        have = {str(s.get("Language", "")).lower() for s in streams if s.get("Type") == "Subtitle"}
        missing = [w for w in wanted if not have & LANGUAGES.get(w, {w})]
        if missing:
            out.append({"title": _title(m), "missing": missing})
    return sorted(out, key=lambda m: (-len(m["missing"]), m["title"]))


class Media:
    def __init__(self, widgets, cfg=None, get=_get, request=_request):
        c = cfg or {}
        self.unwatched_days = c.get("unwatched_days", 90)
        self.languages = [str(x).lower() for x in c.get("subtitle_languages", ["nl", "en"])]
        self.sources = {}
        for w in widgets.widgets:
            if w["type"] in ("jellyfin", "seerr", "sonarr") and w["type"] not in self.sources:
                self.sources[w["type"]] = (w["url"].rstrip("/"), widgets._key(w))
        self._get, self._request = get, request
        self._cache = {}
        self._lock = threading.Lock()

    def _fetch(self, source, path, timeout=8):
        base, key = self.sources[source]
        header = "X-Emby-Token" if source == "jellyfin" else "X-Api-Key"
        return self._get(base + path, {header: key}, timeout)

    def _cached(self, name, seconds, build):
        with self._lock:
            hit = self._cache.get(name)
        if hit and time.time() - hit[0] < seconds:
            return hit[1]
        value = build()
        with self._lock:
            self._cache[name] = (time.time(), value)
        return value

    def _recent(self):
        return recent(self._fetch("jellyfin", "/Items?Recursive=true&IncludeItemTypes=Movie,Episode"
                                              "&SortBy=DateCreated&SortOrder=Descending&Limit=60"
                                              "&Fields=DateCreated").get("Items", []))

    def _requests(self):
        out = []
        for r in self._fetch("seerr", "/api/v1/request?take=20&filter=pending&sort=added").get("results", []):
            media = r.get("media") or {}
            kind = "movie" if r.get("type") == "movie" else "tv"
            title = f"#{media.get('tmdbId')}"
            try:
                info = self._fetch("seerr", f"/api/v1/{kind}/{int(media.get('tmdbId'))}")
                title = info.get("title") or info.get("name") or title
            except (requests.RequestException, ValueError, TypeError):
                pass
            user = r.get("requestedBy") or {}
            out.append({"id": r.get("id"), "title": title, "kind": kind, "by": user.get("displayName", ""),
                        "when": _date(r.get("createdAt"))})
        return out

    def _upcoming(self, now=None):
        day = datetime.datetime.fromtimestamp(now or time.time(), datetime.timezone.utc).date()
        found = self._fetch("sonarr", f"/api/v3/calendar?start={day}&end={day + datetime.timedelta(days=14)}"
                                      "&includeSeries=true")
        out = []
        for e in found:
            series = (e.get("series") or {}).get("title", "?")
            out.append({"title": f"{series} S{e.get('seasonNumber', 0):02d}E{e.get('episodeNumber', 0):02d}",
                        "name": e.get("title", ""), "when": _date(e.get("airDateUtc")), "have": bool(e.get("hasFile"))})
        return sorted(out, key=lambda e: e["when"])[:25]

    def _library(self):
        movies = self._fetch("jellyfin", "/Items?Recursive=true&IncludeItemTypes=Movie"
                                         "&Fields=DateCreated,ProviderIds,Path,MediaSources", 30).get("Items", [])
        played = {}
        for user in self._fetch("jellyfin", "/Users"):
            found = self._fetch("jellyfin", f"/Items?userId={user['Id']}&Recursive=true&IncludeItemTypes=Movie"
                                            "&Filters=IsPlayed&EnableUserData=true", 30).get("Items", [])
            for m in found:
                # 0 means played, date unknown: such a film never counts as unwatched
                when = _date((m.get("UserData") or {}).get("LastPlayedDate"))
                played[m["Id"]] = max(when, played.get(m["Id"], 0))
        return {"films": len(movies), "unwatched": unwatched(movies, played, self.unwatched_days),
                "duplicates": duplicates(movies), "subtitles": missing_subtitles(movies, self.languages)}

    def overview(self, only=None):
        parts = (("now", "jellyfin", 10, lambda: now_playing(self._fetch("jellyfin", "/Sessions"))),
                 ("recent", "jellyfin", 120, self._recent),
                 ("requests", "seerr", 30, self._requests),
                 ("upcoming", "sonarr", 600, self._upcoming),
                 ("library", "jellyfin", 3600, self._library))
        out = {"errors": [], "unwatched_days": self.unwatched_days, "sources": sorted(self.sources)}
        for name, source, seconds, build in parts:
            out[name] = None
            if source not in self.sources or (only and name not in only):
                continue
            try:
                out[name] = self._cached(name, seconds, build)
            except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError):
                out["errors"].append(f"{source}: could not load {name}")
        return out

    def poster(self, item):
        """(content, content type) of a Jellyfin poster, or None."""
        if "jellyfin" not in self.sources or not ITEM_ID.match(item):
            return None
        base, key = self.sources["jellyfin"]
        try:
            r = self._request("GET", f"{base}/Items/{item}/Images/Primary?maxWidth=240&quality=80",
                              {"X-Emby-Token": key}, 8)
        except requests.RequestException:
            return None
        kind = r.headers.get("Content-Type", "")
        return (r.content, kind) if kind in ("image/jpeg", "image/png", "image/webp") else None

    def decide(self, request_id, op):
        """Approve or decline a pending Seerr request."""
        if "seerr" not in self.sources or op not in ("approve", "decline"):
            raise ValueError("unknown operation")
        base, key = self.sources["seerr"]
        self._request("POST", f"{base}/api/v1/request/{int(request_id)}/{op}", {"X-Api-Key": key}, 10)
        with self._lock:
            self._cache.pop("requests", None)
