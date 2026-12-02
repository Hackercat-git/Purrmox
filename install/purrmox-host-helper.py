#!/usr/bin/env python3
"""Runs on the Proxmox host as the forced command of the Purrmox SSH key.

Only the commands below exist; the request is read from SSH_ORIGINAL_COMMAND, every word is validated and nothing
is ever passed through a shell.

    ping                      check the connection
    units CT                  services and Docker containers inside a running container
    logs CT UNIT              last log lines of one of them
    restart CT UNIT           restart one of them (not in protected guests)
    update CT                 safety snapshot or backup, then apt upgrade, in the background (not in protected guests)
    job CT                    state and log of the last update
    upgrade                   install a newer Purrmox from its main branch, with automatic roll back
                              (only with "self_update": {"ct": 120, "repo": "owner/name"} in the settings)
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

CONFIG = "/etc/purrmox-helper.json"
UNIT = re.compile(r"^(docker:)?[A-Za-z0-9][A-Za-z0-9@_.-]{0,80}$")
CTID = re.compile(r"^[1-9]\d{2,8}$")
REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
VERSION = re.compile(r"""__version__\s*=\s*["']([0-9]+(?:\.[0-9]+)*)["']""")
ARGS = {"upgrade": 0, "ping": 0, "units": 1, "logs": 2, "restart": 2, "update": 1, "job": 1}


class Refused(Exception):
    pass


def parse(line):
    """Turn a request line into (command, container id or None, unit or None)."""
    words = (line or "").split()
    if not words or words[0] not in ARGS or len(words) != ARGS[words[0]] + 1:
        raise Refused("unknown command")
    ct = unit = None
    if len(words) > 1:
        if not CTID.match(words[1]):
            raise Refused("invalid container id")
        ct = int(words[1])
    if len(words) > 2:
        if not UNIT.match(words[2]):
            raise Refused("invalid service name")
        unit = words[2]
    return words[0], ct, unit


def run(argv, timeout=60):
    p = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       timeout=timeout)
    return p.returncode, p.stdout.decode("utf-8", "replace")


def fetch(url):
    with urllib.request.urlopen(url, timeout=15) as r:
        return r.read(20000).decode("utf-8", "replace")


