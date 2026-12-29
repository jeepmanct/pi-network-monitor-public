#!/usr/bin/env python3
"""Public, read-only view of the Outage Summary. This is the ONLY thing Tailscale Funnel should ever point at.

A separate process from the control-panel API, on purpose (same shape as the hamai/adamai share servers): it binds to 127.0.0.1,
has a handful of routes, needs no password (the link IS the credential), cannot change anything, cannot run the AI, and serves a
whitelisted copy of the data (see share.py).

    /s/<token>/            the page          (also accepted under the public path prefix, /netmon/s/<token>/)
    /s/<token>/data?days   the data (JSON)
    /s/<token>/live        up or down now, and the last 24 hours (JSON), if the link may open it
    /s/<token>/more[/data] short drops, speeds and graphs, only if the owner switched that on for this link
    /s/<token>/app/...     the full read-only view (share_app.py): the owner's pages with every control taken out, and only the
                           API routes that read, GET only, scrubbed; only if the owner switched that on for this link
    /healthz               "ok"
Everything else is a plain 404. A wrong link is a 404; an expired link says so (410) so the person knows to ask for a new one.
"""
import html
import logging
import re
import subprocess
import threading
import time
from collections import defaultdict
from pathlib import Path

import requests
from flask import Flask, Response, abort, jsonify, request, send_from_directory

import config
import outage_pdf
import outage_summary
import share
import share_live
import share_app
import share_more

PORT = config.get_int("SHARE_LOCAL_PORT", 5060)
API = f"http://127.0.0.1:{config.get_int('API_PORT', 5050)}"
WEB_DIR = Path(__file__).resolve().parent.parent / "web"
WEB = Path(__file__).resolve().parent.parent / "web" / "outage_summary.html"
MORE_WEB = WEB.with_name("share_more.html")
CACHE_SECONDS = 300                  # one expensive build serves every viewer for 5 minutes
REFRESH_MIN_AGE = 60                 # Refresh takes a fresh snapshot, but never more than once a minute per view
LIVE_SECONDS = 60                    # the live status is rebuilt at most this often, however many are watching
API_LIMIT = (240, 60)                # requests per client per minute
BAD_LIMIT, BAD_WINDOW = 30, 600      # wrong links per client per 10 minutes, then locked out for the rest of the window
PREVIEW_BOTS = re.compile(r"facebookexternalhit|facebot|twitterbot|slackbot|whatsapp|applebot|linkedinbot|discordbot|telegrambot|skypeuripreview|"
                          r"googlebot|bingpreview|signal|embedly|pinterest|redditbot|mastodon|imessage|cfnetwork.*linkpresentation", re.I)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 1024
_lock = threading.Lock()
_hits = defaultdict(list)            # (kind, client) -> timestamps
_cache = {}
_pdf_cache = {}
_live_cache = {}
_more_cache = {}


class _Prefix:
    """The Funnel may or may not strip the public path (/netmon) before proxying, so accept both."""
    def __init__(self, wsgi):
        self.wsgi = wsgi

    def __call__(self, environ, start):
        p = environ.get("PATH_INFO", "")
        if p == share.PATH or p.startswith(share.PATH + "/"):
            environ["PATH_INFO"] = p[len(share.PATH):] or "/"
        return self.wsgi(environ, start)


app.wsgi_app = _Prefix(app.wsgi_app)

HEADERS = {
    "Cache-Control": "no-store",
    "X-Robots-Tag": "noindex, nofollow, noarchive",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Content-Security-Policy": ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; "
                                "img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"),
}


# the full read-only view loads its own scripts and styles and frames its own pages (the dashboard does), so it needs a little more
APP_HEADERS = {**HEADERS, "X-Frame-Options": "SAMEORIGIN",
               "Content-Security-Policy": ("default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                                           "connect-src 'self'; img-src 'self' data:; frame-src 'self'; base-uri 'none'; form-action 'none'; "
                                           "frame-ancestors 'self'")}


@app.after_request
def _headers(resp):
    for k, v in (APP_HEADERS if "/app/" in request.path else HEADERS).items():
        resp.headers[k] = v
    return resp


def _client():
    """The caller's address as Tailscale saw it: the LAST X-Forwarded-For entry (the only one a client cannot forge)."""
    xff = request.headers.get("X-Forwarded-For", "")
    return ((xff.split(",")[-1].strip() if xff else request.remote_addr) or "?")[:45]


def _count(kind, who, now):
    """Record a hit and return how many this client has made of this kind in its window."""
    window = BAD_WINDOW if kind == "bad" else API_LIMIT[1]
    with _lock:
        hits = [t for t in _hits[(kind, who)] if t > now - window]
        hits.append(now)
        _hits[(kind, who)] = hits
        if len(_hits) > 5000:        # never let a flood of distinct addresses grow memory without bound
            _hits.clear()
        return len(hits)


