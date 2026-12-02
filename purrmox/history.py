"""CPU and memory history stored in SQLite (standard library only)."""
import sqlite3
import threading
import time

from purrmox.proxmox import disk_percent, mem_percent


class History:
    """Record periodic samples per node and guest and return down-sampled series."""

    def __init__(self, path="history.db", retention_days=7, interval=60):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.Lock()
        self.retention = retention_days * 86400
        self.interval = interval
        self.last_record = 0
        self.last_host_record = 0
        self.last_prune = 0
        self.last_disk = 0
        self.last_ms = 0
        with self.lock:
            self.conn.execute("CREATE TABLE IF NOT EXISTS samples "
                              "(ts INTEGER, kind TEXT, name TEXT, cpu REAL, mem REAL)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx ON samples(kind, name, ts)")
            self.conn.execute("CREATE TABLE IF NOT EXISTS disk (ts INTEGER, name TEXT, pct REAL)")
            self.conn.execute("CREATE TABLE IF NOT EXISTS uptime (day TEXT, id TEXT, up INTEGER, total INTEGER, "
                              "PRIMARY KEY (day, id))")
            self.conn.execute("CREATE TABLE IF NOT EXISTS appms (ts INTEGER, id TEXT, ms INTEGER)")
            self.conn.execute("CREATE TABLE IF NOT EXISTS speed (ts INTEGER, down REAL, up REAL, ping REAL)")
            self.conn.execute("CREATE TABLE IF NOT EXISTS events (ts INTEGER, level TEXT, title TEXT, text TEXT)")
            self.conn.execute("CREATE TABLE IF NOT EXISTS actions "
                              "(ts INTEGER, source TEXT, action TEXT, target TEXT, ok INTEGER, detail TEXT)")
            self.conn.commit()

    def add_action(self, source, action, target, ok=True, detail="", keep_days=180):
        now = int(time.time())
        with self.lock:
            self.conn.execute("INSERT INTO actions VALUES (?,?,?,?,?,?)",
                              (now, source[:40], action[:60], target[:120], int(ok), str(detail)[:300]))
            self.conn.execute("DELETE FROM actions WHERE ts < ?", (now - keep_days * 86400,))
            self.conn.commit()

    def actions(self, limit=100):
        with self.lock:
            rows = self.conn.execute("SELECT ts, source, action, target, ok, detail FROM actions "
                                     "ORDER BY ts DESC, rowid DESC LIMIT ?", (limit,)).fetchall()
        return [dict(zip(("ts", "source", "action", "target", "ok", "detail"), r)) for r in rows]

    def record_apps(self, apps, now=None):
        """Count every check per day for the uptime figures and keep a response time sample every five minutes."""
        now = int(now or time.time())
        if not apps:
            return
        day = time.strftime("%Y-%m-%d", time.localtime(now))
        with self.lock:
            for a in apps:
                self.conn.execute("INSERT OR IGNORE INTO uptime VALUES (?,?,0,0)", (day, a["id"]))
                self.conn.execute("UPDATE uptime SET up=up+?, total=total+1 WHERE day=? AND id=?",
                                  (1 if a["ok"] else 0, day, a["id"]))
            if now - self.last_ms >= 295:
                self.conn.executemany("INSERT INTO appms VALUES (?,?,?)",
                                      [(now, a["id"], a["ms"]) for a in apps if a["ok"] and a.get("ms") is not None])
                self.conn.execute("DELETE FROM appms WHERE ts < ?", (now - 7 * 86400,))
                self.conn.execute("DELETE FROM uptime WHERE day < ?",
                                  (time.strftime("%Y-%m-%d", time.localtime(now - 60 * 86400)),))
                self.last_ms = now
            self.conn.commit()

    def uptime(self, now=None, days=30):
        """Per app: uptime over 7 and 30 days and one percentage (or None) per day, oldest first."""
        now = int(now or time.time())
        names = [time.strftime("%Y-%m-%d", time.localtime(now - i * 86400)) for i in range(days - 1, -1, -1)]
        with self.lock:
            rows = self.conn.execute("SELECT day, id, up, total FROM uptime WHERE day>=?", (names[0],)).fetchall()
        per = {}
        for day, iid, up, total in rows:
            per.setdefault(iid, {})[day] = (up, total)
        out = {}
        for iid, found in per.items():
            def share(selected):
                up = sum(found[d][0] for d in selected if d in found)
                total = sum(found[d][1] for d in selected if d in found)
                return round(100 * up / total, 2) if total else None
            out[iid] = {"d7": share(names[-7:]), "d30": share(names), "days": [share([d]) for d in names]}
        return out

    def app_ms(self, iid, hours=24):
        with self.lock:
            rows = self.conn.execute("SELECT ts, ms FROM appms WHERE id=? AND ts>=? ORDER BY ts",
                                     (iid, int(time.time()) - hours * 3600)).fetchall()
        return [{"t": t, "ms": ms} for t, ms in rows]

    def add_speed(self, down, up, ping, keep_days=90):
        now = int(time.time())
        with self.lock:
            self.conn.execute("INSERT INTO speed VALUES (?,?,?,?)", (now, down, up, ping))
            self.conn.execute("DELETE FROM speed WHERE ts < ?", (now - keep_days * 86400,))
            self.conn.commit()

    def speeds(self, limit=60):
        """The newest results, oldest first."""
        with self.lock:
            rows = self.conn.execute("SELECT ts, down, up, ping FROM speed ORDER BY ts DESC, rowid DESC LIMIT ?",
                                     (limit,)).fetchall()
        return [{"t": r[0], "down": r[1], "up": r[2], "ping": r[3]} for r in reversed(rows)]

    def record_disk(self, summary, now=None, keep_days=60):
        """Store node storage use once an hour, kept longer than the other samples for the forecast."""
        now = int(now or time.time())
        if now - self.last_disk < 3600:
            return
        rows = [(now, n["name"], disk_percent(n)) for n in summary["nodes"] if n["online"] and n.get("disk_total")]
        with self.lock:
            self.conn.executemany("INSERT INTO disk VALUES (?,?,?)", rows)
            self.conn.execute("DELETE FROM disk WHERE ts < ?", (now - keep_days * 86400,))
            self.conn.commit()
        self.last_disk = now

    def disk_forecast(self, name, now=None, window_days=14, min_hours=48):
        """Days until the storage is full (linear trend), or None when unknown, not growing or over a year away."""
        now = int(now or time.time())
        with self.lock:
            rows = self.conn.execute("SELECT ts, pct FROM disk WHERE name=? AND ts>=? ORDER BY ts",
                                     (name, now - window_days * 86400)).fetchall()
        if len(rows) < 3 or rows[-1][0] - rows[0][0] < min_hours * 3600:
            return None
        mx = sum(r[0] for r in rows) / len(rows)
        my = sum(r[1] for r in rows) / len(rows)
        var = sum((r[0] - mx) ** 2 for r in rows)
        slope = sum((r[0] - mx) * (r[1] - my) for r in rows) / var * 86400   # percent per day
        if slope <= 0.01:
            return None
        days = (100 - rows[-1][1]) / slope
        return max(0, round(days)) if days <= 365 else None

    def record(self, summary):
        """Store one sample per online node and running guest, at most once per interval."""
        now = int(time.time())
        if now - self.last_record < self.interval - 5:
            return
        rows = [(now, "node", n["name"], n["cpu"], mem_percent(n)) for n in summary["nodes"] if n["online"]]
        rows += [(now, "guest", str(g["id"]), g["cpu"], mem_percent(g)) for g in summary["guests"] if g["running"]]
        with self.lock:
            self.conn.executemany("INSERT INTO samples VALUES (?,?,?,?,?)", rows)
            if now - self.last_prune > 3600:
                self.conn.execute("DELETE FROM samples WHERE ts < ?", (now - self.retention,))
                self.last_prune = now
            self.conn.commit()
        self.last_record = now

    def record_hosts(self, hosts):
        """Store one sample per online agent host, at most once per interval."""
        now = int(time.time())
        if now - self.last_host_record < self.interval - 5:
            return
        rows = [(now, "host", h["id"], h["cpu"], mem_percent(h)) for h in hosts if h.get("online")]
        if rows:
            with self.lock:
                self.conn.executemany("INSERT INTO samples VALUES (?,?,?,?,?)", rows)
                self.conn.commit()
        self.last_host_record = now

    def add_event(self, title, text="", level="info", keep_days=30):
        """Store one alert message and drop messages older than ``keep_days``."""
        now = int(time.time())
        with self.lock:
            self.conn.execute("INSERT INTO events VALUES (?,?,?,?)", (now, level, title[:250], text[:1000]))
            self.conn.execute("DELETE FROM events WHERE ts < ?", (now - keep_days * 86400,))
            self.conn.commit()

    def events(self, limit=100):
        """Newest alert messages first."""
        with self.lock:
            rows = self.conn.execute("SELECT ts, level, title, text FROM events ORDER BY ts DESC, rowid DESC LIMIT ?",
                                     (limit,)).fetchall()
        return [{"t": r[0], "level": r[1], "title": r[2], "text": r[3]} for r in rows]

    def series(self, kind, name, hours=24, points=96):
        """Return averaged samples for the given entity, bucketed into at most ``points`` points."""
        hours = max(1, min(int(hours), self.retention // 3600))
        now = int(time.time())
        since = now - hours * 3600
        with self.lock:
            rows = self.conn.execute("SELECT ts, cpu, mem FROM samples WHERE kind=? AND name=? AND ts>=? ORDER BY ts",
                                     (kind, str(name), since)).fetchall()
        # Start at the first sample so a young series is not squeezed into a single 15 minute bucket.
        start = max(since, rows[0][0]) if rows else since
        bucket = max(1, (now - start) / points)
        groups = {}
        for ts, cpu, mem in rows:
            groups.setdefault(int((ts - start) / bucket), []).append((ts, cpu, mem))
        out = []
        for key in sorted(groups):
            g = groups[key]
            out.append({"t": g[len(g) // 2][0],
                        "cpu": round(sum(x[1] for x in g) / len(g), 1),
                        "mem": round(sum(x[2] for x in g) / len(g), 1)})
        return out
