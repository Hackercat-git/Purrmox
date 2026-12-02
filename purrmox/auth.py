"""Authentication: HTTP Basic (for scripts and APIs) or a login form with a long-lived session cookie (for browsers).

Both use the same hashed password and share a brute-force limiter. Browsers asking for HTML are redirected to
``/login``; API clients without credentials still get ``401`` with a ``WWW-Authenticate`` header.
"""
import hmac
import os
import secrets
import time

from flask import Response, redirect, request, session
from werkzeug.security import check_password_hash

LOOPBACK = {"127.0.0.1", "localhost", "::1"}
OPEN_PATHS = {"/healthz", "/login", "/manifest.webmanifest", "/icon.svg", "/icon-192.png", "/icon-512.png",
              "/apple-touch-icon.png"}
# what the optional family (guest) account may reach, nothing else
GUEST_PATHS = {"/family", "/api/family", "/logout", "/api/icon"}
GUEST_PREFIXES = ("/api/poster/",)
MAX_FAILS = 5
WINDOW_SECONDS = 300
SESSION_DAYS = 30

LOGIN_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Purrmox - sign in</title>
<link rel="manifest" href="/manifest.webmanifest"><link rel="apple-touch-icon" href="/apple-touch-icon.png">
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0b0f14;color:#e8eef5;
font-family:system-ui,sans-serif}form{background:#151d27;border:1px solid #243042;border-radius:16px;padding:28px;
width:min(92vw,340px);display:grid;gap:12px}h1{margin:0 0 4px;font-size:20px}input,button{font-size:16px;padding:12px;
border-radius:10px;border:1px solid #243042;background:#111820;color:inherit}button{background:#4c9aff;border:0;
font-weight:600;cursor:pointer}.e{color:#f85149;font-size:14px}</style></head><body>
<form method="post" action="/login"><h1>Purrmox</h1>%(error)s
<input name="username" placeholder="Username" autocomplete="username" autofocus required>
<input name="password" type="password" placeholder="Password" autocomplete="current-password" required>
<input type="hidden" name="next" value="%(next)s"><button>Sign in</button></form></body></html>"""


def enabled(cfg):
    """Return True when a username and password hash are configured."""
    a = (cfg or {}).get("auth") or {}
    return bool(a.get("username") and a.get("password_hash"))


def _secret_key(cfg, path=".session_key"):
    """Session signing key: from the config, else generated once and kept in a private file."""
    k = (cfg.get("auth") or {}).get("session_secret")
    if k:
        return str(k)
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        k = secrets.token_hex(32)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(k)
        except OSError:
            pass
        return k


def _safe_next(target):
    return target if isinstance(target, str) and target.startswith("/") and not target.startswith("//") else "/"


def setup(app, cfg):
    """Install the before-request hook and the login routes, if authentication is configured."""
    if not enabled(cfg):
        return
    user, pw_hash = cfg["auth"]["username"], cfg["auth"]["password_hash"]
    app.secret_key = _secret_key(cfg)
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_NAME="purrmox_session",
                      PERMANENT_SESSION_LIFETIME=SESSION_DAYS * 86400)
    fails = {}
    g = cfg["auth"].get("guest") or {}
    guest, guest_hash = g.get("username"), g.get("password_hash")
    if not (guest and guest_hash) or guest == user:
        guest = None

    def throttled():
        ip = request.remote_addr or "?"
        now = time.time()
        fails[ip] = [t for t in fails.get(ip, []) if now - t < WINDOW_SECONDS]
        return len(fails[ip]) >= MAX_FAILS

    def record_fail():
        fails.setdefault(request.remote_addr or "?", []).append(time.time())

    def valid(u, p):
        return bool(u is not None and p is not None and hmac.compare_digest(u.encode(), user.encode())
                    and check_password_hash(pw_hash, p))

    def valid_guest(u, p):
        return bool(guest and u is not None and p is not None and hmac.compare_digest(u.encode(), guest.encode())
                    and check_password_hash(guest_hash, p))

    def guest_gate():
        if request.path in GUEST_PATHS or request.path.startswith(GUEST_PREFIXES):
            return None
        if request.path == "/":
            return redirect("/family")
        return Response("Not available for this account", 403)

    def render_login(error="", nxt="/", status=200):
        msg = f'<div class="e">{error}</div>' if error else ""
        return Response(LOGIN_HTML % {"error": msg, "next": nxt.replace('"', "")}, status, mimetype="text/html")

    @app.route("/login", methods=["GET", "POST"])
    def login():
        nxt = _safe_next(request.values.get("next", "/"))
        if request.method == "GET":
            return render_login(nxt=nxt)
        if throttled():
            return render_login("Too many attempts, try again later.", nxt, 429)
        if valid(request.form.get("username"), request.form.get("password")):
            session.clear()
            session["u"] = user
            session.permanent = True
            return redirect(nxt)
        if valid_guest(request.form.get("username"), request.form.get("password")):
            session.clear()
            session["g"] = guest
            session.permanent = True
            return redirect("/family")
        record_fail()
        return render_login("Wrong username or password.", nxt, 401)

    @app.route("/logout")
    def logout():
        session.clear()
        return redirect("/login")

    @app.before_request
    def require_login():
        if request.path in OPEN_PATHS:
            return None
        if throttled():
            return Response("Too many failed attempts. Try again later.", 429)
        if session.get("u") == user:
            return None
        if guest and session.get("g") == guest:
            return guest_gate()
        a = request.authorization
        if a and valid(a.username, a.password):
            return None
        if a and valid_guest(a.username, a.password):
            return guest_gate()
        if a:
            record_fail()
        wants_html = "text/html" in request.headers.get("Accept", "") and request.method == "GET" and not a
        if wants_html:
            return redirect("/login?next=" + _safe_next(request.full_path.rstrip("?")))
        return Response("Authentication required", 401, {"WWW-Authenticate": 'Basic realm="Purrmox"'})
