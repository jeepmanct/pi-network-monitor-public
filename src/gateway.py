#!/usr/bin/env python3
"""The owner's sign-in in front of the whole app, for use away from Tailscale.

This is the only way the full app may be reached through Tailscale Funnel. Never point Funnel at the web or API ports: many
API routes need no login, and the API trusts whatever reaches it from this machine.

It listens on 127.0.0.1 only. Nothing but the sign-in page is served without a session. Signing in takes a password and a
6-digit code from an authenticator app, both set up on the Pi with `netmon remote setup`. Wrong guesses lock the caller out,
and many from anywhere lock sign-in for everyone for an hour (the app stays reachable over Tailscale). A signed-in browser
gets everything, controls included: requests are passed to the API from this machine, which the API trusts.

    gateway.py               run the server
    gateway.py setup         choose the password and add the authenticator app
    gateway.py signout       end every session
    gateway.py configured    exit 0 if setup has been done
"""
import base64
import getpass
import hashlib
import hmac
import html
import json
import logging
import secrets
import struct
import sys
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlparse

import requests
from flask import Flask, Response, redirect, request, send_from_directory
from werkzeug.security import check_password_hash, generate_password_hash

import config
import share

PORT = config.get_int("REMOTE_LOCAL_PORT", 5061)
API = f"http://127.0.0.1:{config.get_int('API_PORT', 5050)}"
WEB = Path(__file__).resolve().parent.parent / "web"
PATH = "/netmon-app"                     # the public path; Funnel may or may not strip it
ACCOUNT = config.state_file("remote_account.json")
SESSIONS = config.state_file("remote_sessions.json")
COOKIE = "netmon_remote"
MIN_PASSWORD = 12
IDLE_S, MAX_S = 12 * 3600, 7 * 86400
CLIENT_LIMIT, CLIENT_WINDOW = 5, 900     # wrong sign-ins from one address
ALL_LIMIT, ALL_WINDOW = 30, 3600         # wrong sign-ins from anywhere
STEP = 30                                # seconds per authenticator code

app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024
_lock = threading.RLock()
_failures = []                           # (time, client)


class _Prefix:
    def __init__(self, wsgi):
        self.wsgi = wsgi

    def __call__(self, environ, start):
        p = environ.get("PATH_INFO", "")
        if p == PATH or p.startswith(PATH + "/"):
            environ["PATH_INFO"] = p[len(PATH):] or "/"
        return self.wsgi(environ, start)


app.wsgi_app = _Prefix(app.wsgi_app)


# ------------------------------------------------------------------ the account
def totp(secret, counter):
    """RFC 6238 code (SHA-1, 6 digits), as authenticator apps compute it."""
    key = base64.b32decode(secret)
    mac = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    at = mac[-1] & 15
    return f"{(struct.unpack('>I', mac[at:at + 4])[0] & 0x7fffffff) % 1000000:06d}"


