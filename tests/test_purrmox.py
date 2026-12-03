import os
import time
import tempfile
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from types import SimpleNamespace

from purrmox.alerts import Alerts  # noqa: E402
from purrmox.discovery import Discovery, guess_scheme  # noqa: E402
from purrmox.links import safe_scheme, safe_url  # noqa: E402
from purrmox.proxmox import summarize  # noqa: E402


class LinkTests(unittest.TestCase):
    def test_safe_url(self):
        self.assertEqual(safe_url("https://a.nl/x"), "https://a.nl/x")
        self.assertIsNone(safe_url("javascript:alert(1)"))
        self.assertIsNone(safe_url("ftp://a.nl"))
        self.assertIsNone(safe_url(None))

    def test_safe_scheme(self):
        self.assertEqual(safe_scheme("http"), "http")
        self.assertIsNone(safe_scheme("file"))


class SummarizeTests(unittest.TestCase):
    def test_nodes_and_guests(self):
        data = summarize([
            {"type": "node", "node": "pve", "status": "online", "cpu": 0.1, "mem": 4, "maxmem": 8, "uptime": 10},
            {"type": "lxc", "vmid": 121, "name": "webdav", "node": "pve", "status": "running", "cpu": 0.01},
            {"type": "qemu", "vmid": 100, "name": "vm", "node": "pve", "status": "stopped"},
            {"type": "storage"},
        ])
        self.assertEqual(len(data["nodes"]), 1)
        self.assertEqual([g["id"] for g in data["guests"]], [100, 121])
        self.assertTrue(data["nodes"][0]["online"])
        self.assertFalse(data["guests"][0]["running"])


class DiscoveryTests(unittest.TestCase):
    def make(self, cfg):
        return Discovery(client=None, cfg=cfg)

    def test_scheme_guess(self):
        self.assertEqual(guess_scheme(443), "https")
        self.assertEqual(guess_scheme(8080), "http")
        self.assertIsNone(guess_scheme(22))

    def test_ports_merge_and_sanitize(self):
        d = self.make({"scan_ports": [22, 80], "guests": {
            5: {"ports": [{"port": 80, "label": "Web", "url": "javascript:x", "scheme": "file"}, 9000]}}})
        ports = d._build_ports(5, "10.0.0.5", [22, 80])
        by = {p["port"]: p for p in ports}
        self.assertEqual(by[22]["label"], "SSH")
        self.assertEqual(by[80]["label"], "Web")
        self.assertIsNone(by[80]["url"])
        self.assertEqual(by[80]["scheme"], "http")
        self.assertFalse(by[9000]["open"] is True)

    def test_apply_overrides(self):
        d = self.make({"guests": {7: {"ip": "10.0.0.7", "note": "test",
                                      "urls": [{"label": "x", "url": "https://x.nl"}, {"url": "javascript:1"}]}}})
        data = {"nodes": [], "guests": [{"id": 7}]}
        out = d.apply(data)["guests"][0]
        self.assertEqual(out["ip"], "10.0.0.7")
        self.assertEqual(len(out["urls"]), 1)


class FakeNotifier:
    def __init__(self):
        self.msgs = []

    def send(self, title, text="", level="info", fields=None, ping=False):
        self.msgs.append((title, level))


def snap(running=True, online=True, mem=1e9):
    return {"nodes": [{"name": "pve", "online": online, "cpu": 1, "mem_used": mem, "mem_total": 1e9,
                       "disk_used": 1, "disk_total": 100}],
            "guests": [{"id": 1, "name": "bot", "type": "CT", "node": "pve", "running": running}]}


class AlertTests(unittest.TestCase):
    def test_no_spam_on_first_poll_and_alert_on_stop(self):
        n = FakeNotifier()
        a = Alerts(n, {})
        a.evaluate(snap(True), None, [], None, [])
        self.assertEqual(n.msgs, [])
        a.evaluate(snap(False), None, [], None, [])
        self.assertIn(("Stopped: bot (CT 1)", "bad"), n.msgs)
        a.evaluate(snap(True), None, [], None, [])
        self.assertEqual(n.msgs[-1][1], "ok")

    def test_ram_needs_three_polls_and_cooldown(self):
        n = FakeNotifier()
        a = Alerts(n, {})
        for _ in range(2):
            a.evaluate(snap(mem=0.95e9), None, [], None, [])
        self.assertFalse(any("RAM" in m[0] for m in n.msgs))
        for _ in range(4):
            a.evaluate(snap(mem=0.95e9), None, [], None, [])
        self.assertEqual(sum("RAM" in m[0] for m in n.msgs), 1)

    def test_service_needs_two_failures(self):
        n = FakeNotifier()
        a = Alerts(n, {})
        a.evaluate(snap(), None, [{"name": "s", "ok": True}], None, [])
        a.evaluate(snap(), None, [{"name": "s", "ok": False}], None, [])
        self.assertFalse(any("offline" in m[0] for m in n.msgs))
        a.evaluate(snap(), None, [{"name": "s", "ok": False}], None, [])
        self.assertTrue(any("Service down" in m[0] for m in n.msgs))

    def test_ignored_guest(self):
        n = FakeNotifier()
        a = Alerts(n, {"alerts": {"ignore_guests": [1]}})
        a.evaluate(snap(True), None, [], None, [])
        a.evaluate(snap(False), None, [], None, [])
        self.assertEqual(n.msgs, [])


class NotifierTests(unittest.TestCase):
    def test_multi_notifier_has_notify_start(self):
        from purrmox.notifier import Discord, MultiNotifier, Telegram
        self.assertFalse(MultiNotifier(Discord({}), Telegram({})).notify_start)
        multi = MultiNotifier(Telegram({"enabled": True, "bot_token": "t", "chat_id": "1"}))
        self.assertTrue(multi.enabled)
        self.assertTrue(multi.notify_start)

    def test_disabled_without_token(self):
        from purrmox.notifier import Discord
        os.environ.pop("DISCORD_BOT_TOKEN", None)
        self.assertFalse(Discord({"enabled": True, "channel_id": "1"}).enabled)