def _plain(code, text):
    return Response(text, code, mimetype="text/plain")


def _gate(token):
    """The link for a valid token, or aborts. Repeated wrong tokens from one address get locked out for a while."""
    now, who = time.time(), _client()
    if _count("api", who, now) > API_LIMIT[0]:
        abort(429)
    with _lock:
        bad = sum(1 for t in _hits.get(("bad", who), []) if t > now - BAD_WINDOW)
    if bad >= BAD_LIMIT:
        share.log_access("bad", who, "locked", 429)
        abort(429)
    link = share.find_link(token)
    if not link:
        _count("bad", who, now)
        share.log_access("bad", who, "wrong token", 404)
        abort(404)
    if share.expired(link, now):
        share.log_access(link["id"], who, "expired link", 410)
        abort(Response(_expired_page(), 410, mimetype="text/html"))
    return link, who


def _expired_page():
    return ('<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">'
            '<title>Link expired</title><body style="font:16px system-ui;max-width:30rem;margin:4rem auto;padding:0 1rem">'
            '<h1 style="font-size:1.3rem">This link has expired</h1><p>Ask whoever shared it for a new one.</p></body>')


def _built(link, days, fresh=False, hours=None):
    """The raw summary and any saved AI analysis. Cached so viewers can't hammer the database; a viewer's Refresh bypasses the
    cache only if the snapshot is at least a minute old."""
    key = (link["net_id"], days) + ((hours,) if hours else ())
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < (REFRESH_MIN_AGE if fresh else CACHE_SECONDS):
            return hit[1], hit[2]
    summary = outage_summary.build(days, link["net_id"], **({"hours": hours} if hours else {}))
    ai = outage_summary.cached_analysis(summary)
    with _lock:
        _cache[key] = (now, summary, ai)
        if len(_cache) > 20:
            _cache.pop(min(_cache, key=lambda k: _cache[k][0]))
    return summary, ai


def _og(link, base):
    title = html.escape("Home internet outage report - for " + link["name"])
    desc = html.escape(link.get("welcome") or "Outage times, durations and the evidence behind them, shared read-only.")
    return (f'<meta property="og:type" content="website"><meta property="og:site_name" content="Network monitor">'
            f'<meta property="og:title" content="{title}"><meta property="og:description" content="{desc}">'
            f'<meta name="twitter:card" content="summary"><meta name="description" content="{desc}">')


def _page(link):
    """The same page the owner uses, with every link out of it and every asset the owner's copy loads removed."""
    page = WEB.read_text()
    for drop in ('<script src="config.js"></script>', '<script src="auth.js"></script>', '<link rel="manifest" href="manifest.webmanifest">',
                 '<link rel="apple-touch-icon" href="apple-touch-icon.png">', '<script src="pwa.js" defer></script>'):
        page = page.replace(drop, "")
    page = page.replace("<title>Outage Summary</title>", "<title>" + html.escape("Internet outage report - for " + link["name"]) + "</title>", 1)
    if link.get("full"):
        page = page.replace('<div class="wrap">', '<div class="wrap">\n<p><a id="appLink">Open the full read-only view &rarr;</a></p>\n'
                            "<script>document.getElementById('appLink').href = location.pathname.replace(/\\/$/, '') + '/app/index.html';</script>", 1)
    if link.get("graphs"):
        page = page.replace('<div class="wrap">', '<div class="wrap">\n<p><a id="moreLink">Drops, speeds and graphs &rarr;</a></p>\n'
                            "<script>document.getElementById('moreLink').href = location.pathname.replace(/\\/$/, '') + '/more';</script>", 1)
    return page.replace("<head>", "<head>\n<script>window.SHARE_MODE = true;</script>\n<meta name=\"robots\" content=\"noindex,nofollow\">\n" + _og(link, ""), 1)


def _notify_first_open(link):
    def go():
        try:
            import notify
            if notify.configured():
                notify.send(f"{link['name']} opened their link", "First visit to the outage report link you shared.", 3, ["eyes"])
        except Exception:
            logging.warning("share: could not send the first-open notification")
    threading.Thread(target=go, daemon=True).start()


@app.get("/healthz")
def healthz():
    return _plain(200, "ok")


