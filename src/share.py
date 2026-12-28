#!/usr/bin/env python3
"""Shareable, read-only links to the Outage Summary: one named link per person, modelled on the hamai/adamai Sharing tab.

Each link has a name (who it is for), an optional note and welcome message, an expiry (or never), how much history it may show,
which sections it may open, and whether to push you when it is first opened. You can copy it again later, make a new one
(rotate), extend it, revoke it, or revoke every link nobody has opened for a month. Visits and failed attempts are logged on this Pi.

What the public sees is built by WHITELIST from the summary, never by filtering the whole thing:
  * kept: counts, durations, times, diagnosis labels, latency/loss/jitter/weather figures, the rule-based findings,
    the provider evidence pack, and an already-saved AI analysis (it was written from an anonymised digest)
  * dropped: nearby-event evidence (can name devices or Wi-Fi networks), the modem setup text, the location/network id,
    every other page of the monitor, and any way to run the AI or change anything
  * scrubbed: anything that looks like an IP address, MAC address, URL, or this machine's host/tailnet name
  * limited: a link that is restricted to some sections never receives the data for the others (not just hidden in the page)
A final guard re-checks the finished payload and refuses to serve it if something slipped through.

State files (0600, git-ignored under data/state): shares.json (links), share_visits.json, share_access.jsonl.
Tokens are stored as typed, like hamai does, so a link can be copied again; the files are readable only by this user.
"""
import fcntl
import hmac
import json
import os
import re
import secrets
import time
from contextlib import contextmanager

import config
import outage_charts
import netsetup

FILE = config.state_file("shares.json")
VISITS_FILE = config.state_file("share_visits.json")
ACCESS_FILE = config.state_file("share_access.jsonl")
EXPIRY_CHOICES = (0, 1, 7, 30, 90)         # 0 = never
DAY_CHOICES = (3, 7, 14, 30)
HOUR_CHOICES = (1, 3, 6, 12, 24)      # shorter views every link may open: all are inside the smallest history choice
MAX_LINKS = 50
SECTIONS = (("live", "Live status"), ("charts", "Charts"), ("causes", "Likely causes & vs-normal"), ("ai", "AI analysis"), ("compare", "Worst spell vs quiet day"), ("weather", "Weather"),
            ("modem", "Modem signal"), ("bursts", "Burst periods"), ("pack", "Provider evidence pack"), ("days", "Day-by-day detail"))
SECTION_KEYS = tuple(k for k, _ in SECTIONS)
OWNER_ONLY = re.compile(r"netmon\.conf|PING_TARGET|Incidents page|case file|`netmon", re.I)     # tips that only make sense to the owner of this Pi
EVIDENCE_TYPES = ("diagnosis", "before", "own", "weather")      # not "event": those can name devices and Wi-Fi networks
IDLE_DAYS = 30
ACCESS_KEEP_DAYS, ACCESS_KEEP_LINES = 14, 6000

IPV4 = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
IPV6 = re.compile(r"(?<![\w:])(?:(?:[0-9a-fA-F]{1,4}:){7}[0-9a-fA-F]{1,4}|[0-9a-fA-F:]*::[0-9a-fA-F:]*)(?![\w])")   # needs "::" or 8 groups, so clock times are safe
MAC = re.compile(r"\b[0-9a-fA-F]{2}(?:[:-][0-9a-fA-F]{2}){5}\b")
URL = re.compile(r"\b(?:https?://|www\.)\S+", re.I)
HOSTLIKE = re.compile(r"\b[\w-]+(?:\.[\w-]+)*\.(?:ts\.net|local|lan|home|internal)\b", re.I)


class ShareError(Exception):
    pass