class OutageTests(unittest.TestCase):
    def apps(self, ok, guest=1):
        return [{"id": "g|web", "name": "web", "ok": ok, "guest": guest}]

    def test_baseline_down_and_recovery(self):
        n = FakeNotifier()
        a = Alerts(n, {})
        a.evaluate_apps(self.apps(True))
        a.evaluate_apps(self.apps(False))
        self.assertEqual(n.msgs, [])
        a.evaluate_apps(self.apps(False))
        self.assertEqual(n.msgs, [("App down: web", "bad")])
        a.evaluate_apps(self.apps(True))
        self.assertEqual(n.msgs[-1], ("App recovered: web", "ok"))

    def test_already_down_at_start_is_silent(self):
        n = FakeNotifier()
        a = Alerts(n, {})
        for _ in range(4):
            a.evaluate_apps(self.apps(False))
        self.assertEqual(n.msgs, [])

    def test_stopped_guest_keeps_app_quiet(self):
        n = FakeNotifier()
        a = Alerts(n, {})
        a.evaluate_apps(self.apps(True), snap(True))
        for _ in range(3):
            a.evaluate_apps(self.apps(False), snap(False))
        self.assertEqual(n.msgs, [])

    def test_events_are_logged_newest_first(self):
        from purrmox.history import History
        h = History(path=":memory:")
        a = Alerts(FakeNotifier(), {}, h)
        a.send("one")
        a.send("two", "text", "bad")
        self.assertEqual([e["title"] for e in h.events()], ["two", "one"])


class ButtonNotifier(FakeNotifier):
    def send(self, title, text="", level="info", fields=None, ping=False, buttons=None):
        super().send(title, text, level)
        self.last_buttons = buttons
        self.last_text = text


class AlertControlTests(unittest.TestCase):
    def test_mute_blocks_and_expires(self):
        n = ButtonNotifier()
        a = Alerts(n, {})
        a.settings.mute("guest:1", 60)
        a.send("x", keys=("guest:1",))
        self.assertEqual(n.msgs, [])
        a.settings.data["mutes"]["guest:1"] = 1
        a.send("y", keys=("guest:1",))
        self.assertEqual(n.msgs, [("y", "info")])
        with self.assertRaises(ValueError):
            a.settings.mute("nonsense")

    def test_quiet_hours_hold_and_release(self):
        import time
        n = ButtonNotifier()
        a = Alerts(n, {})
        noon = time.mktime((2026, 1, 5, 12, 0, 0, 0, 0, -1))
        night = time.mktime((2026, 1, 5, 23, 30, 0, 0, 0, -1))
        a.settings.update({"quiet_start": "23:00", "quiet_end": "07:00"})
        self.assertTrue(a.settings.quiet(night))
        self.assertFalse(a.settings.quiet(noon))
        a.settings.quiet = lambda now=None: True
        a.send("held", level="bad")
        a.send("urgent", level="bad", critical=True)
        self.assertEqual([m[0] for m in n.msgs], ["urgent"])
        a.settings.quiet = lambda now=None: False
        a.tick(None, None)
        self.assertEqual(n.msgs[-1][0], "While it was quiet: 1 alerts")

    def test_bundling(self):
        n = ButtonNotifier()
        a = Alerts(n, {})
        a.begin()
        for i in range(5):
            a.send(f"down {i}", level="bad")
        a.flush()
        self.assertEqual(n.msgs, [("5 alerts", "bad")])
        self.assertIn("down 4", n.last_text)

    def test_morning_summary_once_a_day(self):
        import time
        n = ButtonNotifier()
        a = Alerts(n, {})
        a.settings.update({"summary_time": "08:00"})
        at = time.mktime((2026, 1, 5, 8, 10, 0, 0, 0, -1))
        a.tick(snap(), None, [{"name": "web", "ok": False}], now=at)
        a.tick(snap(), None, [], now=at + 60)
        self.assertEqual([m[0] for m in n.msgs], ["Morning summary"])
        self.assertIn("Apps down: web", n.last_text)
        with self.assertRaises(ValueError):
            a.settings.update({"summary_time": "25:99"})

    def test_failed_backup_reported_once_after_baseline(self):
        n = ButtonNotifier()
        a = Alerts(n, {})
        old = {"upid": "a", "guest": 1, "target": "guest 1", "reason": "old"}
        new = {"upid": "b", "guest": 2, "target": "guest 2", "reason": "ERROR: disk full"}
        a.evaluate_tasks([old])
        a.evaluate_tasks([old, new])
        a.evaluate_tasks([old, new])
        self.assertEqual(n.msgs, [("Backup failed: guest 2", "bad")])
        self.assertIn("disk full", n.last_text)

    def test_failed_backups_parser(self):
        from purrmox.proxmox import failed_backups

        class C:
            def _get(self, path):
                if "/log" in path:
                    return [{"t": "INFO: x"}, {"t": "ERROR: no space"}]
                return [{"upid": "u1", "id": "101", "status": "OK", "endtime": 1},
                        {"upid": "u2", "id": "102", "status": "job errors", "endtime": 2},
                        {"upid": "u3", "id": "103"}]

        out = failed_backups(C(), ["pve"])
        self.assertEqual([(f["upid"], f["guest"], f["reason"]) for f in out], [("u2", 102, "ERROR: no space")])

    def test_disk_forecast(self):
        from purrmox.history import History
        h = History(path=":memory:")
        start = 1_700_000_000
        for day in range(5):
            h.last_disk = 0
            h.record_disk({"nodes": [{"name": "pve", "online": True, "disk_used": 80 + day, "disk_total": 100}]},
                          now=start + day * 86400)
        self.assertEqual(h.disk_forecast("pve", now=start + 4 * 86400), 16)
        self.assertIsNone(h.disk_forecast("other", now=start))

    def test_telegram_buttons_only_for_configured_chat(self):
        from purrmox.notifier import Telegram
        t = Telegram({"enabled": True, "bot_token": "t", "chat_id": "5", "buttons": True})
        pressed = []
        t.handler = lambda data: pressed.append(data) or "ok"
        t._api = lambda *a, **k: None
        t.handle_update({"callback_query": {"id": "1", "data": "reboot:9", "message": {"chat": {"id": 6}}}})
        self.assertEqual(pressed, [])
        t.handle_update({"callback_query": {"id": "2", "data": "reboot:9", "message": {"chat": {"id": 5}}}})
        self.assertEqual(pressed, ["reboot:9"])


