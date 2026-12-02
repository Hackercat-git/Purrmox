"""Web push notifications for the installed dashboard (optional, needs ``pip install pywebpush``).

Browsers only allow this over HTTPS with a certificate the device trusts. Messages are encrypted for the device and
travel through the browser vendor's push service.
"""
import base64
import json
import os
import queue
import threading
from urllib.parse import urlsplit

PUSH_HOSTS = ("fcm.googleapis.com", "push.apple.com", "push.services.mozilla.com", "notify.windows.com")
SERVICE_WORKER = """self.addEventListener("push", e => {
  const d = e.data ? e.data.json() : {};
  e.waitUntil(self.registration.showNotification(d.title || "Purrmox", { body: d.text || "", icon: "/icon-192.png" }));
});
self.addEventListener("notificationclick", e => {
  e.notification.close();
  e.waitUntil(clients.openWindow("/#alerts"));
});
"""


def valid_subscription(s):
    """Only subscriptions that point at a known browser push service are stored."""
    try:
        url = urlsplit(str(s["endpoint"]))
        keys = {"p256dh": str(s["keys"]["p256dh"]), "auth": str(s["keys"]["auth"])}
    except (KeyError, TypeError, ValueError):
        return None
    host = url.hostname or ""
    if url.scheme != "https" or len(s["endpoint"]) > 1000 or any(len(v) > 200 for v in keys.values()):
        return None
    if not any(host == h or host.endswith("." + h) for h in PUSH_HOSTS):
        return None
    return {"endpoint": s["endpoint"], "keys": keys}


def _load_library():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from pywebpush import webpush
    return webpush, serialization, ec


class Push:
    notify_start = False

    def __init__(self, cfg, send=None, public_key=None):
        c = cfg or {}
        self.subject = c.get("subject") or "mailto:admin@example.com"
        self.key_file = c.get("key_file", "push_key.pem")
        self.store = c.get("store", "push_subs.json")
        self.enabled = bool(c.get("enabled"))
        self.public_key = public_key
        self._send = send
        self._lock = threading.Lock()
        self.q = queue.Queue()
        if self.enabled and send is None:
            try:
                self._send, serialization, ec = _load_library()
                self.public_key = self._keys(serialization, ec)
            except (ImportError, OSError, ValueError) as e:
                print(f"Web push is disabled: {e.__class__.__name__}: install pywebpush")
                self.enabled = False

    def _keys(self, serialization, ec):
        """Create the signing key once and return the public half in the form browsers expect."""
        if not os.path.exists(self.key_file):
            key = ec.generate_private_key(ec.SECP256R1())
            pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption())
            with os.fdopen(os.open(self.key_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
                f.write(pem)
        with open(self.key_file, "rb") as f:
            key = serialization.load_pem_private_key(f.read(), None)
        raw = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    def subscriptions(self):
        try:
            with open(self.store, encoding="utf-8") as f:
                return [s for s in json.load(f) if valid_subscription(s)]
        except (OSError, ValueError, TypeError):
            return []

    def _write(self, subs):
        tmp = self.store + ".tmp"
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
            json.dump(subs, f)
        os.replace(tmp, self.store)

    def subscribe(self, sub):
        clean = valid_subscription(sub)
        if not clean:
            raise ValueError("this is not a browser push subscription")
        with self._lock:
            subs = [s for s in self.subscriptions() if s["endpoint"] != clean["endpoint"]]
            self._write((subs + [clean])[-20:])

    def unsubscribe(self, endpoint):
        with self._lock:
            self._write([s for s in self.subscriptions() if s["endpoint"] != endpoint])

    def start(self):
        if self.enabled:
            threading.Thread(target=self._worker, daemon=True).start()

    def send(self, title, text="", level="info", fields=None, ping=False, buttons=None):
        if self.enabled:
            self.q.put((title, text))

    def _worker(self):
        while True:
            self.deliver(*self.q.get())

    def deliver(self, title, text):
        data = json.dumps({"title": title[:120], "text": text[:400]})
        for sub in self.subscriptions():
            try:
                self._send(subscription_info=sub, data=data, vapid_private_key=self.key_file,
                           vapid_claims={"sub": self.subject}, ttl=3600, timeout=8)
            except Exception as e:  # noqa: BLE001 - one broken subscription must not stop the others
                if getattr(getattr(e, "response", None), "status_code", None) in (404, 410):
                    self.unsubscribe(sub["endpoint"])
                else:
                    print(f"Web push failed: {e.__class__.__name__}")