def matching_counter(secret, code, after=0, now=None):
    """The time step this code belongs to (one either side of now, for clock drift), if newer than the last one used."""
    here = int((now or time.time()) // STEP)
    for counter in (here - 1, here, here + 1):
        if counter > after and hmac.compare_digest(totp(secret, counter).encode(), str(code).encode()):
            return counter
    return None


def account():
    a = share._read(ACCOUNT, None)
    return a if isinstance(a, dict) and a.get("password") and a.get("secret") else None


def save_account(password, secret, used=0):
    if len(password) < MIN_PASSWORD:
        raise ValueError(f"Use at least {MIN_PASSWORD} characters.")
    with _lock:
        share._write(ACCOUNT, {"password": generate_password_hash(password), "secret": secret, "used": used})
        sign_out_all()


# ------------------------------------------------------------------ sessions
def _key(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _sessions(now):
    all_ = share._read(SESSIONS, {})
    return {k: s for k, s in all_.items() if now - s["seen"] < IDLE_S and now - s["made"] < MAX_S}


def new_session(now=None):
    now = now or time.time()
    token = secrets.token_urlsafe(32)
    with _lock:
        s = _sessions(now)
        s[_key(token)] = {"made": now, "seen": now}
        share._write(SESSIONS, s)
    return token


def session_ok(token, now=None):
    if not token:
        return False
    now = now or time.time()
    with _lock:
        s = _sessions(now)
        mine = s.get(_key(token))
        if mine and now - mine["seen"] > 60:           # spare the SD card: note activity at most once a minute
            mine["seen"] = now
            share._write(SESSIONS, s)
    return bool(mine)


def end_session(token):
    with _lock:
        s = _sessions(time.time())
        if s.pop(_key(token or ""), None):
            share._write(SESSIONS, s)


def sign_out_all():
    with _lock:
        share._write(SESSIONS, {})


# ------------------------------------------------------------------ signing in
def _client():
    xff = request.headers.get("X-Forwarded-For", "")
    return ((xff.split(",")[-1].strip() if xff else request.remote_addr) or "?")[:45]


def locked_out(who, now):
    _failures[:] = [f for f in _failures if f[0] > now - ALL_WINDOW]
    return len(_failures) >= ALL_LIMIT or sum(1 for t, c in _failures if c == who and t > now - CLIENT_WINDOW) >= CLIENT_LIMIT


def sign_in(password, code, who, now=None):
    """A session token, or None. One attempt is checked at a time, so parallel guesses cannot slip past the limits."""
    now = now or time.time()
    with _lock:
        if locked_out(who, now):
            return None
        a = account()
        if not a:
            return None
        good_password = check_password_hash(a["password"], password)
        counter = matching_counter(a["secret"], code.replace(" ", ""), a.get("used", 0), now)
        if not (good_password and counter):
            _failures.append((now, who))
            logging.warning("remote: wrong sign-in from %s", who)
            if len(_failures) == ALL_LIMIT:
                _tell("Remote sign-in locked", "Many wrong sign-ins to the monitor. Sign-in is locked for up to an hour.")
            return None
        share._write(ACCOUNT, {**a, "used": counter})       # a code works once
        token = new_session(now)
    _tell("Signed in to the monitor", "A remote sign-in succeeded. If this was not you, run: netmon remote off")
    return token


def _tell(title, text):
    def go():
        try:
            import notify
            if notify.configured():
                notify.send(title, text, 4, ["lock"])
        except Exception:
            logging.warning("remote: could not send a notification")
    threading.Thread(target=go, daemon=True).start()


def same_origin():
    """Did this request come from one of this site's own pages? Guards against other sites driving a signed-in browser,
    including other services on this machine's name, which a cookie alone would not keep out."""
    site = request.headers.get("Sec-Fetch-Site")
    if site:
        return site == "same-origin"
    source = request.headers.get("Origin") or request.headers.get("Referer")
    return bool(source) and urlparse(source).netloc == request.host


# ------------------------------------------------------------------ pages
@app.after_request
def _headers(resp):
    resp.headers.update({"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow, noarchive", "Referrer-Policy": "same-origin",
                         "X-Content-Type-Options": "nosniff", "X-Frame-Options": "SAMEORIGIN",
                         "Strict-Transport-Security": "max-age=31536000"})
    return resp


def _plain(code, text):
    return Response(text, code, mimetype="text/plain")


def _form(message="", code=200):
    body = ('<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">'
            '<title>Sign in</title><style>:root{color-scheme:light dark}body{font:16px system-ui;max-width:20rem;margin:4rem auto;padding:0 1rem}'
            'input,button{font:inherit;width:100%;box-sizing:border-box;padding:.6rem;margin:.3rem 0 .8rem;border-radius:8px;border:1px solid #8886}</style>'
            '<h1 style="font-size:1.3rem">Sign in</h1>' + (f'<p role="alert">{html.escape(message)}</p>' if message else "") +
            f'<form method="post" action="{PATH}/login"><label>Password<input type="password" name="password" autocomplete="current-password" required></label>'
            '<label>Authenticator code<input name="code" inputmode="numeric" autocomplete="one-time-code" maxlength="7" required></label>'
            '<button>Sign in</button></form>')
    return Response(body, code, mimetype="text/html")


@app.get("/healthz")
def healthz():
    return _plain(200, "ok")


@app.route("/login", methods=["GET", "POST"])
def login():
    if not account():
        return _plain(503, "Remote sign-in has not been set up.")
    if request.method == "GET":
        return _form()
    if not same_origin():
        return _plain(403, "refused")
    who = _client()
    token = sign_in(request.form.get("password", ""), request.form.get("code", ""), who)
    if not token:
        with _lock:
            locked = locked_out(who, time.time())
        return _form("Too many wrong tries. Try again later." if locked else "That did not work. Check the password and use a fresh code.", 429 if locked else 401)
    resp = redirect(f"{PATH}/index.html", 303)
    resp.set_cookie(COOKIE, token, max_age=MAX_S, path=PATH, secure=True, httponly=True, samesite="Strict")
    return resp


@app.route("/logout", methods=["GET", "POST"])
def logout():
    if request.method == "GET":
        return Response(f'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Sign out</title>'
                        f'<body style="font:16px system-ui;margin:4rem auto;max-width:20rem"><form method="post" action="{PATH}/logout"><button>Sign out</button></form>',
                        mimetype="text/html")
    if not same_origin():
        return _plain(403, "refused")
    end_session(request.cookies.get(COOKIE))
    resp = redirect(f"{PATH}/login", 303)
    resp.delete_cookie(COOKIE, path=PATH)
    return resp


def _signed_in():
    return account() is not None and session_ok(request.cookies.get(COOKIE))


@app.route("/api/<path:route>", methods=["GET", "POST", "PUT", "DELETE"])
def api(route):
    if not _signed_in():
        # 403, not 401: a 401 would make the pages ask for the LAN password
        return Response('{"error": "Signed out. Reload the page to sign in."}', 403, mimetype="application/json")
    if not same_origin():                                   # some of the API's actions are plain GETs
        return _plain(403, "refused")
    if ".." in route.split("/"):
        return _plain(404, "not found")
    url = f"{API}/{quote(route, safe='/:@')}"
    if request.query_string:
        url += "?" + request.query_string.decode("latin-1")
    keep = {k: request.headers[k] for k in ("Content-Type", "Accept", "Authorization") if k in request.headers}
    try:
        r = requests.request(request.method, url, headers=keep, data=request.get_data(), timeout=(5, 600), allow_redirects=False)
    except requests.RequestException:
        logging.exception("remote: the API did not answer")
        return _plain(502, "The monitor did not answer.")
    out = Response(r.content, r.status_code)
    for k in ("Content-Type", "Content-Disposition"):
        if k in r.headers:
            out.headers[k] = r.headers[k]
    return out


@app.get("/")
def home():
    return redirect(f"{PATH}/index.html" if _signed_in() else f"{PATH}/login", 303)


@app.get("/<path:name>")
def page(name):
    if not _signed_in():
        return redirect(f"{PATH}/login", 303) if name.endswith(".html") else _plain(404, "not found")
    if name == "config.js":                                 # points every page at the API through this sign-in
        port = share.share_port()
        base = json.dumps(f"{port}{PATH}/api")
        return Response(f"window.NETMON = {{apiPort: {base}, httpsApiPort: {base}}};\n", mimetype="application/javascript")
    if name == "sw.js":                                     # no offline copies of a signed-in app
        return _plain(404, "not found")
    resp = send_from_directory(WEB, name)
    if name.endswith(".html") and "embed" not in request.args:
        resp.direct_passthrough = False
        link = (f'<a href="{PATH}/logout" style="position:fixed;right:.5rem;top:.35rem;z-index:10000;font:600 .75rem system-ui;padding:.25rem .6rem;'
                'border-radius:999px;background:#0d1b2a;color:#fff;text-decoration:none">Sign out</a>')
        text = resp.get_data(as_text=True)
        resp.set_data(text.replace("</body>", link + "</body>", 1) if "</body>" in text else text + link)
    return resp


# ------------------------------------------------------------------ command line
def setup(ask=input, ask_secret=getpass.getpass):
    password = ask_secret(f"New remote sign-in password (at least {MIN_PASSWORD} characters): ")
    if len(password) < MIN_PASSWORD or password != ask_secret("Again: "):
        sys.exit("Too short, or the two did not match. Nothing was changed.")
    secret = base64.b32encode(secrets.token_bytes(20)).decode()
    print("\nIn your authenticator app, add an account with a setup key (time based):\n\n    " + " ".join(secret[i:i + 4] for i in range(0, len(secret), 4)) +
          f"\n\nor open this on the phone:\n    otpauth://totp/NetMon?secret={secret}&issuer=NetMon\n")
    counter = matching_counter(secret, ask("Type the 6-digit code the app shows now: ").replace(" ", ""))
    if not counter:
        sys.exit("That code did not match (is the phone's clock right?). Nothing was changed.")
    save_account(password, secret, counter)
    print("Saved. Anyone signed in has been signed out. Next: netmon remote on")


def main(argv):
    if argv[:1] == ["setup"]:
        setup()
    elif argv[:1] == ["signout"]:
        sign_out_all()
        print("Every remote session has ended.")
    elif argv[:1] == ["configured"]:
        sys.exit(0 if account() else 1)
    else:
        from werkzeug.serving import run_simple
        config.setup_logging("remote")
        logging.getLogger("werkzeug").setLevel(logging.ERROR)
        run_simple("127.0.0.1", PORT, app, threaded=True)


if __name__ == "__main__":
    main(sys.argv[1:])
