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
        with self.lock:
            self.conn.execute("CREATE TABLE IF NOT EXISTS samples "
                              "(ts INTEGER, kind TEXT, name TEXT, cpu REAL, mem REAL)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx ON samples(kind, name, ts)")
            self.conn.execute("CREATE TABLE IF NOT EXISTS disk (ts INTEGER, name TEXT, pct REAL)")
            self.conn.execute("CREATE TABLE IF NOT EXISTS events (ts INTEGER, level TEXT, title TEXT, text TEXT)")
            self.conn.commit()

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