class Helper:
    def __init__(self, cfg, runner=run, spawn=None, download=fetch):
        self.self_update = cfg.get("self_update") or {}
        self.download = download
        self.protected = {int(x) for x in cfg.get("protected") or []}
        self.storage = cfg.get("backup_storage") or ""
        self.logdir = cfg.get("logdir") or "/var/log/purrmox-helper"
        self.run = runner
        self.spawn = spawn or self._spawn

    def _inside(self, ct, *argv, timeout=60):
        return self.run(["pct", "exec", str(ct), "--", *argv], timeout=timeout)

    def _running(self, ct):
        code, out = self.run(["pct", "status", str(ct)])
        if code != 0:
            raise Refused("no such container on this node")
        if "running" not in out:
            raise Refused("container is not running")

    def handle(self, line):
        cmd, ct, unit = parse(line)
        if cmd == "ping":
            return {"ok": True}
        if cmd == "job":
            return self.job(ct)
        if cmd == "upgrade":
            return self.start_upgrade()
        if cmd in ("restart", "update") and ct in self.protected:
            raise Refused("this guest is protected")
        self._running(ct)
        if cmd == "units":
            return {"units": self.units(ct)}
        if cmd == "logs":
            if unit.startswith("docker:"):
                argv = ("docker", "logs", "--tail", "200", unit[7:])
            else:
                argv = ("journalctl", "-u", unit, "-n", "200", "--no-pager")
            return {"text": self._inside(ct, *argv)[1][-60000:]}
        if cmd == "restart":
            argv = ("docker", "restart", unit[7:]) if unit.startswith("docker:") else ("systemctl", "restart", unit)
            code, out = self._inside(ct, *argv, timeout=90)
            if code != 0:
                raise Refused(out.strip()[-300:] or "restart failed")
            return {"ok": True}
        if self.job(ct)["state"] == "running":
            raise Refused("an update is already running")
        if self._inside(ct, "sh", "-c", "command -v apt-get")[0] != 0:
            raise Refused("this container does not use apt")
        self._state(ct, "running", reset=True)
        self.spawn(ct)
        return {"ok": True}

    def start_upgrade(self):
        ct, repo = self.self_update.get("ct"), str(self.self_update.get("repo") or "")
        if not isinstance(ct, int) or not REPO.match(repo):
            raise Refused("upgrading Purrmox is not switched on")
        if self.job(ct)["state"] == "running":
            raise Refused("an update is already running")
        found = VERSION.search(self.download(f"https://raw.githubusercontent.com/{repo}/main/purrmox/__init__.py"))
        code, out = self._inside(ct, "/opt/purrmox/venv/bin/python", "-c", "import purrmox; print(purrmox.__version__)")
        if not found or code != 0:
            raise Refused("could not compare versions")
        number = lambda v: tuple(int(x) for x in v.strip().split("."))
        if number(found.group(1)) <= number(out.splitlines()[-1]):
            raise Refused("there is no newer version on the main branch")
        self._state(ct, "running", reset=True)
        self.spawn(ct, "--upgrade")
        return {"ok": True, "version": found.group(1)}

    def upgrade(self, ct):
        """The background part of ``upgrade``: keep a copy of the old installation and put it back on failure."""
        url = f"https://github.com/{self.self_update['repo']}/archive/refs/heads/main.tar.gz"
        venv = "/opt/purrmox/venv"

        def step(title, *argv, timeout=600):
            self._log(ct, "== " + title)
            code, out = self._inside(ct, *argv, timeout=timeout)
            self._log(ct, out[-3000:])
            return code == 0

        ok = False
        try:
            if (step("remove older copy", "rm", "-rf", venv + ".previous")
                    and step("copy current installation", "cp", "-a", venv, venv + ".previous")):
                ok = (step("install", venv + "/bin/pip", "install", "-q", "--force-reinstall", "--no-deps", url)
                      and step("dependencies", venv + "/bin/pip", "install", "-q", url)
                      and step("restart", "systemctl", "restart", "purrmox")
                      and step("wait", "sleep", "20")
                      and step("check", "systemctl", "is-active", "purrmox"))
                if not ok:
                    failed = venv + ".failed-" + time.strftime("%Y%m%d%H%M%S")
                    step("roll back: set failed copy aside", "mv", venv, failed)
                    step("roll back: restore", "cp", "-a", venv + ".previous", venv)
                    step("roll back: restart", "systemctl", "restart", "purrmox")
        except Exception as e:  # noqa: BLE001 - the job must always end with a state
            self._log(ct, f"{e.__class__.__name__}: {e}")
        self._state(ct, "ok" if ok else "failed")

    def units(self, ct):
        found = []
        code, out = self._inside(ct, "systemctl", "list-units", "--type=service", "--state=running,failed",
                                 "--no-legend", "--plain")
        for row in out.splitlines() if code == 0 else []:
            cols = row.split()
            if len(cols) >= 4 and UNIT.match(cols[0]):
                found.append({"name": cols[0], "state": cols[2]})
        code, out = self._inside(ct, "docker", "ps", "-a", "--format", "{{.Names}}|{{.State}}")
        for row in out.splitlines() if code == 0 else []:
            name, _, state = row.partition("|")
            if UNIT.match("docker:" + name):
                found.append({"name": "docker:" + name, "state": state})
        return found

    # --- updates -----------------------------------------------------------
    def _paths(self, ct):
        return os.path.join(self.logdir, f"update-{ct}.json"), os.path.join(self.logdir, f"update-{ct}.log")

    def _state(self, ct, state, reset=False):
        os.makedirs(self.logdir, mode=0o700, exist_ok=True)
        status, log = self._paths(ct)
        if reset:
            open(log, "w").close()
        with open(status, "w") as f:
            json.dump({"state": state, "ts": int(time.time())}, f)

    def _log(self, ct, text):
        with open(self._paths(ct)[1], "a", encoding="utf-8") as f:
            f.write(text + "\n")

    def job(self, ct):
        status, log = self._paths(ct)
        try:
            with open(status) as f:
                data = json.load(f)
        except (OSError, ValueError):
            return {"state": "none", "log": ""}
        if data["state"] == "running" and time.time() - data["ts"] > 3 * 3600:
            data["state"] = "failed"
        try:
            with open(log, encoding="utf-8", errors="replace") as f:
                data["log"] = f.read()[-6000:]
        except OSError:
            data["log"] = ""
        return data

    def _spawn(self, ct, kind="--job"):
        subprocess.Popen([sys.executable, os.path.abspath(__file__), kind, str(ct)], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def update(self, ct):
        """The background part of ``update``: never upgrade without a way back."""
        def step(title, argv, timeout):
            self._log(ct, "== " + title)
            code, out = self.run(argv, timeout=timeout)
            self._log(ct, out[-4000:])
            return code == 0

        apt = ["pct", "exec", str(ct), "--", "env", "DEBIAN_FRONTEND=noninteractive", "apt-get"]
        ok = False
        try:
            safe = step("snapshot", ["pct", "snapshot", str(ct), "pm_update_" + time.strftime("%Y%m%d_%H%M%S")], 600)
            if not safe and self.storage:
                safe = step(f"no snapshot possible, backup to {self.storage}",
                            ["vzdump", str(ct), "--storage", self.storage, "--mode", "snapshot",
                             "--compress", "zstd", "--remove", "0"], 3600)
            if not safe:
                self._log(ct, "Nothing was upgraded: no snapshot or backup could be made.")
            else:
                ok = (step("apt-get update", apt + ["update"], 600)
                      and step("apt-get upgrade", apt + ["-y", "-o", "Dpkg::Options::=--force-confdef",
                                                         "-o", "Dpkg::Options::=--force-confold", "upgrade"], 3600))
        except Exception as e:  # noqa: BLE001 - the job must always end with a state
            self._log(ct, f"{e.__class__.__name__}: {e}")
        self._state(ct, "ok" if ok else "failed")


def main():
    with open(CONFIG) as f:
        helper = Helper(json.load(f))
    if len(sys.argv) == 3 and sys.argv[1] in ("--job", "--upgrade"):
        (helper.update if sys.argv[1] == "--job" else helper.upgrade)(int(sys.argv[2]))
        return
    try:
        out = helper.handle(os.environ.get("SSH_ORIGINAL_COMMAND", ""))
    except Refused as e:
        out = {"error": str(e)}
    except subprocess.TimeoutExpired:
        out = {"error": "the command took too long"}
    print(json.dumps(out))


if __name__ == "__main__":
    main()