@app.get("/s/<token>")
@app.get("/s/<token>/")
def view(token):
    link, who = _gate(token)
    if PREVIEW_BOTS.search(request.headers.get("User-Agent", "")):
        # link-preview crawlers (iMessage, Slack, WhatsApp...): serve only the card tags; don't count a visit or alert you
        share.log_access(link["id"], who, "preview card", 200)
        return Response('<!doctype html><meta charset="utf-8"><title>' + html.escape("Internet outage report - for " + link["name"]) + "</title>"
                        + _og(link, "") + "<body>Outage report</body>", mimetype="text/html")
    first = share.visit(link["id"]) == 0
    share.log_access(link["id"], who, "page", 200)
    if first and link.get("notify", True):
        _notify_first_open(link)
    return Response(_page(link), mimetype="text/html")


def _days(link):
    try:
        days = int(request.args.get("days", 7))
    except ValueError:
        days = 7
    days = min((d for d in share.DAY_CHOICES if d >= days), default=share.DAY_CHOICES[-1])
    return min(days, link["max_days"])


def _hours(link):
    """The hour view asked for, or None for a view counted in days."""
    asked = request.args.get("hours", "")
    return next((h for h in share.HOUR_CHOICES if str(h) == asked), None)


@app.get("/s/<token>/data")
def data(token):
    link, who = _gate(token)
    try:
        summary, ai = _built(link, _days(link), fresh=request.args.get("fresh") == "1", hours=_hours(link))
        return jsonify(share.sanitize(summary, ai, link))
    except share.ShareError as e:
        logging.error("share: %s", e)
    except Exception:
        logging.exception("share: could not build the view")
    return jsonify({"error": "This view is unavailable right now."}), 503


@app.get("/s/<token>/live")
def live(token):
    """Polled by the open page, so it is neither counted as a visit nor written to the access log."""
    link, _ = _gate(token)
    if link.get("sections") and "live" not in link["sections"]:
        return _plain(404, "not found")
    now = time.time()
    with _lock:
        hit = _live_cache.get(link["net_id"])
    if hit and now - hit[0] < LIVE_SECONDS:
        return jsonify(hit[1])
    try:
        status = share_live.build(link["net_id"])
    except Exception:
        logging.exception("share: could not build the live status")
        return jsonify({"error": "Live status is unavailable right now."}), 503
    with _lock:
        _live_cache[link["net_id"]] = (now, status)
        if len(_live_cache) > 20:
            _live_cache.pop(next(iter(_live_cache)))
    return jsonify(status)


def _gate_more(token):
    link, who = _gate(token)
    if not link.get("graphs"):
        abort(404)
    return link, who


@app.get("/s/<token>/more")
def more(token):
    link, who = _gate_more(token)
    share.log_access(link["id"], who, "drops and graphs", 200)
    return Response(MORE_WEB.read_text(), mimetype="text/html")


@app.get("/s/<token>/more/data")
def more_data(token):
    link, _ = _gate_more(token)
    days, hours = _days(link), _hours(link)
    key, now = (link["net_id"], days, hours), time.time()
    with _lock:
        hit = _more_cache.get(key)
    if not hit or now - hit[0] >= CACHE_SECONDS:
        try:
            hit = (now, share_more.build(link["net_id"], days, **({"hours": hours} if hours else {})))
        except Exception:
            logging.exception("share: could not build the graphs")
            return jsonify({"error": "This view is unavailable right now."}), 503
        with _lock:
            _more_cache[key] = hit
            if len(_more_cache) > 20:
                _more_cache.pop(next(iter(_more_cache)))
    return jsonify({**hit[1], "choices": [d for d in share.DAY_CHOICES if d <= link["max_days"]], "hour_choices": share.HOUR_CHOICES})


@app.get("/s/<token>/report.pdf")
def report(token):
    """A PDF of exactly what this link's page shows, from the same snapshot."""
    link, who = _gate(token)
    days, hours = _days(link), _hours(link)
    try:
        summary, ai = _built(link, days, hours=hours)
        key = (link["net_id"], days, hours, tuple(link.get("sections") or ()))
        with _lock:
            hit = _pdf_cache.get(key)
        if hit and hit[0] == summary["generated"]:
            pdf = hit[1]
        else:
            payload = share.sanitize(summary, ai, link)
            pdf = outage_pdf.build(payload, summary.get("charts") if payload["charts"] else None)
            with _lock:
                _pdf_cache[key] = (summary["generated"], pdf)
                if len(_pdf_cache) > 20:
                    _pdf_cache.pop(next(iter(_pdf_cache)))
        share.log_access(link["id"], who, "pdf", 200)
        return Response(pdf, mimetype="application/pdf", headers={"Content-Disposition": f'attachment; filename="outage-report-{f"{hours}h" if hours else f"{days}d"}.pdf"'})
    except share.ShareError as e:
        logging.error("share: %s", e)
    except Exception:
        logging.exception("share: could not build the PDF")
    return _plain(503, "This report is unavailable right now.")


