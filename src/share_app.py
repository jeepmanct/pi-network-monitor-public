#!/usr/bin/env python3
"""The "full read-only view" a shared link may open, if its owner switched that on for that link: the owner's own pages, with
every control taken out, served by share_server.py under /s/<token>/app/.

What keeps it read-only is on the server, not in the page:
  * only the pages in PAGES are served, and only the API routes in READ are passed on, GET only, with only the query
    parameters in PARAMS; everything else is a 404 (ACTION lists what is kept out on purpose, so every API route is sorted)
  * the request to the API is made here, from this machine; nothing the browser sends (its login, cookies, body) goes with it
  * every answer is scrubbed of passwords, keys, tokens, account numbers and email addresses before it leaves (scrub())
The script added to each page (READONLY_JS) only tidies up: it hides the buttons that would be refused anyway.
The one thing a link holder may run is the ping test (share_server.app_ping): a fixed 4-ping command, limited per link.

A link with this on shows device names, addresses, the router log, locations and outside login attempts: the owner is warned
before switching it on.
"""
import json
import re
from urllib.parse import urlencode

# The pages a link holder may open. Not here (they run, send, generate or change things): settings, sharing, selfimprove, call,
# case_file, report (Report & Export), widget, share_more.
PAGES = ("index.html", "glance.html", "alerts.html", "live_drops.html", "timeline.html", "graphs.html", "tiles.html", "outage_summary.html",
         "patterns.html", "sun.html", "rain.html", "incidents.html", "devices.html", "diagnostics.html", "insights.html", "router_log.html", "router_wifi.html",
         "outside_logins.html", "locations.html", "health.html", "about.html", "reference.html", "status.html")
ASSETS = ("nav.js", "icons.js", "pwa.js", "weather_page.js", "weather_page.css", "vendor/uPlot.iife.min.js", "vendor/uPlot.min.css", "icon-192.png", "apple-touch-icon.png")

# API routes that only read. Patterns match the whole route (no leading slash).
READ = tuple(re.compile(p + r"\Z") for p in (
    r"report/(status|connectivity|patterns|spark|networks|summary|outages|timeseries)",
    r"health/services", r"monitor-health",
    r"insights/(trends|isp|blips|servers|outage-patterns|weather|weather/charts|sun|rain|plan|dns|wifi)",
    r"network/(overview|list|setup)", r"networks", r"sla",
    r"graphs/data", r"outage-summary", r"events", r"alerts", r"devices", r"ports",
    r"diagnostics/(path|link|modem|lan|quality|services)",
    r"incidents", r"incidents/[\w-]{1,64}",
    r"live-drops", r"live-drops/packets",
    r"router-log", r"router-log/(events|lines|outside)",
    r"router-wifi", r"known-causes", r"integrations/homeassistant",
))
# GET routes the API has that are kept out on purpose: they make files or reports, start or look up something outside, or hold
# settings or private notes (/insights/noise). Every other method (POST, DELETE...) is never passed on. A test checks every GET route is in READ or here, so a
# new route is never passed on, or silently broken, without a decision.
ACTION = {"/mail/settings", "/settings/intervals", "/recovery", "/outage-summary/report.pdf", "/outage-summary/shares",
          "/report/outages.csv", "/report/evidence.pdf", "/incidents/<incident_id>/case.json", "/incidents/<incident_id>/case.pdf",
          "/callmode/<job_id>", "/talking-points", "/ledger/lookup", "/case-file", "/case-file/<draft_id>", "/router-log/outside/draft",
          "/router-wifi/networks", "/insights/noise", "/selfimprove/status", "/selfimprove/prs", "/auth/status", "/static/<path:filename>"}
PARAMS = ("days", "earlier", "hours", "network", "view", "kinds", "router", "metric", "months", "at", "limit", "window", "kind", "process", "q",
          "before", "type")

# Keys whose values never leave, at any depth, whatever route they come from.
SECRET_KEY = re.compile(r"pass(word|wd)?|secret|token|api_?key|private_?key|smtp|cookie|session|credential|auth|^user(name)?$|account", re.I)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")


def readable(route):
    """True when this API route may be passed on (GET only; the caller checks the method)."""
    return ".." not in route.split("/") and any(p.match(route) for p in READ)


def query(args):
    """The query string to pass on: only the parameters the read routes use, nothing else."""
    return urlencode([(k, v[:200]) for k in PARAMS for v in args.getlist(k)][:20])


def scrub(x):
    """A copy with every secret-looking key's value blanked and email addresses hidden, at any depth."""
    if isinstance(x, dict):
        return {k: None if SECRET_KEY.search(str(k)) and not isinstance(x[k], bool) else scrub(x[k]) for k in x}
    if isinstance(x, list):
        return [scrub(i) for i in x]
    if isinstance(x, str):
        return EMAIL.sub("[email]", x)
    return x


