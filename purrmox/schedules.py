"""Planned reboots of guests, daily or on one weekday."""
import json
import os
import threading
import time

from purrmox.alertsettings import CLOCK


class Schedules:
    def __init__(self, path=None):
        self.path = path
        self._lock = threading.Lock()
        self.items = []
        if path:
            try:
                with open(path, encoding="utf-8") as f:
                    self.items = [i for i in json.load(f) if isinstance(i, dict)]
            except (OSError, ValueError, TypeError):
                pass

    def _save(self):
        if not self.path:
            return
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.items, f, indent=1)
        os.replace(tmp, self.path)

    def list(self):
        with self._lock:
            return [dict(i) for i in self.items]

    def add(self, guest, at, day=-1, now=None):
        """``day`` is -1 for every day or 0 (Monday) to 6."""
        guest, day = int(guest), int(day)
        if not CLOCK.match(str(at)) or not -1 <= day <= 6:
            raise ValueError("choose a time like 04:30 and a valid day")
        with self._lock:
            if len(self.items) >= 20:
                raise ValueError("too many schedules")
            item = {"id": max((i["id"] for i in self.items), default=0) + 1, "guest": guest, "time": at,
                    "day": day, "last": ""}
            # created after today's time: do not fire for today any more
            t = time.localtime(now)
            if time.strftime("%H:%M", t) >= at:
                item["last"] = time.strftime("%Y-%m-%d", t)
            self.items.append(item)
            self._save()

    def remove(self, sid):
        with self._lock:
            self.items = [i for i in self.items if i["id"] != int(sid)]
            self._save()

    def due(self, now=None):
        """Guests to reboot now; each schedule fires once a day, within ten minutes after its time."""
        t = time.localtime(now)
        today = time.strftime("%Y-%m-%d", t)
        out = []
        with self._lock:
            for i in self.items:
                late = t.tm_hour * 60 + t.tm_min - (int(i["time"][:2]) * 60 + int(i["time"][3:]))
                if i["last"] != today and i["day"] in (-1, t.tm_wday) and 0 <= late < 10:
                    i["last"] = today
                    out.append(i["guest"])
            if out:
                self._save()
        return out