def _gate_app(token):
    link, who = _gate(token)
    if not link.get("full"):
        abort(404)
    return link, who


@app.get("/s/<token>/app")
@app.get("/s/<token>/app/")
def app_home(token):
    _gate_app(token)
    return Response("", 302, headers={"Location": "index.html" if request.path.endswith("/") else "app/index.html"})


@app.get("/s/<token>/app/api/auth/status")
def app_auth(token):
    _gate_app(token)
    return jsonify({"required": False, "mode": "readonly"})


PING_GAP, PING_HOUR = 15, 20         # a link may run the ping test once every 15 s, and 20 times an hour
_ping_hits = defaultdict(list)       # link id -> timestamps
_ping_running = threading.Lock()     # one ping at a time, whoever asks


@app.post("/s/<token>/app/api/run/ping")
def app_ping(token):
    """The one test a full view may run: 20 pings to the monitor's own target, a fixed command with nothing from the browser in it."""
    link, who = _gate_app(token)
    now = time.time()
    with _lock:
        hits = [t for t in _ping_hits[link["id"]] if t > now - 3600]
        _ping_hits[link["id"]] = hits
        wait = int(PING_GAP - (now - hits[-1])) + 1 if hits and now - hits[-1] < PING_GAP else 0
        if not wait and len(hits) >= PING_HOUR:
            wait = int(hits[0] + 3600 - now) + 1
        if not wait:
            hits.append(now)
    if wait:
        return jsonify({"action": "ping", "status": "error", "output": f"Please wait {wait} s before running the ping test again."})
    if not _ping_running.acquire(blocking=False):
        return jsonify({"action": "ping", "status": "error", "output": "A ping test is already running. Try again in a few seconds."})
    try:
        r = subprocess.run(["ping", "-c", "20", "-i", "0.2", "-W", "1", config.PING_TARGET], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           text=True, timeout=20)
        out, ok = r.stdout.strip(), r.returncode == 0
    except (OSError, subprocess.TimeoutExpired) as e:
        out, ok = f"Error: {e}", False
    finally:
        _ping_running.release()
    share.log_access(link["id"], who, "full view: ping test", 200)
    return jsonify({"action": "ping", "status": "success" if ok else "error", "output": share_app.scrub(out)})


@app.route("/s/<token>/app/api/<path:route>", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
def app_api(token, route):
    """Pass a read-only API request on, from this machine. Anything not on share_app's list, or not a GET, is a 404."""
    link, _ = _gate_app(token)
    if request.method != "GET" or not share_app.readable(route):
        abort(404)
    url = f"{API}/{route}"
    q = share_app.query(request.args)
    try:     # nothing from the browser goes with it: no login, cookies or body
        r = requests.get(url + ("?" + q if q else ""), headers={"Accept": "application/json"}, timeout=(5, 60), allow_redirects=False)
    except requests.RequestException:
        logging.exception("share: the API did not answer")
        return jsonify({"error": "The monitor did not answer."}), 502
    if r.status_code in (401, 403):       # never 401: that would make the page ask for a password
        return jsonify({"error": "Not available in this view."}), 403
    body = share_app.scrub_json(r.content)
    if body is None:                      # every read route answers JSON; anything else is refused, not passed on unchecked
        return _plain(404, "not found")
    return Response(body, r.status_code if r.status_code < 500 else 503, mimetype="application/json")


@app.get("/s/<token>/app/config.js")
def app_config(token):
    _gate_app(token)
    return Response(share_app.CONFIG_JS, mimetype="application/javascript")


@app.get("/s/<token>/app/<path:name>")
def app_page(token, name):
    link, who = _gate_app(token)
    if name in share_app.PAGES:
        if "embed" not in request.args:
            share.log_access(link["id"], who, "full view: " + name[:-5], 200)
        return Response(share_app.page((WEB_DIR / name).read_text()), mimetype="text/html")
    if name in share_app.ASSETS:
        return send_from_directory(WEB_DIR, name, max_age=0)
    abort(404)


@app.errorhandler(404)
@app.errorhandler(405)
def _nf(_):
    return _plain(404, "not found")


@app.errorhandler(429)
def _slow(_):
    return Response("Too many requests", 429, mimetype="text/plain", headers={"Retry-After": "60"})


if __name__ == "__main__":
    from werkzeug.serving import run_simple
    logging.basicConfig(level=logging.WARNING)
    logging.getLogger("werkzeug").setLevel(logging.ERROR)     # request lines would put the secret link into the logs
    run_simple("127.0.0.1", PORT, app, threaded=True)
