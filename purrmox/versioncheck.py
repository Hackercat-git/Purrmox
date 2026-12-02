"""Ask GitHub which version is on the main branch, at most every six hours."""
import re
import threading
import time

import requests

REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
VERSION = re.compile(r"""__version__\s*=\s*["']([0-9]+(?:\.[0-9]+)*)["']""")


def parts(version):
    return tuple(int(x) for x in str(version).split("."))


def _download(repo):
    r = requests.get(f"https://raw.githubusercontent.com/{repo}/main/purrmox/__init__.py", timeout=6)
    r.raise_for_status()
    return r.text


class VersionCheck:
    def __init__(self, cfg, current, download=_download):
        c = cfg or {}
        self.repo = str(c.get("repo") or "")
        self.enabled = bool(c.get("check") and REPO.match(self.repo))
        self.current = current
        self.download = download
        self.latest = None
        self.checked = 0
        self._lock = threading.Lock()

    def refresh(self):
        with self._lock:
            if not self.enabled or time.time() - self.checked < 6 * 3600:
                return
            self.checked = time.time()
        try:
            found = VERSION.search(self.download(self.repo))
            self.latest = found.group(1) if found else None
        except requests.RequestException:
            self.checked = time.time() - 5.5 * 3600   # try again in half an hour

    def state(self):
        self.refresh()
        newer = bool(self.latest and parts(self.latest) > parts(self.current))
        return {"enabled": self.enabled, "current": self.current, "latest": self.latest, "newer": newer}
