"""Decides when a notification is sent, avoiding spam through thresholds and cooldowns."""
import time

from purrmox.proxmox import disk_percent, mem_percent


class Alerts:
    def __init__(self, notifier, cfg, history=None):
        a = (cfg or {}).get("alerts") or {}
        self.n = notifier
        self.history = history
        self.apps_ready = False
        self.ram = a.get("ram_percent", 90)
        self.disk = a.get("disk_percent", 90)
        self.backup_hours = a.get("backup_max_age_hours", 48)
        self.cert_days = a.get("cert_warn_days", 14)
        self.ignore = {int(x) for x in (a.get("ignore_guests") or [])}
        self.backup_ignore = {int(x) for x in (a.get("backup_ignore") or [])}
        self.cooldown = a.get("cooldown_minutes", 360) * 60
        self.state = {}
        self.sent = {}
        self.counts = {}
        self.ready = False
        self.hosts_ready = False
        self.started = time.time()

    def send(self, title, text="", level="info", fields=None, ping=False):
        """Log the message for the dashboard and pass it to the notifiers."""
        if self.history:
            self.history.add_event(title, text, level)
        self.n.send(title, text, level, fields, ping)

    def evaluate_apps(self, apps, summary=None):
        """Outage and recovery messages for app tiles. A stopped guest is already reported, so its apps stay quiet."""
        stopped = {g["id"] for g in (summary or {}).get("guests", []) if not g["running"]}
        for a in apps or []:
            if a.get("guest") in stopped:
                continue
            key = "app:" + a["id"]
            fails = 0 if a["ok"] else self.counts.get(key, 0) + 1
            self.counts[key] = fails
            down = self.state.get(key + ":down", False)
            if not self.apps_ready:
                self.state[key + ":down"] = not a["ok"]   # silent baseline
            elif fails >= 2 and not down:
                self.state[key + ":down"] = True
                self.send(f"App down: {a['name']}", "Two consecutive checks failed.", "bad", ping=True)
            elif a["ok"] and down:
                self.state[key + ":down"] = False
                self.send(f"App recovered: {a['name']}", "", "ok")
        if apps:
            self.apps_ready = True

    def _cool(self, key, seconds=None):
        """Return True if a notification for ``key`` may be sent now, and start its cooldown."""
        now = time.time()
        if now - self.sent.get(key, 0) < (seconds or self.cooldown):
            return False
        self.sent[key] = now
        return True

    def evaluate(self, summary, error, services, backups, certs):
        """Compare the latest snapshot with the previous state and send notifications for changes."""
        prev = self.state.get("proxmox_error")
        if self.ready and error and not prev:
            self.send("Proxmox unreachable", error, "bad", ping=True)
        if self.ready and prev and not error:
            self.send("Proxmox reachable again", "", "ok")
        self.state["proxmox_error"] = bool(error)
        if summary:
            self._nodes(summary)
            self._guests(summary)
            self.ready = True
        self._services(services)
        if summary and time.time() - self.started > 120 and self._cool("daily", 86400):
            self._daily(summary, backups, certs)

    def evaluate_hosts(self, hosts):
        """Send notifications for agent hosts (Windows, macOS, Linux): offline, back online, RAM and storage."""
        for h in hosts:
            key = "host:" + h["id"]
            fails = self.counts.get(key, 0)
            fails = 0 if h["online"] else fails + 1
            self.counts[key] = fails
            down = self.state.get(key + ":down", False)
            if fails >= 2 and not down:
                self.state[key + ":down"] = True
                if self.hosts_ready:
                    self.send(f"Host offline: {h['name']}", h.get("error") or "No response from the agent.",
                                "bad", ping=True)
            elif h["online"] and down:
                self.state[key + ":down"] = False
                if self.hosts_ready:
                    self.send(f"Host back online: {h['name']}", "", "ok")
            if not h["online"]:
                continue
            limits = (("RAM", mem_percent(h), h.get("ram_limit") or self.ram),
                      ("Storage", disk_percent(h), h.get("disk_limit") or self.disk))
            for label, pct, thr in limits:
                ck = f"{label}:{key}"
                self.counts[ck] = self.counts.get(ck, 0) + 1 if pct >= thr else 0
                if self.counts[ck] >= 3 and self._cool(ck):
                    self.send(f"{label} almost full: {h['name']}", f"{pct:.0f}% in use (threshold {thr}%).",
                                "warn", [("Host", h["name"]), (label, f"{pct:.0f}%")])
        if hosts:
            self.hosts_ready = True

    def _nodes(self, summary):
        for n in summary["nodes"]:
            key = "node:" + n["name"]
            was = self.state.get(key)
            if self.ready and was is True and not n["online"]:
                self.send(f"Node offline: {n['name']}", "The node is no longer responding.", "bad", ping=True)
            if self.ready and was is False and n["online"]:
                self.send(f"Node back online: {n['name']}", "", "ok")
            self.state[key] = n["online"]
            if not n["online"]:
                continue
            for label, pct, thr in (("RAM", mem_percent(n), self.ram), ("Storage", disk_percent(n), self.disk)):
                ck = f"{label}:{n['name']}"
                self.counts[ck] = self.counts.get(ck, 0) + 1 if pct >= thr else 0
                if self.counts[ck] >= 3 and self._cool(ck):
                    self.send(f"{label} almost full: {n['name']}", f"{pct:.0f}% in use (threshold {thr}%).",
                                "warn", [("Node", n["name"]), (label, f"{pct:.0f}%")])

    def _guests(self, summary):
        for g in summary["guests"]:
            key = f"guest:{g['id']}"
            was = self.state.get(key)
            name = f"{g['name']} ({g['type']} {g['id']})"
            if self.ready and g["id"] not in self.ignore:
                if was is True and not g["running"]:
                    self.send(f"Stopped: {name}", f"On node {g['node']}.", "bad", ping=True)
                elif was is False and g["running"]:
                    self.send(f"Started: {name}", f"On node {g['node']}.", "ok")
            self.state[key] = g["running"]

    def _services(self, services):
        for s in services or []:
            key = "svc:" + s["name"]
            fails = self.counts.get(key, 0)
            fails = 0 if s["ok"] else fails + 1
            self.counts[key] = fails
            down = self.state.get(key + ":down", False)
            if fails >= 2 and not down:
                self.state[key + ":down"] = True
                if self.ready:
                    self.send(f"Service down: {s['name']}", "Two consecutive checks failed.", "bad", ping=True)
            elif s["ok"] and down:
                self.state[key + ":down"] = False
                if self.ready:
                    self.send(f"Service recovered: {s['name']}", "", "ok")

    def _daily(self, summary, backups, certs):
        if backups is not None:
            limit = time.time() - self.backup_hours * 3600
            old = []
            for g in summary["guests"]:
                if g["id"] in self.backup_ignore:
                    continue
                b = backups.get(g["id"])
                if not b or b["last"] < limit:
                    old.append(f"{g['name']} ({g['id']})" + ("" if b else " - never backed up"))
            if old:
                self.send("Outdated backups", "\n".join(old)[:3000], "warn")
        soon = [f"{c['name']}: {c['days']} days left" for c in certs or []
                if c.get("days") is not None and c["days"] < self.cert_days]
        if soon:
            self.send("Certificate expiring soon", "\n".join(soon), "warn", ping=True)