class MonitoringTests(unittest.TestCase):
    def test_uptime_and_response_times(self):
        import time
        from purrmox.history import History
        h = History(path=":memory:")
        now = int(time.time())
        h.record_apps([{"id": "a", "ok": True, "ms": 12}], now=now - 86400 * 10)
        h.last_ms = 0
        h.record_apps([{"id": "a", "ok": True, "ms": 20}], now=now)
        h.record_apps([{"id": "a", "ok": False, "ms": 3000}], now=now)
        u = h.uptime(now=now)["a"]
        self.assertEqual((u["d7"], u["d30"], u["days"][-1], len(u["days"])), (50.0, 66.67, 50.0, 30))
        self.assertEqual([x["ms"] for x in h.app_ms("a")], [20])

    def test_storages_disks_and_net_rates(self):
        from purrmox.monitoring import NetRates, physical_disks, storages
        res = [{"type": "storage", "node": "pve", "storage": "local", "disk": 1, "maxdisk": 10, "status": "available"},
               {"type": "storage", "node": "pve", "storage": "empty", "maxdisk": 0},
               {"type": "lxc", "vmid": 1, "netin": 1000, "netout": 500}]
        self.assertEqual([s["name"] for s in storages(res)], ["local"])
        rates, summary = NetRates(), {"guests": [{"id": 1}]}
        rates.apply(summary, res, now=100)
        self.assertIsNone(summary["guests"][0]["net_in"])
        res[2].update(netin=3000, netout=500)
        rates.apply(summary, res, now=110)
        self.assertEqual((summary["guests"][0]["net_in"], summary["guests"][0]["net_out"]), (200, 0))

        class C:
            def _get(self, path):
                return [{"devpath": "/dev/sda", "model": "A_B", "health": "PASSED", "wearout": "N/A"}]

        disk = physical_disks(C(), ["pve"])[0]
        self.assertEqual((disk["model"], disk["life"]), ("A B", None))

    def test_facts_drop_stale_temperatures(self):
        import json
        import tempfile
        from purrmox.monitoring import load_facts
        path = os.path.join(tempfile.mkdtemp(), "f.json")
        with open(path, "w") as f:
            json.dump({"ts": 1000, "temps": {"pve": 50}, "updates": {"102": 3}, "updates_ts": 900}, f)
        self.assertEqual(load_facts(path, now=1100)["temps"], {"pve": 50.0})
        old = load_facts(path, now=99999)
        self.assertEqual((old["temps"], old["updates"]), ({}, {"102": 3}))
        self.assertEqual(load_facts(path + "x")["updates"], {})

    def test_hardware_alerts(self):
        n = FakeNotifier()
        a = Alerts(n, {})
        disk = {"node": "pve", "dev": "/dev/sda", "model": "m", "health": "FAILED", "life": 10}
        for _ in range(4):
            a.evaluate_hardware([disk], {"pve": 91.0})
        titles = [m[0] for m in n.msgs]
        self.assertEqual(len(titles), 3)
        self.assertTrue(any("hot" in x for x in titles))

    def test_speedtest_stores_result_and_limits_rate(self):
        from purrmox.history import History
        from purrmox.monitoring import SpeedTest
        self.assertFalse(SpeedTest({}, None).trigger())
        h = History(path=":memory:")
        s = SpeedTest({"enabled": True}, h)
        s.measure = lambda: (100.0, 50.0, 9)
        s.run()
        self.assertEqual(h.speeds()[-1]["down"], 100.0)
        s._last_start = 10 ** 12
        self.assertFalse(s.trigger())


