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

from purrmox import totp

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
box-sizing:border-box;width:min(92vw,396px);display:grid;gap:12px}h1{margin:0 0 4px;font-size:20px}input,button{font-size:16px;padding:12px;
border-radius:10px;border:1px solid #243042;background:#111820;color:inherit}button{background:#4c9aff;border:0;
font-weight:600;cursor:pointer}.e{color:#f85149;font-size:14px}
.pw{display:flex;gap:8px}.pw input{flex:1;min-width:0}.pw button{background:#111820;border:1px solid #243042;
font-size:14px;font-weight:400;min-width:64px}</style></head><body>
<form method="post" action="/login"><h1>Purrmox</h1>%(error)s
<input name="username" placeholder="Username" autocomplete="username" autofocus required>
<div class="pw"><input id="password" name="password" type="password" placeholder="Password" autocomplete="current-password"
required><button type="button" id="show" aria-label="Show password" aria-pressed="false">Show</button></div>
%(code)s
<input type="hidden" name="next" value="%(next)s"><button>Sign in</button></form>
<script>var b=document.getElementById("show"),p=document.getElementById("password");
b.onclick=function(){var on=p.type==="password";p.type=on?"text":"password";b.textContent=on?"Hide":"Show";
b.setAttribute("aria-label",(on?"Hide":"Show")+" password");b.setAttribute("aria-pressed",String(on));p.focus()};
p.form.onsubmit=function(){p.type="password"};</script></body></html>"""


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
    secret = str(cfg["auth"].get("totp_secret") or "")
    if secret:
        totp.code(secret, 0)   # a broken secret must stop the start, not lock everybody out later
    basic_ok = not secret or bool(cfg["auth"].get("basic_with_totp"))
    proxies = {str(x) for x in cfg["auth"].get("trusted_proxies") or []}
    tailnet = {str(x).lower() for x in cfg["auth"].get("tailscale_users") or []}
    last_counter = [0]
    g = cfg["auth"].get("guest") or {}
    guest, guest_hash = g.get("username"), g.get("password_hash")
    if not (guest and guest_hash) or guest == user:
        guest = None

    def client_ip():
        ip = request.remote_addr or "?"
        if ip in proxies:
            # the last entry is the one the trusted proxy added itself
            ip = request.headers.get("X-Forwarded-For", "").split(",")[-1].strip()[:45] or ip
        return ip

    def throttled():
        ip = client_ip()
        now = time.time()
        fails[ip] = [t for t in fails.get(ip, []) if now - t < WINDOW_SECONDS]
        return len(fails[ip]) >= MAX_FAILS

    def record_fail():
        ip = client_ip()
        fails.setdefault(ip, []).append(time.time())
        notify = app.config.get("on_lockout")
        if notify and len(fails[ip]) == MAX_FAILS:
            notify(ip, MAX_FAILS)

    def second_factor(given):
        if not secret:
            return True
        counter = totp.match(secret, given)
        if counter is None or counter <= last_counter[0]:   # every code works once
            return False
        last_counter[0] = counter
        return True

    def from_tailscale():
        """Tailscale Serve on this machine names the signed-in user. Only trusted when it comes from loopback."""
        return bool(tailnet and request.remote_addr in ("127.0.0.1", "::1")
                    and request.headers.get("Tailscale-User-Login", "").lower() in tailnet)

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
        field = ('<input name="code" inputmode="numeric" autocomplete="one-time-code" placeholder="6-digit code '
                 '(admin)">') if secret else ""
        return Response(LOGIN_HTML % {"error": msg, "next": nxt.replace('"', ""), "code": field}, status,
                        mimetype="text/html")

    @app.route("/login", methods=["GET", "POST"])
    def login():
        nxt = _safe_next(request.values.get("next", "/"))
        if request.method == "GET":
            return render_login(nxt=nxt)
        if throttled():
            return render_login("Too many attempts, try again later.", nxt, 429)
        if valid(request.form.get("username"), request.form.get("password")) and second_factor(request.form.get("code")):
            session.clear()
            session["u"] = user
            session["f"] = bool(secret)
            session.permanent = True
            return redirect(nxt)
        if valid_guest(request.form.get("username"), request.form.get("password")):
            session.clear()
            session["g"] = guest
            session.permanent = True
            return redirect("/family")
        record_fail()
        return render_login("Wrong username, password or code." if secret else "Wrong username or password.", nxt, 401)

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
        # sessions from before the second factor was switched on have to sign in again
        if session.get("u") == user and (not secret or session.get("f")):
            return None
        if from_tailscale():
            return None
        if guest and session.get("g") == guest:
            return guest_gate()
        a = request.authorization
        if a and basic_ok and valid(a.username, a.password):
            return None
        if a and valid_guest(a.username, a.password):
            return guest_gate()
        if a:
            record_fail()
        wants_html = "text/html" in request.headers.get("Accept", "") and request.method == "GET" and not a
        if wants_html:
            return redirect("/login?next=" + _safe_next(request.full_path.rstrip("?")))
        return Response("Authentication required", 401, {"WWW-Authenticate": 'Basic realm="Purrmox"'})
