"""The app launcher: configured apps, apps added in the UI, and apps discovered from a reverse proxy export.

Sources, merged in this order:
  1. ``apps:`` in the configuration (groups of items),
  2. apps added through the web UI, stored in a small JSON file (``apps_store``),
  3. proxy hosts from an exported JSON file (``npm_hosts_file``), shown in an automatic group.
Apps removed in the UI are hidden (configuration is never rewritten).
"""
import json
import os
import re
import threading
import time
import uuid

from purrmox.links import safe_url
from purrmox.services import ServiceChecker

AUTO_GROUP = "From proxy"
OLD_AUTO_PREFIX = "Automatisch (proxy)|"   # ids stored by 1.3


def _clean(s, n):
    return str(s or "").strip()[:n]


class Apps:
    def __init__(self, cfg, store_path="apps_extra.json"):
        self.cfg_groups = [g for g in (cfg.get("apps") or []) if isinstance(g, dict)]
        self.store_path = cfg.get("apps_store", store_path)
        self.npm_file = cfg.get("npm_hosts_file")
        self.checker = ServiceChecker([], interval=cfg.get("app_check_seconds", 30))
        self._lock = threading.RLock()
        self._built_at = None
        self._groups = []

    # -- storage ---------------------------------------------------------------------------------------------------
    def _load(self):
        try:
            with open(self.store_path, encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            d = {}
        def ids(key):
            return [AUTO_GROUP + "|" + i[len(OLD_AUTO_PREFIX):] if i.startswith(OLD_AUTO_PREFIX) else i
                    for i in d.get(key, []) if isinstance(i, str)]

        w = d.get("widgets") if isinstance(d.get("widgets"), dict) else {}
        return {"added": [a for a in d.get("added", []) if isinstance(a, dict)], "hidden": ids("hidden"),
                "favorites": ids("favorites"), "order": ids("order"),
                "widgets": {k: [x for x in w.get(k, []) if isinstance(x, str)] for k in ("order", "hidden")}}

    def _save(self, d):
        tmp = self.store_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.store_path)

    def _npm_hosts(self):
        if not self.npm_file:
            return []
        try:
            with open(self.npm_file, encoding="utf-8") as f:
                return [h for h in json.load(f) if isinstance(h, dict) and h.get("domain")]
        except (OSError, ValueError):
            return []

    # -- building --------------------------------------------------------------------------------------------------
    def _key(self, group, name):
        return f"{group}|{name}"

    def _signature(self):
        sig = []
        for p in (self.store_path, self.npm_file):
            try:
                sig.append(os.stat(p).st_mtime if p else None)
            except OSError:
                sig.append(None)
        return tuple(sig)

    def build(self, force=False):
        """(Re)build the groups when the store or proxy export changed."""
        with self._lock:
            sig = self._signature()
            if not force and sig == self._built_at:
                return
            store = self._load()
            hidden = set(store["hidden"])
            groups, checks, seen_links = [], [], set()

            def add(group_name, item, added=False, item_id=None):
                link = safe_url(item.get("link") or item.get("url"))
                iid = item_id or self._key(group_name, item["name"])
                if iid in hidden:
                    return
                grp = next((g for g in groups if g["group"] == group_name), None)
                if grp is None:
                    grp = {"group": group_name, "items": []}
                    groups.append(grp)
                check_url, check_tcp = item.get("check") or item.get("url"), item.get("tcp")
                if check_url or check_tcp:
                    checks.append({"name": iid, "url": None if check_tcp else check_url, "tcp": check_tcp, "link": link})
                grp["items"].append({"id": iid, "name": item["name"], "link": link, "icon": _clean(item.get("icon"), 4),
                                     "desc": _clean(item.get("desc"), 60), "guest": item.get("guest"),
                                     "added": added, "check": bool(check_url or check_tcp)})
                if link:
                    seen_links.add(re.sub(r"^https?://|/$", "", link))

            for g in self.cfg_groups:
                for it in (g.get("items") or []):
                    if isinstance(it, dict) and it.get("name"):
                        add(_clean(g.get("group"), 40) or "Apps", it)
            for a in store["added"]:
                if a.get("name") and a.get("id"):
                    add(_clean(a.get("group"), 40) or "Apps", a, added=True, item_id=a["id"])
            for h in self._npm_hosts():
                domain = h["domain"]
                if domain in seen_links:
                    continue
                name = domain.split(".")[0]
                scheme = "https" if str(h.get("scheme")) == "https" else "http"
                add(AUTO_GROUP, {"name": name, "link": f"https://{domain}", "desc": domain,
                                 "check": f"{scheme}://{h.get('forward_host')}:{h.get('forward_port')}"})
            self._groups = groups
            self._built_at = sig
            self.checker.services = checks
        threading.Thread(target=self.checker.refresh, daemon=True).start()

    def start(self):
        self.build(force=True)
        self.checker.start()

    def get(self):
        """Groups with live status merged in."""
        self.build()
        res = {r["name"]: r for r in self.checker.get()}
        store = self._load()
        favorites = set(store["favorites"])
        rank = {iid: n for n, iid in enumerate(store["order"])}
        out = []
        for g in self._groups:
            items = []
            for i in g["items"]:
                r = res.get(i["id"]) if i["check"] else None
                items.append({**i, "ok": r["ok"] if r else None, "ms": r["ms"] if r else None,
                              "fav": i["id"] in favorites})
            # moved tiles first in their saved order, the rest keeps the configured order
            items.sort(key=lambda i: rank.get(i["id"], len(rank)))
            out.append({"group": g["group"], "items": items})
        return out

    def set_order(self, ids):
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids) or len(ids) > 300:
            raise ValueError("invalid order")
        with self._lock:
            known = {i["id"] for g in self._groups for i in g["items"]}
            ids = [i for i in dict.fromkeys(ids) if i in known]
            store = self._load()
            store["order"] = [i for i in store["order"] if i not in ids] + ids
            self._save(store)

    def widget_prefs(self):
        return self._load()["widgets"]

    def set_widget_prefs(self, order, hidden):
        for value in (order, hidden):
            if not isinstance(value, list) or len(value) > 50 or not all(isinstance(x, str) for x in value):
                raise ValueError("invalid widget settings")
        with self._lock:
            store = self._load()
            store["widgets"] = {"order": [x[:60] for x in order], "hidden": [x[:60] for x in hidden]}
            self._save(store)

    def address(self, item_id):
        """Where an app can be reached from this server: its check URL, else its link."""
        for c in self.checker.services:
            if c["name"] == item_id:
                return c["url"] or c["link"]
        return next((i["link"] for g in self._groups for i in g["items"] if i["id"] == item_id), None)

    def status(self):
        """Checked apps with a known state, used for outage alerts."""
        return [{"id": i["id"], "name": i["name"], "ok": i["ok"], "guest": i["guest"], "ms": i["ms"]}
                for g in self.get() for i in g["items"] if i["ok"] is not None]

    def set_favorite(self, item_id, on):
        with self._lock:
            store = self._load()
            favorites = [f for f in store["favorites"] if f != item_id]
            if on:
                if not any(i["id"] == item_id for g in self._groups for i in g["items"]):
                    raise ValueError("unknown app")
                favorites.append(item_id)
            store["favorites"] = favorites
            self._save(store)

    # -- editing (web UI) ------------------------------------------------------------------------------------------
    def add(self, group, name, link, icon="", desc="", check=None):
        name, group = _clean(name, 40), _clean(group, 40) or "Apps"
        if not name or not safe_url(link):
            raise ValueError("name and a valid http(s) link are required")
        with self._lock:
            store = self._load()
            store["added"].append({"id": "x-" + uuid.uuid4().hex[:8], "group": group, "name": name, "link": link.strip(),
                                   "check": check if safe_url(check) else link.strip(), "icon": _clean(icon, 4),
                                   "desc": _clean(desc, 60)})
            self._save(store)
        self.build(force=True)

    def remove(self, item_id):
        with self._lock:
            store = self._load()
            before = len(store["added"])
            store["added"] = [a for a in store["added"] if a.get("id") != item_id]
            if len(store["added"]) == before and item_id not in store["hidden"]:
                store["hidden"].append(item_id)
            self._save(store)
        self.build(force=True)

    def restore_hidden(self):
        with self._lock:
            store = self._load()
            store["hidden"] = []
            self._save(store)
        self.build(force=True)