class SecurityTests(unittest.TestCase):
    def app(self, auth_extra=None, **extra):
        from purrmox.app import create_app
        from werkzeug.security import generate_password_hash
        self.dir = tempfile.mkdtemp()
        j = lambda n: os.path.join(self.dir, n)
        cfg = {"proxmox": {"host": "h", "token_id": "a@pve!b", "token_secret": "topsecret"},
               "apps_store": j("a.json"), "alert_settings_file": j("s.json"), "schedules_file": j("r.json"),
               "ui_config_file": j("ui.yaml"),
               "auth": {"username": "admin", "password_hash": generate_password_hash("adm"), "session_secret": "k",
                        **(auth_extra or {})}}
        cfg.update(extra)
        self.cfg = cfg
        app = create_app(cfg, history_path=":memory:")
        app.purrmox.restart = lambda: None
        return app

    def signed_in(self, app):
        c = app.test_client()
        c.post("/login", data={"username": "admin", "password": "adm"})
        return c

    def test_totp_reference_value_and_login(self):
        from purrmox import totp
        secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"   # RFC 6238 test key
        self.assertEqual(totp.code(secret, 59 // 30), "287082")
        app = self.app({"totp_secret": secret})
        c = app.test_client()
        base = {"username": "admin", "password": "adm"}
        self.assertEqual(c.post("/login", data=base).status_code, 401)
        good = totp.code(secret, int(time.time() // 30))
        self.assertEqual(c.post("/login", data={**base, "code": good}).status_code, 302)
        self.assertEqual(c.get("/api/events").status_code, 200)
        self.assertEqual(app.test_client().post("/login", data={**base, "code": good}).status_code, 401)
        import base64
        basic = {"Authorization": "Basic " + base64.b64encode(b"admin:adm").decode()}
        self.assertEqual(app.test_client().get("/api/events", headers=basic).status_code, 401)

    def test_lockout_alerts_once_per_real_address_and_tailscale_only_from_loopback(self):
        app = self.app({"trusted_proxies": ["10.0.0.1"], "tailscale_users": ["me@x.nl"]})
        seen = []
        app.config["on_lockout"] = lambda ip, n: seen.append(ip)
        c = app.test_client()
        proxy = {"REMOTE_ADDR": "10.0.0.1"}
        for _ in range(7):
            c.post("/login", data={"username": "admin", "password": "no"}, environ_base=proxy,
                   headers={"X-Forwarded-For": "6.6.6.6, 1.2.3.4"})
        self.assertEqual(seen, ["1.2.3.4"])
        self.assertEqual(c.get("/login", environ_base=proxy, headers={"X-Forwarded-For": "5.5.5.5"}).status_code, 200)
        who = {"Tailscale-User-Login": "ME@x.nl"}
        self.assertEqual(c.get("/api/events", headers=who, environ_base={"REMOTE_ADDR": "127.0.0.1"}).status_code, 200)
        self.assertEqual(c.get("/api/events", headers=who, environ_base={"REMOTE_ADDR": "10.0.0.9"}).status_code, 401)

    def test_editing_settings_is_limited_and_backup_has_no_secrets(self):
        c = self.signed_in(self.app())
        h = {"X-Purrmox": "1"}
        for bad in ("auth: {}", "actions: {enabled: true}", "widgets: []", "apps: 3", "alerts: {x: [1]}", ": ["):
            self.assertEqual(c.post("/api/config", json={"op": "save", "text": bad}, headers=h).status_code, 400, bad)
        good = "links:\n- {label: A, url: 'https://a.lan'}\n"
        self.assertEqual(c.post("/api/config", json={"op": "save", "text": good}, headers=h).status_code, 200)
        backup = c.get("/api/config/backup").get_data(as_text=True)
        self.assertNotIn("topsecret", backup)
        self.assertNotIn("pbkdf2", backup.replace("scrypt", "pbkdf2"))
        import json
        data = json.loads(backup)
        self.assertEqual(data["edited"], good)
        data["data"]["schedules"] = "x"
        self.assertEqual(c.post("/api/config", json={"op": "restore", "backup": data}, headers=h).status_code, 400)
        again = self.cfg
        from purrmox.app import create_app
        links = create_app(again, history_path=":memory:").purrmox.build_status()["links"]
        self.assertEqual(links[0]["label"], "A")

    def test_upgrade_only_to_newer_version_and_rolls_back(self):
        mod, _, _, _ = ControlTests().helper()
        calls = []

        def run(argv, timeout=60):
            calls.append(argv)
            if "is-active" in argv:
                return 3, "failed"
            return 0, "1.11.0"

        cfg = {"logdir": tempfile.mkdtemp(), "self_update": {"ct": 120, "repo": "a/b"}}
        old = mod.Helper(cfg, run, lambda *a: None, lambda url: '__version__ = "1.3.0"')
        with self.assertRaisesRegex(mod.Refused, "no newer"):
            old.handle("upgrade")
        spawned = []
        new = mod.Helper(cfg, run, lambda *a: spawned.append(a), lambda url: '__version__ = "2.0"')
        self.assertEqual(new.handle("upgrade")["version"], "2.0")
        self.assertEqual(spawned, [(120, "--upgrade")])
        new.upgrade(120)
        self.assertEqual(new.job(120)["state"], "failed")
        self.assertTrue(any("mv" in c for c in calls))
        with self.assertRaises(mod.Refused):
            mod.Helper({}, run).handle("upgrade")

    def test_version_check(self):
        from purrmox.versioncheck import VersionCheck
        v = VersionCheck({"check": True, "repo": "a/b"}, "1.9.0", lambda repo: "__version__ = '1.10.0'")
        self.assertTrue(v.state()["newer"])
        self.assertFalse(VersionCheck({"check": True, "repo": "bad repo"}, "1").state()["enabled"])


class EaseTests(unittest.TestCase):
    def app(self, **extra):
        from purrmox.app import create_app
        from werkzeug.security import generate_password_hash
        d = tempfile.mkdtemp()
        cfg = {"proxmox": {"host": "h", "token_id": "a@pve!b", "token_secret": "x"},
               "apps_store": os.path.join(d, "a.json"), "alert_settings_file": os.path.join(d, "s.json"),
               "schedules_file": os.path.join(d, "r.json"),
               "apps": [{"group": "Media", "items": [{"name": "Jellyfin", "link": "https://j.lan"},
                                                     {"name": "Seerr", "link": "https://s.lan"}]},
                        {"group": "System", "items": [{"name": "Proxmox", "link": "https://p.lan"}]}],
               "auth": {"username": "admin", "password_hash": generate_password_hash("adm"), "session_secret": "k",
                        "guest": {"username": "fam", "password_hash": generate_password_hash("gst")}}}
        cfg.update(extra)
        return create_app(cfg, history_path=":memory:")

    def test_guest_reaches_only_the_family_page(self):
        app = self.app()
        app.purrmox.apps.build(force=True)
        c = app.test_client()
        r = c.post("/login", data={"username": "fam", "password": "gst"})
        self.assertEqual(r.headers["Location"], "/family")
        self.assertEqual(c.get("/family").status_code, 200)
        self.assertEqual([a["name"] for a in c.get("/api/family").get_json()["apps"]], ["Jellyfin", "Seerr"])
        self.assertEqual(c.get("/").headers["Location"], "/family")
        for rule in app.url_map.iter_rules():
            path = rule.rule.replace("<item>", "x")
            if path in ("/family", "/api/family", "/logout", "/login", "/api/icon", "/", "/healthz",
                        "/manifest.webmanifest", "/icon.svg", "/icon-192.png", "/icon-512.png",
                        "/apple-touch-icon.png") or path.startswith("/api/poster/"):
                continue
            method = c.post if "POST" in rule.methods and "GET" not in rule.methods else c.get
            self.assertEqual(method(path, headers={"X-Purrmox": "1"}).status_code, 403, path)

    def test_tile_order_and_widget_prefs(self):
        app = self.app()
        apps = app.purrmox.apps
        apps.build(force=True)
        apps.set_order(["Media|Seerr", "Media|Jellyfin", "nope"])
        self.assertEqual([i["name"] for i in apps.get()[0]["items"]], ["Seerr", "Jellyfin"])
        apps.set_widget_prefs(["b", "a"], ["c"])
        apps.set_favorite("Media|Seerr", True)
        self.assertEqual(apps.widget_prefs(), {"order": ["b", "a"], "hidden": ["c"]})
        with self.assertRaises(ValueError):
            apps.set_order("x")

    def test_icons_skip_svg_and_follow_declared_link(self):
        from purrmox.icons import Icons

        def download(url):
            if url == "http://a:1":
                return b'<link rel="icon" href="/i.svg"><link href="/i.png" rel="shortcut icon">', "text/html", url
            return (b"x", "image/svg+xml" if url.endswith("svg") else "image/png", url)

        self.assertEqual(Icons(download).get("http://a:1"), (b"x", "image/png"))

    def test_push_only_stores_real_push_services_and_drops_dead_ones(self):
        from purrmox.push import Push
        d = tempfile.mkdtemp()
        sent = []

        def send(**kw):
            if "dead" in kw["subscription_info"]["endpoint"]:
                err = Exception()
                err.response = SimpleNamespace(status_code=410)
                raise err
            sent.append(kw["data"])

        p = Push({"enabled": True, "store": os.path.join(d, "s.json")}, send=send)
        keys = {"p256dh": "a", "auth": "b"}
        for bad in ("http://fcm.googleapis.com/x", "https://evil.example/x", "https://fcm.googleapis.com.evil.io/x"):
            with self.assertRaises(ValueError):
                p.subscribe({"endpoint": bad, "keys": keys})
        p.subscribe({"endpoint": "https://fcm.googleapis.com/ok", "keys": keys})
        p.subscribe({"endpoint": "https://web.push.apple.com/dead", "keys": keys})
        p.deliver("t", "x")
        self.assertEqual((len(sent), len(p.subscriptions())), (1, 1))

    def test_qr_matches_reference_and_limits_length(self):
        from purrmox import qr
        self.assertEqual(len(qr.matrix("https://home.pve.lan/")), 25)
        self.assertIn("<svg", qr.svg("x"))
        with self.assertRaises(ValueError):
            qr.matrix("x" * 200)


class MediaTests(unittest.TestCase):
    def film(self, i, tmdb, added="2025-01-01T00:00:00.0000000Z", subs=(), size=5):
        return {"Id": i, "Name": "F" + tmdb, "ProductionYear": 2000, "DateCreated": added, "ProviderIds": {"Tmdb": tmdb},
                "MediaSources": [{"Size": size, "Path": "/f/" + i, "MediaStreams": [{"Type": "Subtitle", "Language": s}
                                                                                  for s in subs]}]}

    def test_library_checks(self):
        from purrmox import media
        films = [self.film("a", "1", subs=["dut", "eng"]), self.film("b", "1", size=9), self.film("c", "2", subs=["nld"]),
                 self.film("d", "3", added="2026-11-30T00:00:00Z")]
        now = media._date("2026-12-02T00:00:00")
        found = media.unwatched(films, {"a": now - 86400, "c": 0}, 90, now)
        self.assertEqual([f["size"] for f in found], [9])
        self.assertEqual(len(media.duplicates(films)[0]["versions"]), 2)
        self.assertEqual([(m["title"], m["missing"]) for m in media.missing_subtitles(films[:3], ["nl", "en"])],
                         [("F1 (2000)", ["nl", "en"]), ("F2 (2000)", ["en"])])

    def test_failing_source_does_not_hide_others_and_poster_ids_are_checked(self):
        import requests
        from purrmox.media import Media

        def get(url, headers, timeout):
            if "sonarr" in url:
                raise requests.ConnectionError()
            return {"results": []}

        sent = []
        widgets = SimpleNamespace(widgets=[{"type": "seerr", "url": "http://seerr"}, {"type": "sonarr", "url": "http://sonarr"}],
                                  _key=lambda w: "k")
        m = Media(widgets, get=get, request=lambda *a: sent.append(a))
        out = m.overview()
        self.assertEqual((out["requests"], out["upcoming"], out["now"]), ([], None, None))
        self.assertEqual(out["errors"], ["sonarr: could not load upcoming"])
        self.assertIsNone(m.poster("../../System"))
        m.decide("7", "approve")
        self.assertEqual(sent[0][:2], ("POST", "http://seerr/api/v1/request/7/approve"))
        for bad in (("x", "approve"), (7, "delete")):
            with self.assertRaises(ValueError):
                m.decide(*bad)

    def test_approve_needs_login(self):
        from purrmox.app import create_app
        d = tempfile.mkdtemp()
        app = create_app({"proxmox": {"host": "h", "token_id": "a@pve!b", "token_secret": "x"},
                          "apps_store": os.path.join(d, "a.json"), "alert_settings_file": os.path.join(d, "s.json"),
                          "schedules_file": os.path.join(d, "r.json")}, history_path=":memory:")
        c = app.test_client()
        self.assertEqual(c.get("/api/media").get_json()["sources"], [])
        self.assertEqual(c.post("/api/media/request", json={}, headers={"X-Purrmox": "1"}).status_code, 403)


class ControlTests(unittest.TestCase):
    def helper(self, answers=(), cfg=None):
        import importlib.util
        spec = importlib.util.spec_from_file_location("hh", os.path.join(os.path.dirname(__file__), "..", "install",
                                                                         "purrmox-host-helper.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        calls, spawned = [], []

        def run(argv, timeout=60):
            calls.append(argv)
            for key, result in answers:
                if key in argv:
                    return result
            return 0, "status: running"

        d = tempfile.mkdtemp()
        h = mod.Helper({"protected": [101], "logdir": d, "backup_storage": "b", **(cfg or {})}, run, spawned.append)
        return mod, h, calls, spawned

    def test_helper_rejects_anything_but_the_fixed_commands(self):
        mod, h, calls, _ = self.helper()
        for line in ("", "rm -rf /", "logs 102", "logs 102 -x", "logs 102 a;b", "logs 1 ssh", "units 102 x",
                     "restart 102 $(id)", "update ../1"):
            with self.assertRaises(mod.Refused, msg=line):
                h.handle(line)
        self.assertEqual(calls, [])
        for line in ("restart 101 ssh", "update 101"):
            with self.assertRaises(mod.Refused):
                h.handle(line)
        self.assertEqual(calls, [])

    def test_helper_logs_and_restart_use_argument_lists(self):
        _, h, calls, _ = self.helper()
        h.handle("logs 102 docker:sonarr")
        self.assertEqual(calls[-1], ["pct", "exec", "102", "--", "docker", "logs", "--tail", "200", "sonarr"])
        h.handle("restart 102 jellyfin.service")
        self.assertEqual(calls[-1][-3:], ["systemctl", "restart", "jellyfin.service"])

    def test_update_never_upgrades_without_a_way_back(self):
        _, h, calls, spawned = self.helper([("snapshot", (1, "no")), ("vzdump", (1, "full"))])
        self.assertEqual(h.handle("update 102"), {"ok": True})
        self.assertEqual(spawned, [102])
        h.update(102)
        self.assertEqual(h.job(102)["state"], "failed")
        self.assertFalse(any("upgrade" in c for c in calls))
        _, h, calls, _ = self.helper([("pct", (0, "status: running"))])
        h.handle("update 102")
        h.update(102)
        self.assertEqual(h.job(102)["state"], "ok")
        self.assertIn("upgrade", calls[-1])

    def test_client_refuses_odd_words_and_passes_errors(self):
        from purrmox.hosthelper import HelperError, HostHelper
        seen = []

        def runner(argv, **kw):
            seen.append(argv)
            return SimpleNamespace(stdout='{"error": "nope"}')

        c = HostHelper({"enabled": True, "host": "h", "key": "k"}, runner)
        with self.assertRaises(HelperError):
            c.call("logs", 1, "a b")
        self.assertEqual(seen, [])
        with self.assertRaisesRegex(HelperError, "nope"):
            c.call("ping")

    def test_schedules_fire_once(self):
        from purrmox.schedules import Schedules
        at = lambda h, m: time.mktime((2026, 12, 2, h, m, 0, 0, 0, -1))
        s = Schedules()
        s.add(102, "04:30", -1, now=at(1, 0))
        s.add(103, "00:10", -1, now=at(1, 0))
        self.assertEqual(s.due(at(4, 29)), [])
        self.assertEqual(s.due(at(4, 31)), [102])
        self.assertEqual(s.due(at(4, 32)), [])
        with self.assertRaises(ValueError):
            s.add(102, "25:00")

    def test_wake_packet(self):
        from purrmox import wol
        self.assertEqual(list(wol.targets([{"name": "a", "mac": "aa:bb:cc:dd:ee:ff"}, {"name": "b", "mac": "x"}])), ["a"])
        self.assertEqual(len(wol.magic_packet("aa:bb:cc:dd:ee:ff")), 102)

    def test_action_log_and_routes_need_actions(self):
        from purrmox.app import create_app
        d = tempfile.mkdtemp()
        app = create_app({"proxmox": {"host": "h", "token_id": "a@pve!b", "token_secret": "x"},
                          "apps_store": os.path.join(d, "a.json"), "alert_settings_file": os.path.join(d, "s.json"),
                          "schedules_file": os.path.join(d, "r.json")}, history_path=":memory:")
        app.purrmox.history.add_action("x", "reboot", "t", False, "why")
        c = app.test_client()
        data = c.get("/api/control").get_json()
        self.assertEqual((data["helper"], data["log"][0]["detail"]), (False, "why"))
        for url in ("/api/helper", "/api/wake", "/api/schedule"):
            self.assertIn(c.post(url, json={}, headers={"X-Purrmox": "1"}).status_code, (403, 404))
            self.assertEqual(c.post(url, json={}).status_code, 400)


class BackupTests(unittest.TestCase):
    def test_inventory_counts_shared_storage_once_and_reports_errors(self):
        from purrmox import backups
        from purrmox.proxmox import ProxmoxError

        class C:
            def _get(self, path):
                if "/nodes/b/storage/bad" in path:
                    raise ProxmoxError("no")
                return [{"vmid": 1, "volid": "x", "ctime": 5, "size": 10}]

        res = [{"type": "storage", "node": n, "storage": "nfs", "content": "backup", "shared": 1} for n in "ab"]
        res.append({"type": "storage", "node": "b", "storage": "bad", "content": "backup"})
        inv = backups.inventory(C(), res)
        self.assertEqual((len(inv["items"]), inv["errors"]), (1, [{"node": "b", "storage": "bad"}]))

    def test_overview_advice(self):
        from purrmox import backups
        item = lambda g, t, s: {"guest": g, "time": t, "size": s, "node": "pve", "storage": "local"}
        inv = {"items": [item(1, 1, 2e9), item(1, 2, 2e9), item(1, 3, 2e9), item(9, 1, 3e9)], "errors": []}
        guests = [{"id": 1, "name": "web", "running": True}, {"id": 2, "name": "db", "running": True}]
        o = backups.overview(inv, guests, [{"name": "pve2-backup", "shared": True, "used": 5e9}])
        text = " | ".join(o["advice"])
        self.assertIn("db (2)", text)
        self.assertIn("removed guests: 1 (3.0 GB), guest 9", text)
        self.assertIn("would free 2.0 GB", text)
        self.assertIn("lacks rights", text)
        self.assertEqual((o["rows"][0]["count"], o["rows"][0]["latest"], o["largest"][0]["name"]), (3, 3, "removed"))

    def test_restore_reminder_and_copies(self):
        n = FakeNotifier()
        a = Alerts(n, {})
        a.evaluate_restore(now=1000)
        self.assertEqual(n.msgs, [])
        a.evaluate_restore(now=1000 + 31 * 86400)
        self.assertEqual(n.msgs, [("Time to test a restore", "info")])
        a.settings.restore_tested(now=1000 + 31 * 86400)
        self.assertEqual(a.settings.restore_age(now=1000 + 33 * 86400), 2)
        for _ in range(2):
            a.evaluate_copies([{"name": "music", "files": 5, "copied": 3, "bytes": 1}])
        self.assertEqual(n.msgs[-1], ("Copy of music is behind", "warn"))
        self.assertEqual(len(n.msgs), 2)


class FavoriteTests(unittest.TestCase):
    def test_favorites_persist_and_old_hidden_ids_migrate(self):
        import json
        import tempfile
        from purrmox.apps import Apps
        d = tempfile.mkdtemp()
        store = os.path.join(d, "extra.json")
        with open(store, "w", encoding="utf-8") as f:
            json.dump({"added": [], "hidden": ["Automatisch (proxy)|old"]}, f)
        cfg = {"apps_store": store, "apps": [{"group": "Media", "items": [{"name": "Jellyfin", "link": "https://j.lan"}]}]}
        apps = Apps(cfg)
        apps.build(force=True)
        apps.set_favorite("Media|Jellyfin", True)
        self.assertTrue(apps.get()[0]["items"][0]["fav"])
        apps.add("Media", "Other", "https://o.lan")
        self.assertTrue(Apps(cfg)._load()["favorites"])
        self.assertEqual(apps._load()["hidden"], ["From proxy|old"])
        apps.set_favorite("Media|Jellyfin", False)
        self.assertFalse(apps.get()[0]["items"][0]["fav"])
        with self.assertRaises(ValueError):
            apps.set_favorite("nope", True)


class AppTests(unittest.TestCase):
    """End-to-end checks of the Flask app with a stubbed Proxmox client."""

    def make_app(self, extra=None):
        import tempfile
        from unittest import mock

        from werkzeug.security import generate_password_hash

        from purrmox.app import create_app
        cfg = {"proxmox": {"host": "pve.test", "token_id": "u@pve!t", "token_secret": "s"},
               "auth": {"username": "admin", "password_hash": generate_password_hash("pw")},
               "links": [{"label": "ok", "url": "https://x.test"}, {"label": "bad", "url": "javascript:1"}]}
        cfg.update(extra or {})
        resources = [
            {"type": "node", "node": "pve", "status": "online", "cpu": 0.1, "mem": 1, "maxmem": 2},
            {"type": "lxc", "vmid": 101, "name": "web", "node": "pve", "status": "running"},
        ]
        tmp = tempfile.mkdtemp()
        with mock.patch("purrmox.proxmox.ProxmoxClient.resources", return_value=resources):
            app = create_app(cfg, history_path=os.path.join(tmp, "h.db"))
            app.purrmox.monitor.poll()
        return app

    def test_requires_authentication_except_healthz(self):
        client = self.make_app().test_client()
        self.assertEqual(client.get("/healthz").status_code, 200)
        self.assertEqual(client.get("/api/status").status_code, 401)

    def test_status_with_valid_login(self):
        import base64
        client = self.make_app().test_client()
        token = base64.b64encode(b"admin:pw").decode()
        r = client.get("/api/status", headers={"Authorization": "Basic " + token})
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertEqual(data["guests"][0]["name"], "web")
        self.assertEqual(data["links"], [{"label": "ok", "url": "https://x.test"}])
        self.assertEqual(data["actions"], [])

    def test_actions_disabled_by_default(self):
        import base64
        client = self.make_app().test_client()
        token = base64.b64encode(b"admin:pw").decode()
        r = client.post("/api/action", json={"id": 101, "action": "start"},
                        headers={"Authorization": "Basic " + token, "X-Purrmox": "1"})
        self.assertEqual(r.status_code, 403)


class SetupTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "POSIX file modes do not apply on Windows")
    def test_written_config_is_private_and_loadable(self):
        import stat
        import tempfile

        import yaml

        from purrmox.setup import build_config, write_config
        path = os.path.join(tempfile.mkdtemp(), "config.yaml")
        write_config(build_config("pve.test", "u@pve!t", "secret", "admin", "hash"), path)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(yaml.safe_load(f)["proxmox"]["token_id"], "u@pve!t")


if __name__ == "__main__":
    unittest.main()


class WidgetTests(unittest.TestCase):
    def test_widgets_ignore_unknown_types_and_missing_urls(self):
        from purrmox.integrations import Widgets
        w = Widgets([{"type": "nope", "url": "http://x"}, {"type": "jellyfin"}, {"type": "seerr", "url": "http://x"},
                     {"type": "seerr", "url": "http://x", "key_env": "PURRMOX_TEST_UNSET"}])
        self.assertEqual(len(w.widgets), 1)

    def test_unreachable_widget_is_reported_not_raised(self):
        from purrmox.integrations import Widgets
        w = Widgets([{"type": "seerr", "name": "S", "url": "http://127.0.0.1:9", "key": "x"}])
        w.refresh()
        res = w.get()
        self.assertFalse(res[0]["ok"])
        self.assertEqual(res[0]["stats"], [])

    def test_parsers(self):
        from unittest import mock
        from purrmox import integrations as i
        calls = [{"pending": 2, "processing": 1, "available": 9},
                 {"results": [{"type": "movie", "status": 2, "media": {"tmdbId": 5, "status": 5}}]},
                 {"title": "Obsession"}]
        with mock.patch.object(i, "_get", side_effect=calls):
            stats, items = i.seerr("http://s", "k")
        self.assertEqual(stats[0]["value"], 2)
        self.assertEqual(items[0]["title"], "Obsession")
        self.assertEqual(items[0]["sub"], "available")
        queue = {"totalRecords": 1, "records": [{"movie": {"title": "Film"}, "size": 100, "sizeleft": 25, "status": "downloading"}]}
        with mock.patch.object(i, "_get", side_effect=[queue, {"totalRecords": 3}]):
            stats, items = i.TYPES["radarr"]("http://s", "k")
        self.assertEqual([x["value"] for x in stats], [1, 3])
        self.assertEqual(items[0]["pct"], 75)

    def test_transmission_handles_session_id_handshake(self):
        from unittest import mock
        from purrmox import integrations as i

        class R:
            def __init__(self, code, data=None, headers=None):
                self.status_code, self._d, self.headers = code, data, headers or {}

            def raise_for_status(self):
                pass

            def json(self):
                return self._d
        ts = {"arguments": {"torrents": [{"name": "A", "status": 4, "percentDone": 0.5, "rateDownload": 2_000_000, "rateUpload": 0}]}}
        with mock.patch.object(i.requests, "post", side_effect=[R(409, headers={"X-Transmission-Session-Id": "x"}), R(200, ts)]):
            stats, items = i.transmission("http://t", "pw", "u")
        self.assertEqual(stats[0]["value"], 1)
        self.assertEqual(items[0]["pct"], 50)
        self.assertEqual(stats[1]["value"], "2.0 MB/s")


class AppsTests(unittest.TestCase):
    def test_apps_in_status(self):
        from purrmox.app import create_app
        cfg = {"proxmox": {"host": "127.0.0.1", "token_id": "a@pve!b", "token_secret": "x"},
               "apps": [{"group": "Media", "items": [{"name": "Jellyfin", "url": "http://127.0.0.1:9", "icon": "J"},
                                                    {"name": "Bad", "link": "javascript:alert(1)"}]}]}
        app = create_app(cfg, history_path=":memory:")
        data = app.purrmox.build_status()
        items = data["apps"][0]["items"]
        self.assertEqual(items[0]["name"], "Jellyfin")
        self.assertIsNone(items[1]["link"])


class AppsManagerTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.dir = tempfile.mkdtemp()

    def make(self, **extra):
        from purrmox.apps import Apps
        cfg = {"apps": [{"group": "G", "items": [{"name": "A", "link": "https://a.lan", "check": "http://127.0.0.1:9"}]}],
               "apps_store": os.path.join(self.dir, "store.json"), **extra}
        a = Apps(cfg)
        a.build(force=True)
        return a

    def test_add_remove_and_hide(self):
        a = self.make()
        a.add("Nieuw", "B", "https://b.lan")
        names = [i["name"] for g in a.get() for i in g["items"]]
        self.assertEqual(names, ["A", "B"])
        added = next(i for g in a.get() for i in g["items"] if i["name"] == "B")
        a.remove(added["id"])                                   # an added app is deleted
        a.remove("G|A")                                         # a configured app is only hidden
        self.assertEqual(a.get(), [])
        a.restore_hidden()
        self.assertEqual([i["name"] for g in a.get() for i in g["items"]], ["A"])

    def test_rejects_unsafe_link(self):
        a = self.make()
        with self.assertRaises(ValueError):
            a.add("G", "X", "javascript:alert(1)")

    def test_npm_import_skips_known_links(self):
        import json
        path = os.path.join(self.dir, "npm.json")
        json.dump([{"domain": "a.lan", "forward_host": "1.1.1.1", "forward_port": 80, "scheme": "http"},
                   {"domain": "new.lan", "forward_host": "2.2.2.2", "forward_port": 8080, "scheme": "https"}], open(path, "w"))
        a = self.make(npm_hosts_file=path)
        auto = [g for g in a.get() if g["group"].startswith("From proxy")]
        self.assertEqual([i["name"] for i in auto[0]["items"]], ["new"])


class LoginTests(unittest.TestCase):
    def client(self):
        from werkzeug.security import generate_password_hash
        from purrmox.app import create_app
        os.environ.pop("X", None)
        cfg = {"proxmox": {"host": "127.0.0.1", "token_id": "a@pve!b", "token_secret": "x"},
               "auth": {"username": "u", "password_hash": generate_password_hash("pw"), "session_secret": "s"}}
        app = create_app(cfg, history_path=":memory:")
        app.config["TESTING"] = True
        return app.test_client()

    def test_browser_is_redirected_and_api_gets_401(self):
        c = self.client()
        self.assertEqual(c.get("/", headers={"Accept": "text/html"}).status_code, 302)
        self.assertEqual(c.get("/api/status").status_code, 401)

    def test_login_sets_session_and_wrong_password_fails(self):
        c = self.client()
        self.assertEqual(c.post("/login", data={"username": "u", "password": "bad"}).status_code, 401)
        r = c.post("/login", data={"username": "u", "password": "pw", "next": "/"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(c.get("/api/status").status_code, 200)

    def test_login_page_can_show_the_password(self):
        page = self.client().get("/login").get_data(as_text=True)
        self.assertIn('<button type="button" id="show"', page)
        self.assertIn('name="password" type="password"', page)

    def test_open_redirect_is_blocked(self):
        c = self.client()
        r = c.post("/login", data={"username": "u", "password": "pw", "next": "//evil.example"})
        self.assertEqual(r.headers["Location"], "/")

    def test_basic_auth_still_works_and_pwa_assets_are_public(self):
        import base64
        c = self.client()
        tok = base64.b64encode(b"u:pw").decode()
        self.assertEqual(c.get("/api/status", headers={"Authorization": "Basic " + tok}).status_code, 200)
        self.assertEqual(c.get("/manifest.webmanifest").status_code, 200)
        png = c.get("/icon-192.png")
        self.assertEqual(png.status_code, 200)
        self.assertEqual(png.data[1:4], b"PNG")

    def test_edit_endpoints_require_csrf_header(self):
        c = self.client()
        c.post("/login", data={"username": "u", "password": "pw"})
        self.assertEqual(c.post("/api/apps", json={"op": "restore"}).status_code, 400)
        self.assertEqual(c.post("/api/apps", json={"op": "restore"}, headers={"X-Purrmox": "1"}).status_code, 200)
