"""Client for the small helper on the Proxmox host (see install/purrmox-host-helper.py)."""
import json
import re
import subprocess

WORD = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@_.:-]{0,90}$")


class HelperError(Exception):
    pass


class HostHelper:
    def __init__(self, cfg, runner=subprocess.run):
        c = cfg or {}
        self.enabled = bool(c.get("enabled") and c.get("host") and c.get("key"))
        self.host, self.key = c.get("host"), c.get("key")
        self.known_hosts = c.get("known_hosts")
        self.runner = runner

    def call(self, *words):
        words = [str(w) for w in words]
        if not self.enabled:
            raise HelperError("the host helper is not set up")
        if not all(WORD.match(w) for w in words):
            raise HelperError("invalid request")
        argv = ["ssh", "-i", self.key, "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
                "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes"]
        if self.known_hosts:
            argv += ["-o", f"UserKnownHostsFile={self.known_hosts}"]
        argv += [f"root@{self.host}", " ".join(words)]
        try:
            p = self.runner(argv, capture_output=True, text=True, errors="replace", timeout=120,
                            stdin=subprocess.DEVNULL)
            out = json.loads(p.stdout)
        except subprocess.TimeoutExpired:
            raise HelperError("the host did not answer in time") from None
        except (OSError, ValueError):
            raise HelperError("could not reach the host helper") from None
        if "error" in out:
            raise HelperError(str(out["error"]))
        return out
