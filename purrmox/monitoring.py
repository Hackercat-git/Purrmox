"""Extra monitoring: storages, physical disks, network rates, facts exported by the host and a speed test."""
import json
import threading
import time

import requests

from purrmox.proxmox import ProxmoxError

SPEED_URL = "https://speed.cloudflare.com"


def storages(resources):
    """One entry per node and storage that reports a size."""
    out = []
    for r in resources or []:
        if r.get("type") == "storage" and r.get("maxdisk"):
            out.append({"node": r.get("node"), "name": r.get("storage"), "used": r.get("disk", 0),
                        "total": r.get("maxdisk"), "online": r.get("status") in (None, "available"),
                        "shared": bool(r.get("shared"))})
    return sorted(out, key=lambda s: (s["node"] or "", s["name"] or ""))


def physical_disks(client, nodes):
    """SMART health and remaining life of the physical disks, or None if the token may not read them."""
    out, seen = [], False
    for node in nodes:
        try:
            items = client._get(f"/nodes/{node}/disks/list")
        except ProxmoxError:
            continue
        seen = True
        for d in items or []:
            wear = d.get("wearout")
            out.append({"node": node, "dev": d.get("devpath"), "model": str(d.get("model") or "?").replace("_", " "),
                        "size": d.get("size", 0), "type": d.get("type"), "health": d.get("health") or "UNKNOWN",
                        "life": wear if isinstance(wear, (int, float)) else None})
    return out if seen else None


class NetRates:
    """Turn the cumulative traffic counters of guests into bytes per second."""

    def __init__(self):
        self.last = {}

    def apply(self, summary, resources, now=None):
        now = now or time.time()
        counters = {r.get("vmid"): (r.get("netin", 0), r.get("netout", 0)) for r in resources or []
                    if r.get("type") in ("lxc", "qemu")}
        for g in summary["guests"]:
            cur = counters.get(g["id"])
            prev = self.last.get(g["id"])
            g["net_in"] = g["net_out"] = None
            if cur and prev and now > prev[0] and cur[0] >= prev[1] and cur[1] >= prev[2]:
                g["net_in"] = round((cur[0] - prev[1]) / (now - prev[0]))
                g["net_out"] = round((cur[1] - prev[2]) / (now - prev[0]))
            if cur:
                self.last[g["id"]] = (now, cur[0], cur[1])


def load_facts(path, now=None, max_age=1800):
    """Facts written by ``install/pve-host-facts.sh``: temperatures (only when fresh) and pending updates."""
    empty = {"temps": {}, "updates": {}, "updates_ts": None, "copies": [], "copies_ts": None}
    if not path:
        return empty
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        temps = {str(k): float(v) for k, v in (d.get("temps") or {}).items()}
        fresh = (now or time.time()) - float(d.get("ts", 0)) <= max_age
        updates = {str(k): int(v) for k, v in (d.get("updates") or {}).items()}
        copies = [{"name": str(c["name"]), "files": int(c["files"]), "copied": int(c["copied"]), "bytes": int(c["bytes"])}
                  for c in d.get("copies") or []]
        return {"temps": temps if fresh else {}, "updates": updates, "updates_ts": d.get("updates_ts"),
                "copies": copies, "copies_ts": d.get("copies_ts")}
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return empty


class SpeedTest:
    """Download, upload and latency against Cloudflare's public speed test endpoint."""

    def __init__(self, cfg, history):
        cfg = cfg or {}
        self.enabled = bool(cfg.get("enabled"))
        self.interval = max(1, cfg.get("interval_hours", 12)) * 3600
        self.down_bytes = int(cfg.get("download_mb", 25)) * 1_000_000
        self.up_bytes = int(cfg.get("upload_mb", 10)) * 1_000_000
        self.history = history
        self.running = False
        self.error = None
        self._last_start = 0
        self._lock = threading.Lock()

    def measure(self):
        with requests.Session() as s:   # the first request pays for DNS and TLS, the second one is the latency
            s.get(f"{SPEED_URL}/__down?bytes=0", timeout=10).raise_for_status()
            start = time.time()
            s.get(f"{SPEED_URL}/__down?bytes=0", timeout=10).raise_for_status()
            ping = (time.time() - start) * 1000
        start, size = time.time(), 0
        with requests.get(f"{SPEED_URL}/__down?bytes={self.down_bytes}", stream=True, timeout=30) as r:
            r.raise_for_status()
            for chunk in r.iter_content(65536):
                size += len(chunk)
        down = size * 8 / max(0.001, time.time() - start) / 1e6
        start = time.time()
        requests.post(f"{SPEED_URL}/__up", data=bytes(self.up_bytes), timeout=60).raise_for_status()
        up = self.up_bytes * 8 / max(0.001, time.time() - start) / 1e6
        return round(down, 1), round(up, 1), round(ping)

    def run(self):
        try:
            self.history.add_speed(*self.measure())
            self.error = None
        except requests.RequestException as e:
            self.error = e.__class__.__name__
        finally:
            self.running = False

    def trigger(self, min_gap=60):
        """Start a measurement in the background. False if one is running or the previous one was just started."""
        with self._lock:
            if not self.enabled or self.running or time.time() - self._last_start < min_gap:
                return False
            self.running, self._last_start = True, time.time()
        threading.Thread(target=self.run, daemon=True).start()
        return True

    def start(self):
        if self.enabled:
            threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        time.sleep(120)
        while True:
            last = self.history.speeds(1)
            if not last or time.time() - last[-1]["t"] >= self.interval:
                self.trigger()
            time.sleep(900)

    def get(self):
        return {"enabled": self.enabled, "running": self.running, "error": self.error,
                "results": self.history.speeds(60) if self.enabled else []}