def scrub_json(body):
    """scrub() for a JSON body; None if it is not JSON (the caller then refuses it rather than pass it on unchecked)."""
    try:
        return json.dumps(scrub(json.loads(body)))
    except (ValueError, TypeError):
        return None


READONLY_CSS = """
.ro-banner{position:fixed;left:50%;transform:translateX(-50%);bottom:.5rem;z-index:10001;font:600 .75rem system-ui;padding:.3rem .8rem;
  border-radius:999px;background:#0d1b2a;color:#fff;pointer-events:none;opacity:.9}
@media (max-width:700px){.ro-banner{bottom:calc(64px + env(safe-area-inset-bottom))}}
button[data-act],button[data-ack],button[data-accept],button[data-rm],button[data-snooze],button[data-sh],
[onclick*="runTest('speedtest')"],[onclick*="runTest('traceroute')"],[onclick*="snoozeFor"],[onclick*="toggleMenu('snooze"],[onclick*="ackAlert"],
[onclick*="runAI"],[onclick*="printPack"],#snoozeBtn,#snoozeMenu,#pdfBtn,#aiBtn,#testBtn,#saveSettings,#rcSave,#rcTest,#nCreate,#scanBtn,#portScan,#svcAdd,#csv,
#scan,#save,#reconnect,#off,#verifyFile,
a[href$=".pdf"],a[href*=".pdf?"],a[href$=".csv"],a[href*=".csv?"],a[href*="download"],
a[href="settings.html"],a[href="sharing.html"],a[href="selfimprove.html"],a[href="call.html"],a[href="case_file.html"],a[href="report.html"]
{display:none!important}
input:not([type=search]):not(#marks),textarea,select[data-f],select[data-k],select[data-id],#nFrom,#pick{pointer-events:none;opacity:.6}
"""

# Runs first on every page. NETMON_READONLY tells nav.js which pages to list. fetch() refuses anything but a GET here, so a
# button the CSS missed fails with a plain message instead of trying; the server refuses it either way.
READONLY_JS = """(function () {
  window.NETMON_READONLY = {pages: %s};
  var f = window.fetch;
  window.fetch = function (url, opts) {
    var m = ((opts && opts.method) || (url && url.method) || 'GET').toUpperCase();
    var u = String((url && url.url) || url);
    if (m !== 'GET' && m !== 'HEAD' && !(m === 'POST' && u.split('?')[0].endsWith('/api/run/ping'))) return Promise.reject(new Error('This is a read-only view.'));
    return f.apply(this, arguments);
  };
  function lock(root) {
    (root.querySelectorAll ? root : document).querySelectorAll('input:not([type=search]):not(#marks),textarea,select[data-f],select[data-k],select[data-id],#nFrom,#pick,form:not(#filters) button')
      .forEach(function (e) { e.disabled = true; });
  }
  document.addEventListener('DOMContentLoaded', function () {
    var b = document.createElement('div'); b.className = 'ro-banner'; b.textContent = 'Read-only view'; document.body.appendChild(b);
    lock(document);
    new MutationObserver(function (ms) { ms.forEach(function (m) { m.addedNodes.forEach(function (n) { if (n.nodeType === 1) lock(n); }); }); })
      .observe(document.body, {childList: true, subtree: true});
  });
})();""" % json.dumps(list(PAGES))


# config.js for this view: every page builds its API address as protocol//hostname:apiPort, so "apiPort" carries the port and
# this view's path (worked out from the page's own address, whichever way the Funnel passed the path). The stored login is a
# placeholder so pages never ask for one: the API is reached from this machine and the browser's login is never passed on.
CONFIG_JS = """(function () {
  var port = location.port || (location.protocol === 'https:' ? '443' : '80');
  var base = port + location.pathname.replace(/\\/app\\/.*$/, '/app/api');
  window.NETMON = {apiPort: base, httpsApiPort: base};
  try { sessionStorage.setItem('monitor_api_creds', btoa('readonly:none')); } catch (e) {}
})();
"""


def page(text):
    """A page as the link holder gets it: the read-only script and styles first, the owner's login check and install file left out."""
    for drop in ('<script src="auth.js"></script>', '<link rel="manifest" href="manifest.webmanifest">'):
        text = text.replace(drop, "")
    head = f'<script>{READONLY_JS}</script>\n<style>{READONLY_CSS}</style>\n<meta name="robots" content="noindex,nofollow">\n'
    return text.replace("<head>", "<head>\n" + head, 1) if "<head>" in text else head + text
