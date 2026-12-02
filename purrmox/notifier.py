"""Discord notifications via a bot (REST API). The token is read from the environment or config."""
import os
import queue
import sys
import threading
import time
from datetime import datetime, timezone

import requests

from purrmox import __version__

API = "https://discord.com/api/v10"
COLORS = {"info": 0x4C9AFF, "ok": 0x3FB950, "warn": 0xE3B341, "bad": 0xF85149}
USER_AGENT = f"Purrmox (https://github.com/Hackercat-git/Purrmox, {__version__})"


class Discord:
    def __init__(self, cfg):
        cfg = cfg or {}
        self.token = os.environ.get("DISCORD_BOT_TOKEN") or cfg.get("bot_token") or ""
        self.channel_id = str(cfg.get("channel_id") or "")
        self.guild_id = str(cfg.get("guild_id") or "")
        self.mention_user = str(cfg.get("mention_user_id") or "")
        self.notify_start = bool(cfg.get("notify_start", True))
        self.enabled = bool(cfg.get("enabled") and self.token and self.channel_id)
        self.q = queue.Queue()
        self.last_error = None

    def _headers(self):
        return {"Authorization": f"Bot {self.token}", "Content-Type": "application/json",
                "User-Agent": USER_AGENT}

    def start(self):
        if self.enabled:
            threading.Thread(target=self._worker, daemon=True).start()

    def send(self, title, text="", level="info", fields=None, ping=False, buttons=None):
        """Queue a message; it is delivered by a background worker. Buttons are only supported by Telegram."""
        if self.enabled:
            self.q.put((title, text, level, fields or [], ping))

    def _log(self, msg):
        self.last_error = msg
        print(f"[discord] {msg}", file=sys.stderr)

    def _verify(self):
        """Ensure the channel belongs to the expected guild, so alerts never go to the wrong place."""
        try:
            r = requests.get(f"{API}/channels/{self.channel_id}", headers=self._headers(), timeout=8)
            if r.status_code != 200:
                self._log(f"channel not accessible (HTTP {r.status_code}); notifications disabled")
                return False
            if self.guild_id and str(r.json().get("guild_id")) != self.guild_id:
                self._log("channel does not belong to the configured guild; notifications disabled")
                return False
            return True
        except requests.RequestException as e:
            self._log(f"verification failed: {e.__class__.__name__}")
            return False

    def _worker(self):
        if not self._verify():
            self.enabled = False
            return
        while True:
            item = self.q.get()
            try:
                self._post(*item)
            except Exception as e:
                self._log(f"sending failed: {e.__class__.__name__}")
            time.sleep(1)

    def _post(self, title, text, level, fields, ping):
        embed = {"title": title[:250], "description": text[:3500], "color": COLORS.get(level, COLORS["info"]),
                 "footer": {"text": "Purrmox"},
                 "timestamp": datetime.now(timezone.utc).isoformat()}
        if fields:
            embed["fields"] = [{"name": str(k)[:250], "value": str(v)[:1000], "inline": True} for k, v in fields[:10]]
        payload = {"embeds": [embed]}
        if ping and self.mention_user:
            payload["content"] = f"<@{self.mention_user}>"
            payload["allowed_mentions"] = {"users": [self.mention_user]}
        for _ in range(2):
            r = requests.post(f"{API}/channels/{self.channel_id}/messages", json=payload,
                              headers=self._headers(), timeout=10)
            if r.status_code == 429:
                time.sleep(min(float(r.json().get("retry_after", 2)), 30))
                continue
            if r.status_code >= 300:
                self._log(f"HTTP {r.status_code} while sending (check the bot permissions in the channel)")
            return


class Telegram:
    """Telegram notifications via a bot. Token and chat_id from config or environment."""

    def __init__(self, cfg):
        cfg = cfg or {}
        self.token = os.environ.get("TELEGRAM_BOT_TOKEN") or cfg.get("bot_token") or ""
        self.chat_id = str(cfg.get("chat_id") or "")
        self.enabled = bool(cfg.get("enabled") and self.token and self.chat_id)
        self.buttons = bool(cfg.get("buttons"))   # opt-in: lets this chat start and restart guests
        self.handler = None
        self.q = queue.Queue()

    def start(self):
        if self.enabled:
            threading.Thread(target=self._worker, daemon=True).start()
            if self.buttons and self.handler:
                threading.Thread(target=self._listen, daemon=True).start()

    def send(self, title, text="", level="info", fields=None, ping=False, buttons=None):
        if self.enabled:
            self.q.put((title, text, level, fields or [], ping, buttons if self.buttons else None))

    def _api(self, method, payload, timeout=10):
        r = requests.post(f"https://api.telegram.org/bot{self.token}/{method}", json=payload, timeout=timeout)
        r.raise_for_status()
        return r.json().get("result")

    def handle_update(self, update):
        """Answer one button press. Only the configured chat is accepted."""
        query = update.get("callback_query") or {}
        if str(((query.get("message") or {}).get("chat") or {}).get("id")) != self.chat_id or not self.handler:
            return None
        reply = self.handler(str(query.get("data") or ""))
        self._api("answerCallbackQuery", {"callback_query_id": query.get("id"), "text": reply[:190]})
        self.send(reply)
        return reply

    def _listen(self):
        offset, first = -1, True
        while True:
            try:
                updates = self._api("getUpdates", {"offset": offset, "timeout": 0 if first else 30,
                                                   "allowed_updates": ["callback_query"]}, timeout=40) or []
                for u in updates:
                    offset = u["update_id"] + 1
                    if not first:   # presses made while Purrmox was down are ignored
                        self.handle_update(u)
                if first:
                    first, offset = False, max(offset, 0)
            except Exception as e:  # noqa: BLE001 - the listener must keep running
                print(f"[telegram] listener: {e.__class__.__name__}", file=sys.stderr)
                time.sleep(30)

    def _worker(self):
        while True:
            item = self.q.get()
            try:
                self._post(*item)
            except Exception as e:
                print(f"[telegram] sending failed: {e.__class__.__name__}", file=sys.stderr)
            time.sleep(1)

    def _post(self, title, text, level, fields, ping, buttons=None):
        icons = {"info": "ℹ️", "ok": "✅", "warn": "⚠️", "bad": "🔴"}
        icon = icons.get(level, "ℹ️")
        msg = f"{icon} {title}"
        if text:
            msg += f"\n{text}"
        if fields:
            msg += "\n" + " · ".join(f"{k}: {v}" for k, v in fields[:5])
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        payload = {"chat_id": self.chat_id, "text": msg[:4000]}
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in buttons]]}
        try:
            requests.post(url, json=payload, timeout=10)
        except requests.RequestException as e:
            print(f"[telegram] HTTP error: {e.__class__.__name__}", file=sys.stderr)


class MultiNotifier:
    """Fan-out to multiple notifiers (Discord, Telegram, …)."""

    def __init__(self, *notifiers):
        self.notifiers = [n for n in notifiers if n.enabled]

    def send(self, title, text="", level="info", fields=None, ping=False, buttons=None):
        for n in self.notifiers:
            n.send(title, text, level, fields, ping, buttons=buttons)

    def start(self):
        for n in self.notifiers:
            n.start()

    @property
    def enabled(self):
        return bool(self.notifiers)

    @property
    def notify_start(self):
        """Send the start message unless every active notifier has switched it off."""
        return any(getattr(n, "notify_start", True) for n in self.notifiers)