# ------------------------------------------------------------------ files
@contextmanager
def _locked():
    with open(f"{FILE}.lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _read(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write(path, data):
    tmp = f"{path}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


# ------------------------------------------------------------------ links
def links():
    d = _read(FILE, {"links": []})
    return d.get("links", []) if isinstance(d, dict) else []


def _save_links(ls):
    _write(FILE, {"links": ls})


def _clean(s, n):
    return re.sub(r"\s+", " ", str(s or "")).strip()[:n]


def add_link(net_id, name, note="", expires_days=7, max_days=30, sections=None, welcome="", notify_open=True, now=None, graphs=False):
    """Make a link and return its record (including the token: you can copy it again later)."""
    now = int(now or time.time())
    name = _clean(name, 60)
    if not name:
        raise ValueError("Give the link a name (who it is for).")
    if expires_days not in EXPIRY_CHOICES:
        raise ValueError("expiry must be one of: " + ", ".join(str(x) if x else "never" for x in EXPIRY_CHOICES))
    if max_days not in DAY_CHOICES:
        raise ValueError("history must be one of: " + ", ".join(map(str, DAY_CHOICES)) + " days")
    secs = [s for s in (sections or []) if s in SECTION_KEYS]
    rec = {"id": secrets.token_hex(4), "name": name, "note": _clean(note, 120), "token": secrets.token_urlsafe(32), "created": now,
           "expires": now + expires_days * 86400 if expires_days else 0, "max_days": max_days,
           "sections": [] if len(secs) in (0, len(SECTION_KEYS)) else secs, "welcome": _clean(welcome, 300), "notify": bool(notify_open), "net_id": net_id,
           "graphs": bool(graphs)}      # the drops, speeds and graphs page: only ever on if the owner chose it for this link
    with _locked():
        ls = links()
        if len(ls) >= MAX_LINKS:
            raise ValueError(f"{MAX_LINKS} links is the limit: revoke some first.")
        ls.append(rec)
        _save_links(ls)
    return rec


def find_link(token):
    """The link for this token, or None. Compared in constant time against every link."""
    if not isinstance(token, str) or not 20 <= len(token) <= 100:
        return None
    found = None
    for l in links():
        if hmac.compare_digest(l["token"], token):
            found = l
    return found


def expired(link, now=None):
    return bool(link.get("expires")) and link["expires"] < (now or time.time())


def _update(lid, fn):
    with _locked():
        ls = links()
        for l in ls:
            if l["id"] == lid:
                out = fn(l)
                _save_links(ls)
                return out
    raise ValueError("no such link")


def rotate_link(lid):
    """New token: the old link stops working immediately."""
    return _update(lid, lambda l: l.update(token=secrets.token_urlsafe(32)))


def extend_link(lid, days=30, now=None):
    """Push an expiring link's end date out by `days` from its current end (or from now if it has already ended)."""
    days = max(1, min(365, int(days or 30)))

    def go(l):
        if not l.get("expires"):
            raise ValueError("That link never expires.")
        l["expires"] = max(int(l["expires"]), int(now or time.time())) + days * 86400
        return l["expires"]
    return _update(lid, go)


def set_graphs(lid, on):
    """Allow or stop this link opening the drops, speeds and graphs page."""
    return _update(lid, lambda l: l.update(graphs=bool(on)))


def set_full(lid, on):
    """Allow or stop this link opening the full read-only view (share_app.py): every page, no controls, device names included."""
    return _update(lid, lambda l: l.update(full=bool(on)))


def revoke_link(lid):
    with _locked():
        ls = links()
        keep = [l for l in ls if l["id"] != lid]
        if len(keep) == len(ls):
            return False
        _save_links(keep)
        v = _read(VISITS_FILE, {})
        if v.pop(lid, None) is not None:
            _write(VISITS_FILE, v)
    return True


def idle_links(days=IDLE_DAYS, now=None):
    """[(id, name, idle_days)] for links not opened for `days` (a never-opened link counts from the day it was made)."""
    now = now or time.time()
    seen = _read(VISITS_FILE, {})
    out = []
    for l in links():
        idle = (now - max(seen.get(l["id"], {}).get("last", 0), l.get("created", 0))) / 86400
        if idle >= days:
            out.append((l["id"], l["name"], int(idle)))
    return out


def revoke_idle(days=IDLE_DAYS, now=None):
    gone = idle_links(days, now)
    for lid, _, _ in gone:
        revoke_link(lid)
    return [n for _, n, _ in gone]


# ------------------------------------------------------------------ visits and the access log
def visit(lid, now=None):
    """Count one page open. Returns the number of visits BEFORE this one (0 means first open)."""
    now = int(now or time.time())
    with _locked():
        v = _read(VISITS_FILE, {})
        d = v.setdefault(lid, {"total": 0, "last": 0, "days": {}})
        before = d["total"]
        day = time.strftime("%Y-%m-%d", time.localtime(now))
        d["total"] += 1
        d["last"] = now
        d["days"][day] = d["days"].get(day, 0) + 1
        for k in sorted(d["days"])[:-90]:
            del d["days"][k]
        _write(VISITS_FILE, v)
    return before


_writes = [0]


def log_access(link_id, ip, what, code, now=None):
    """One line per request on a link (or a failed one, as link_id "bad"): when, which link, from where, what, result."""
    try:
        with _locked():
            fd = os.open(ACCESS_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a") as f:
                f.write(json.dumps({"ts": int(now or time.time()), "link": link_id, "ip": str(ip)[:45], "what": str(what)[:60], "code": code}) + "\n")
            _writes[0] += 1
            if _writes[0] % 300 == 0:
                cut = time.time() - ACCESS_KEEP_DAYS * 86400
                with open(ACCESS_FILE) as f:
                    rows = [l for l in f.read().splitlines() if json.loads(l)["ts"] > cut][-ACCESS_KEEP_LINES:]
                with open(ACCESS_FILE, "w") as f:
                    f.write("\n".join(rows) + "\n")
    except Exception:
        pass            # a logging problem must never break the page


def access_summary(n=40, now=None):
    now = now or time.time()
    try:
        with open(ACCESS_FILE) as f:
            rows = [json.loads(l) for l in f.read().splitlines()[-4000:]]
    except (OSError, ValueError):
        return {"recent": [], "failed_24h": 0, "failed_ips": []}
    names = {l["id"]: l["name"] for l in links()}
    bad = [r for r in rows if r["link"] == "bad" and r["ts"] > now - 86400]
    ips = {}
    for r in bad:
        ips[r["ip"]] = ips.get(r["ip"], 0) + 1
    recent = [{**r, "name": names.get(r["link"], "(removed link)" if r["link"] != "bad" else "bad link")} for r in rows][-n:][::-1]
    return {"recent": recent, "failed_24h": len(bad), "failed_ips": sorted(ips.items(), key=lambda kv: -kv[1])[:3]}


def summary(now=None):
    """Every link with its visit counts, for the owner's Sharing card."""
    now = now or time.time()
    seen = _read(VISITS_FILE, {})
    week = time.strftime("%Y-%m-%d", time.localtime(now - 6 * 86400))
    out = []
    for l in links():
        d = seen.get(l["id"], {})
        idle = int((now - max(d.get("last", 0), l.get("created", 0))) / 86400)
        out.append({"id": l["id"], "name": l["name"], "note": l["note"], "token": l["token"], "created": l["created"], "expires": l["expires"],
                    "expired": expired(l, now), "max_days": l["max_days"], "sections": l["sections"], "welcome": bool(l["welcome"]), "notify": l["notify"], "graphs": bool(l.get("graphs")),
                    "full": bool(l.get("full")), "visits": d.get("total", 0), "last": d.get("last", 0), "idle_days": idle,
                    "week": sum(n for day, n in d.get("days", {}).items() if day >= week)})
    return sorted(out, key=lambda r: -r["created"])


# ------------------------------------------------------------------ what the public may see
def _own_names():
    names = {config.HOSTNAME.lower()} if getattr(config, "HOSTNAME", "") else set()
    return {n for n in names if len(n) >= 3}


def scrub(text):
    """Remove addresses, URLs and this machine's names from free text."""
    s = str(text)
    s = URL.sub("[link]", s)
    s = MAC.sub("[device]", s)
    s = IPV4.sub("[address]", s)
    s = IPV6.sub("[address]", s)
    s = HOSTLIKE.sub("[name]", s)
    for n in _own_names():
        s = re.sub(re.escape(n), "[this device]", s, flags=re.I)
    return s


def _scrub_deep(x):
    if isinstance(x, str):
        return scrub(x)
    if isinstance(x, list):
        return [_scrub_deep(i) for i in x]
    if isinstance(x, dict):
        return {k: _scrub_deep(v) for k, v in x.items()}
    return x


def guard(payload):
    """Last line of defence: refuse to serve anything that still looks like it holds an address or this machine's name."""
    blob = json.dumps(payload)
    for pat in (IPV4, IPV6, MAC, URL):
        if pat.search(blob):
            raise ShareError("shared view refused: it still contained something address-like")
    for n in _own_names():
        if n in blob.lower():
            raise ShareError("shared view refused: it still contained this device's name")
    return payload


def sanitize(summary, ai=None, link=None):
    """Whitelisted copy of build()'s output for public viewing, limited to the sections this link may open."""
    allow = set((link or {}).get("sections") or SECTION_KEYS)
    ts = summary.get("troubleshoot") or {}

    def day(d):
        return {"date": d["date"], "count": d["count"], "total_seconds": d["total_seconds"], "longest_seconds": d["longest_seconds"],
                "causes": d["causes"], "by_hour": d["by_hour"],
                "outages": [{"start": o["start"], "end": o["end"], "start_ts": o["start_ts"], "seconds": o["seconds"], "cause": o["cause"],
                             "cause_label": o["cause_label"], "offline_seconds": o.get("offline_seconds"),
                             "longest_drop_seconds": o.get("longest_drop_seconds"),
                             "evidence": [e for e in o["evidence"] if e["type"] in EVIDENCE_TYPES]} for o in d["outages"]]}

    out = {"days": summary["days"], "generated": summary["generated"], "count": summary["count"], "total_seconds": summary["total_seconds"],
           "longest_seconds": summary["longest_seconds"], "quiet_days": summary["quiet_days"],
           "episodes": summary["episodes"] if "bursts" in allow else [],
           "day_list": [day(d) for d in summary["day_list"]] if "days" in allow else [],
           "causes": [{"title": c.get("title"), "confidence": c.get("confidence"), "why": c.get("why"),
                       "try": [x for x in c.get("try") or [] if not OWNER_ONLY.search(x)]} for c in summary["causes"]] if "causes" in allow else []}

    t = {}
    w = ts.get("weather")
    if "weather" in allow and w and not w.get("error"):
        t["weather"] = {k: w.get(k) for k in ("enough", "findings", "hours_logged", "outages_matched", "factors", "same_hours")}
    c = ts.get("compare")
    if "compare" in allow and c and not c.get("error"):
        t["compare"] = {k: c.get(k) for k in ("available", "window", "quiet_day", "rows", "weather", "verdict", "reason")}
    m = ts.get("modem")
    if "modem" in allow and m and not m.get("error"):
        t["modem"] = ({"state": "collecting", "levels_bad": m.get("levels_bad"), "findings": m.get("findings")} if m.get("state") == "collecting"
                      else {"state": "not_collecting", "message": "Modem signal levels are not being recorded for this connection."})
    b = ts.get("baseline")
    if "causes" in allow and b and not b.get("error"):
        t["baseline"] = {k: b.get(k) for k in ("state", "message", "baseline_per_day", "recent_per_day")}
    if "pack" in allow and ts.get("provider_pack") and not isinstance(ts["provider_pack"], dict):
        t["provider_pack"] = ts["provider_pack"]
    out["troubleshoot"] = t
    if summary.get("setup") in netsetup.SETUPS + ("mixed",):
        out["setup"] = summary["setup"]
    if summary.get("hours"):
        out["hours"] = summary["hours"]
    out["charts"] = outage_charts.with_svg(summary.get("charts")) if "charts" in allow else []
    out["ai"] = ({"configured": False, "analysis": {"text": ai["text"], "model": ai.get("model", ""), "generated": ai.get("generated", ""), "cached": True}}
                 if ai and "ai" in allow else {"configured": False, "analysis": None})
    out["share"] = {"expires": (link or {}).get("expires") or 0, "max_days": (link or {}).get("max_days"), "welcome": (link or {}).get("welcome", ""),
                    "name": (link or {}).get("name", "")}
    return guard(_scrub_deep(out))


# ------------------------------------------------------------------ where the link points, and whether the public can reach it
PATH = "/netmon"            # like hamai's /hub: only this path on the Funnel port is public


def share_port():
    return config.get_int("SHARE_PORT", 10000)       # Funnel only allows 443, 8443 and 10000


def _tailscale_json(*args):
    import subprocess
    try:
        out = subprocess.run(["tailscale", *args, "--json"], capture_output=True, text=True, timeout=6, check=True).stdout
        return json.loads(out)
    except Exception:
        return None


def public_status():
    """{"base_url", "port", "public", "serving"}: public is True only if Funnel is ON for the share port and the share path is mapped."""
    port = share_port()
    override = (config.get("SHARE_URL") or "").rstrip("/")
    st = _tailscale_json("status")
    host = ((st or {}).get("Self") or {}).get("DNSName", "").rstrip(".")
    srv = _tailscale_json("serve", "status") or {}
    key = f"{host}:{port}"
    mapped = bool(host) and PATH in ((srv.get("Web") or {}).get(key, {}).get("Handlers") or {})
    public_on = mapped and bool((srv.get("AllowFunnel") or {}).get(key))
    base = override or (f"https://{host}" + ("" if port == 443 else f":{port}") + PATH if host else "")
    return {"base_url": base, "port": port, "public": public_on, "serving": mapped}
