"""Decides when a notification is sent, avoiding spam through thresholds and cooldowns."""
import time

from purrmox.alertsettings import AlertSettings
from purrmox.proxmox import disk_percent, mem_percent

RANK = {"info": 0, "ok": 1, "warn": 2, "bad": 3}
BUNDLE_OVER = 3


class Alerts:
    def __init__(self, notifier, cfg, history=None, settings=None):
        a = (cfg or {}).get("alerts") or {}
        self.n = notifier
        self.history = history
        self.apps_ready = False
        self.settings = settings or AlertSettings()
        self.controllable = lambda guest_id: False   # set by the app when power actions are enabled
        self.batch = None
        self.held = []
        self.seen_tasks = None
        self.forecast_days = a.get("disk_forecast_days", 14)
        self.temp_limit = a.get("temp_celsius", 85)
        self.disk_life = a.get("disk_life_percent", 20)
        self.restore_days = a.get("restore_test_days", 30)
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

    def send(self, title, text="", level="info", fields=None, ping=False, keys=(), critical=False, buttons=None):
        """Log the message and deliver it, unless it is muted. Quiet hours hold back everything that is not critical."""
        muted = self.settings.muted(keys)
        if self.history:
            self.history.add_event(title + (" (muted)" if muted else ""), text, level)
        if muted:
            return
        if not critical and self.settings.quiet():
            self.held.append((title, level))
            return
        message = (title, text, level, fields, ping, buttons)
        if self.batch is None:
            self._deliver(*message)
        else:
            self.batch.append(message)

    def _deliver(self, title, text, level, fields, ping, buttons):
        extra = {"buttons": buttons} if buttons else {}
        self.n.send(title, text, level, fields, ping, **extra)

    def begin(self):
        """Collect the messages of one check round so a large outage becomes a single message."""
        self.batch = []

    def flush(self):
        batch, self.batch = self.batch or [], None
        if self.settings.data["bundle"] and len(batch) > BUNDLE_OVER:
            level = max((m[2] for m in batch), key=lambda x: RANK.get(x, 0))
            self._deliver(f"{len(batch)} alerts", "\n".join(m[0] for m in batch)[:3000], level, None,
                          any(m[4] for m in batch), None)
        else:
            for m in batch:
                self._deliver(*m)

    def tick(self, summary, backups, apps=None, now=None):
        """Release messages held during quiet hours and send the morning summary."""
        if self.held and not self.settings.quiet(now):
            held, self.held = self.held, []
            level = max((m[1] for m in held), key=lambda x: RANK.get(x, 0))
            self._deliver(f"While it was quiet: {len(held)} alerts", "\n".join(m[0] for m in held)[:3000], level,
                          None, False, None)
        if summary and self.settings.summary_due(now):
            self._deliver("Morning summary", self.summary_text(summary, backups, apps, now), "info", None, False, None)

    def summary_text(self, summary, backups, apps=None, now=None):
        now = now or time.time()
        guests = summary["guests"]
        lines = [f"Guests running: {sum(g['running'] for g in guests)}/{len(guests)}"]
        down = [a["name"] for a in apps or [] if not a["ok"]]
        lines.append("Apps down: " + (", ".join(down) if down else "none"))
        for n in summary["nodes"]:
            lines.append(f"{n['name']}: storage {disk_percent(n):.0f}%, RAM {mem_percent(n):.0f}%")
        if backups is not None:
            limit = now - self.backup_hours * 3600
            old = [g["name"] for g in guests if g["running"] and g["id"] not in self.backup_ignore
                   and (g["id"] not in backups or backups[g["id"]]["last"] < limit)]
            lines.append("Running guests without a recent backup: " + (", ".join(old) if old else "none"))
        if self.history:
            count = sum(1 for e in self.history.events() if e["t"] > now - 86400 and e["level"] in ("bad", "warn"))
            lines.append(f"Warnings in the last 24 h: {count}")
        return "\n".join(lines)[:3000]

    def evaluate_tasks(self, failures):
        """Report backup tasks that failed since the previous check. The first call only records a baseline."""
        if failures is None:
            return
        if self.seen_tasks is None:
            self.seen_tasks = {f["upid"] for f in failures}
            return
        for f in failures:
            if f["upid"] not in self.seen_tasks:
                self.seen_tasks.add(f["upid"])
                keys = (f"guest:{f['guest']}",) if f.get("guest") else ()
                self.send(f"Backup failed: {f['target']}", f.get("reason") or f.get("status", ""), "bad", ping=True,
                          keys=keys)

    def evaluate_forecast(self, forecasts):
        for name, days in (forecasts or {}).items():
            if days is not None and days <= self.forecast_days and self._cool("forecast:" + name, 7 * 86400):
                self.send(f"Storage on {name} full in about {days} days", "Based on the growth of the last weeks.",
                          "warn")

    def evaluate_hardware(self, disks, temps):
        """Failing or worn disks (daily) and a processor that stays too hot for three checks."""
        for d in disks or []:
            key = f"smart:{d['node']}:{d['dev']}"
            if d["health"] not in ("PASSED", "OK", "UNKNOWN") and self._cool(key, 86400):
                self.send(f"Disk problem on {d['node']}: {d['dev']}", f"{d['model']}: SMART health {d['health']}.",
                          "bad", ping=True, critical=True)
            if d["life"] is not None and d["life"] <= self.disk_life and self._cool(key + ":life", 7 * 86400):
                self.send(f"Disk wearing out on {d['node']}: {d['dev']}", f"{d['model']}: {d['life']}% life left.",
                          "warn")
        for name, value in (temps or {}).items():
            key = "temp:" + name
            self.counts[key] = self.counts.get(key, 0) + 1 if value >= self.temp_limit else 0
            if self.counts[key] >= 3 and self._cool(key):
                self.send(f"{name} is hot: {value:.0f} C", f"Limit is {self.temp_limit} C.", "warn", ping=True)

    def evaluate_copies(self, copies):
        """Weekly reminder when a plain file copy has fallen behind its source."""
        for c in copies or []:
            missing = c["files"] - c["copied"]
            if missing > 0 and self._cool("copy:" + c["name"], 7 * 86400):
                self.send(f"Copy of {c['name']} is behind", f"{missing} of {c['files']} files are not in the copy.",
                          "warn")

    def evaluate_restore(self, now=None):
        if not self.restore_days:
            return
        age = self.settings.restore_age(now)
        if age >= self.restore_days and self._cool("restore", 7 * 86400):
            self.send("Time to test a restore", f"No restore test recorded for {age} days.", "info")

    def _buttons(self, guest_id, action):
        if not guest_id or not self.controllable(guest_id):
            return None
        label = "Start" if action == "start" else "Restart"
        return [(f"{label} {guest_id}", f"{action}:{guest_id}")]

    @staticmethod
    def _app_keys(a):
        return ("app:" + a["id"],) + ((f"guest:{a['guest']}",) if a.get("guest") else ())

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
                self.send(f"App down: {a['name']}", "Two consecutive checks failed.", "bad", ping=True,
                          keys=self._app_keys(a), buttons=self._buttons(a.get("guest"), "reboot"))
            elif a["ok"] and down:
                self.state[key + ":down"] = False
                self.send(f"App recovered: {a['name']}", "", "ok", keys=self._app_keys(a))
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
            self.send("Proxmox unreachable", error, "bad", ping=True, critical=True)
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
                self.send(f"Node offline: {n['name']}", "The node is no longer responding.", "bad", ping=True,
                            critical=True)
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
                    self.send(f"Stopped: {name}", f"On node {g['node']}.", "bad", ping=True, keys=(key,),
                              buttons=self._buttons(g["id"], "start"))
                elif was is False and g["running"]:
                    self.send(f"Started: {name}", f"On node {g['node']}.", "ok", keys=(key,))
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
                    self.send(f"Service down: {s['name']}", "Two consecutive checks failed.", "bad", ping=True,
                              keys=(key,))
            elif s["ok"] and down:
                self.state[key + ":down"] = False
                if self.ready:
                    self.send(f"Service recovered: {s['name']}", "", "ok", keys=(key,))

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
