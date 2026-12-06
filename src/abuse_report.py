#!/usr/bin/env python3
"""Reports router login attempts from outside your home network to the network's abuse contact, with evidence.

Reads the attempts router_analysis.py already finds, looks up who is responsible for each address (RDAP, with a
fallback to the regional registry WHOIS server), and emails that network's published abuse contact the times and
outcomes recorded here. Nothing is sent for an address until it has made at least MIN_ATTEMPTS attempts, and not
again for the same address until COOLDOWN_DAYS after the last report, so one network is not emailed every day
while it keeps trying. Reports are capped at MAX_PER_RUN per run, so a parsing mistake cannot turn into a flood
of email. A run that finds no abuse contact, or whose lookup fails, skips that address and tries again next time.

The Outside Logins page uses the same lookups, rules and record: there the owner reads the exact email first and
sends it by hand (draft() and send_reviewed()).

Needs netmon's own outgoing mail (set up for alerts) to send; the report comes from your configured From address.

`netmon run abuse_report` runs it now. `netmon run abuse_report --dry-run` looks everything up and prints what
would be sent, without emailing or recording anything.
"""
import fcntl
import hashlib
import ipaddress
import json
import logging
import os
import re
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone

import requests

import config
import events
import mailer
import router_analysis
import router_log

STATE_FILE = config.DATA_DIR / "abuse_reports.json"
LOOKUP_CACHE_FILE = config.DATA_DIR / "abuse_lookup_cache.json"
SENT_FILE = config.DATA_DIR / "abuse_sent.json"                  # what was sent, word for word
LOCK_FILE = config.DATA_DIR / "abuse_reports.lock"

# User-tunable (see netmon.conf.example); the numbers here are also the defaults.
MIN_ATTEMPTS = config.get_int("ABUSE_MIN_ATTEMPTS", 3)          # a single stray attempt is not worth anyone's time
COOLDOWN_DAYS = config.get_int("ABUSE_COOLDOWN_DAYS", 14)       # don't re-report an address that is still trying until this long after the last report
MAX_PER_RUN = config.get_int("ABUSE_MAX_PER_RUN", 5)            # a safety cap, independent of how many addresses look reportable
LOOKUP_CACHE_DAYS = 7        # who holds an address range rarely changes
LOOKUP_TIMEOUT = 10
RDAP_BOOTSTRAP = "https://rdap.org/ip/{}"
BRUTE_WINDOW_S, BRUTE_IN_WINDOW, BRUTE_TOTAL = 600, 5, 20   # what the page calls brute force
EVIDENCE_MAX = 200           # evidence lines in one email, the newest
HISTORY_KEEP = 200
ROWS_MAX = 200               # addresses listed on the page
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,24}")
SHARED_RANGES = [ipaddress.ip_network(n) for n in ("100.64.0.0/10", "0.0.0.0/8")]     # carrier-grade NAT and Tailscale; "this network"
_thread_lock = threading.Lock()


def _read(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write(path, data):
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def recent_outside_logins(days=1, now=None):
    """{ip: [(t, via, outcome), ...]} for every address outside the home network seen failing or being rejected
    at login. A successful login is never counted: it may be the router's owner using remote access legitimately,
    and reporting that to the network's abuse desk would be reporting the owner's own activity as an attack."""
    now = now or time.time()
    out = {}
    with router_analysis._lock:
        for s in router_analysis.summaries(router_log.LOG_DIR, now - days * 86400):
            for t, net, ip, via, outcome in s.logins:
                if outcome not in ("failed", "rejected"):
                    continue
                if t < now - days * 86400:
                    continue
                if router_analysis.where(ip) != "outside":
                    continue
                out.setdefault(canonical(ip), []).append((t, via, outcome))
    return out


@contextmanager
def _locked():
    """One writer of the report record at a time, whether it is the page or the timer."""
    with _thread_lock, open(LOCK_FILE, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def _clean(text, limit=80):
    """One line of printable text: what a lookup service says goes into an email and onto a page."""
    return " ".join("".join(c if c.isprintable() else " " for c in str(text)).split())[:limit]


def valid_email(address):
    return bool(address) and len(address) <= 254 and bool(EMAIL_RE.fullmatch(address))


def canonical(address):
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return address
    return str(ip.ipv4_mapped if ip.version == 6 and ip.ipv4_mapped else ip)


def reportable_address(address):
    """False for addresses that belong to no one provider who could act."""
    try:
        ip = ipaddress.ip_address(canonical(address))
    except ValueError:
        return False
    if ip.is_multicast or ip.is_unspecified or (ip.version == 4 and ip.is_reserved):
        return False
    return router_analysis.where(str(ip)) == "outside" and not any(ip in n for n in SHARED_RANGES)


def _entity_email(entities, roles):
    for e in entities or []:
        if roles & set(e.get("roles") or []):
            for item in (e.get("vcardArray") or [None, []])[1]:
                if item[0] == "email" and item[3]:
                    return item[3]
        found = _entity_email(e.get("entities"), roles)
        if found:
            return found
    return None


def _is_range(text):
    """True for a "network name" that is only addresses, e.g. "192.0.2.0 - 192.0.2.255" or "192.0.2.0/24"."""
    return bool(re.fullmatch(r"[0-9A-Fa-f.:]+(?:/\d+)?(?:\s*-\s*[0-9A-Fa-f.:]+)?", str(text).strip())) and any(c in str(text) for c in ".:")


def _registrant_name(entities):
    for e in entities or []:
        if "registrant" in (e.get("roles") or []):
            for item in (e.get("vcardArray") or [None, []])[1]:
                if item[0] == "fn" and item[3]:
                    return item[3]
    return None


def _rdap_lookup(ip):
    """(abuse_email, network_description) from RDAP, or (None, description) if no abuse contact is published."""
    r = requests.get(RDAP_BOOTSTRAP.format(ip), timeout=LOOKUP_TIMEOUT, headers={"Accept": "application/rdap+json"})
    r.raise_for_status()
    data = r.json()
    name = data.get("name") or data.get("handle") or ip
    if _is_range(name):
        name = _registrant_name(data.get("entities")) or name
    country = data.get("country")
    desc = f"{name} ({country})" if country else name
    email = _entity_email(data.get("entities"), {"abuse"})
    if not email:
        email = _entity_email(data.get("entities"), {"administrative", "technical", "registrant"})
    return email, desc


def lookup(ip, cache=None, now=None):
    """Cached (abuse_email, description) for `ip`. Never raises; (None, None) if the lookup fails."""
    now = now or time.time()
    cache = cache if cache is not None else _read(LOOKUP_CACHE_FILE, {})
    hit = cache.get(ip)
    stale = hit and not hit.get("named") and _is_range(str(hit.get("desc")).split(" (")[0])     # cached before owners were named
    if hit and not stale and now - hit.get("t", 0) < LOOKUP_CACHE_DAYS * 86400:
        return hit.get("email"), hit.get("desc")
    try:
        email, desc = _rdap_lookup(ip)
    except Exception as e:
        logging.warning("abuse_report: RDAP lookup for %s failed: %s", ip, e)
        return None, None
    desc = _clean(desc)
    email = email.strip() if isinstance(email, str) else None
    email = email if valid_email(email) else None
    cache[ip] = {"email": email, "desc": desc, "t": now, "named": True}
    _write(LOOKUP_CACHE_FILE, cache)
    return email, desc


def enabled():
    """Whether ABUSE_REPORT_ENABLED in netmon.conf turns this on. Off by default: it emails a third party
    automatically, with no review step, the moment an address crosses the threshold."""
    return str(config.get("ABUSE_REPORT_ENABLED", "false")).strip().lower() == "true"


def _eligible(ip, attempts, state, now):
    if len(attempts) < MIN_ATTEMPTS:
        return False
    last = state.get(ip, {}).get("last_reported")
    return not last or now - last >= COOLDOWN_DAYS * 86400


def build_email(ip, desc, attempts):
    attempts = sorted(attempts)
    first, last = attempts[0][0], attempts[-1][0]
    counts = {}
    for _, via, outcome in attempts:
        counts[outcome] = counts.get(outcome, 0) + 1
    outcomes = ", ".join(f"{n} {o}" for o, n in sorted(counts.items(), key=lambda kv: -kv[1]))
    lines = "\n".join(f"{datetime.fromtimestamp(t, timezone.utc).isoformat(timespec='seconds')}  via {via}: {outcome}"
                       for t, via, outcome in attempts[-EVIDENCE_MAX:])
    if len(attempts) > EVIDENCE_MAX:
        lines = f"(the newest {EVIDENCE_MAX} of {len(attempts)})\n{lines}"
    subject = f"Unauthorised router login attempts from {ip}"
    body = (
        f"Hello,\n\n"
        f"A home router logged {len(attempts)} login attempts from {ip} ({desc}) between "
        f"{datetime.fromtimestamp(first, timezone.utc).isoformat(timespec='seconds')} and "
        f"{datetime.fromtimestamp(last, timezone.utc).isoformat(timespec='seconds')} UTC. "
        f"They were not authorised by the router's owner. Outcome: {outcomes}.\n\n"
        f"Evidence (UTC):\n{lines}\n\n"
        f"Please investigate and take appropriate action against this activity.\n\n"
        f"Thank you.\n"
    )
    return subject, body


def _record(state, ip, email, subject, body, attempts, desc, how, result, now, error=None):
    """Keep what was sent. A message that was sent, or may have been, starts the cooldown; a clean failure does not."""
    history = _read(SENT_FILE, [])
    history.append({"t": now, "ip": ip, "to": email, "subject": subject, "body": body, "how": how, "result": result,
                    "error": error})
    _write(SENT_FILE, history[-HISTORY_KEEP:])
    if result == "failed":
        return
    state[ip] = {"last_reported": now, "times_reported": state.get(ip, {}).get("times_reported", 0) + 1,
                 "email": email, "attempts": attempts}
    _write(STATE_FILE, state)
    events.record("abuse_report", f"Reported {ip} to {email}", f"{attempts} attempts, {desc}",
                  severity="info", ts=now, key=f"abuse:{ip}:{int(now // 86400)}")


def _deliver_report(email, subject, body, send):
    """(result, error): "sent", "unconfirmed" (it may have gone) or "failed". No location tag: the provider gets
    exactly the subject shown on the page, and not the name given to this network."""
    cfg = dict(mailer.load_config())
    cfg["to_address"] = email
    try:
        send(subject, body, cfg=cfg, tag=False, retry=False)
    except Exception as e:
        logging.error("abuse_report: could not email %s: %s", email, e)
        return ("unconfirmed" if "may already have been delivered" in str(e) else "failed"), str(e)
    return "sent", None


def run(days=1, dry_run=False, now=None, send=mailer.send_email):
    """Looks up and, unless `dry_run`, reports eligible addresses. Returns the list of reports (sent or would-be)."""
    now = now or time.time()
    with _locked():
        state = _read(STATE_FILE, {})
        cache = _read(LOOKUP_CACHE_FILE, {})
        logins = recent_outside_logins(days, now)
        reported = []
        for ip, attempts in sorted(logins.items(), key=lambda kv: -len(kv[1])):
            if len(reported) >= MAX_PER_RUN:
                break
            if not reportable_address(ip) or not _eligible(ip, attempts, state, now):
                continue
            if ip in _let_in(now):                       # it may be the owner mistyping before getting in
                continue
            email, desc = lookup(ip, cache, now)
            if not email:
                continue
            subject, body = build_email(ip, desc, attempts)
            reported.append({"ip": ip, "email": email, "desc": desc, "attempts": len(attempts), "subject": subject, "body": body})
            if dry_run:
                continue
            result, error = _deliver_report(email, subject, body, send)
            if error:
                reported[-1]["error"] = error
            _record(state, ip, email, subject, body, len(attempts), desc, "automatic", result, now, error)
        return reported


# ------------------------------------------------------------- the Outside Logins page
def all_outside_logins(days, net_id=None, now=None):
    """{ip: [(t, via, outcome), ...]}, every outcome, for addresses outside the home network."""
    now = now or time.time()
    since = now - days * 86400
    out = {}
    with router_analysis._lock:
        for s in router_analysis.summaries(router_log.LOG_DIR, since):
            for t, net, ip, via, outcome in s.logins:
                if t >= since and (net_id is None or net == net_id) and router_analysis.where(ip) == "outside":
                    out.setdefault(canonical(ip), []).append((t, via, outcome))
    for rows in out.values():
        rows.sort()
    return out


def _let_in(now):
    """Addresses with a login line, anywhere in the kept log, that is neither a failure nor a rejection."""
    return {ip for ip, rows in all_outside_logins(router_log.KEEP_DAYS, now=now).items()
            if any(o not in ("failed", "rejected") for _, _, o in rows)}


def peak(times, window=BRUTE_WINDOW_S):
    """The most events inside any one window."""
    times, first, best = sorted(times), 0, 0
    for i, t in enumerate(times):
        while t - times[first] > window:
            first += 1
        best = max(best, i - first + 1)
    return best


def brute_force(times):
    """Why these failed or rejected attempts look like password guessing, or None."""
    most = peak(times)
    if most >= BRUTE_IN_WINDOW:
        return f"{most} attempts within {BRUTE_WINDOW_S // 60} minutes"
    if len(times) >= BRUTE_TOTAL:
        return f"{len(times)} attempts in the period"
    return None


def _why_not(ip, bad, let_in, state, contact, now):
    if let_in:
        return "A login line from this address does not report a failure, so it may have got in, or be you. Not offered for reporting."
    if not reportable_address(ip):
        return "This address belongs to no single provider that could act on a report."
    if len(bad) < MIN_ATTEMPTS:
        return f"Fewer than {MIN_ATTEMPTS} failed or rejected attempts in this period."
    last = state.get(ip, {}).get("last_reported")
    if last and now - last < COOLDOWN_DAYS * 86400:
        return f"Already reported; it can be reported again {COOLDOWN_DAYS} days after that."
    if contact is None:
        return "The provider has not been looked up yet."
    if not valid_email(contact.get("email")):
        return "The registry publishes no usable abuse contact for this address."
    return None


def overview(days=7, net_id=None, now=None):
    """What the page shows. Uses only lookups already made (see look_up)."""
    now = now or time.time()
    logins = all_outside_logins(days, net_id, now)
    let_in = _let_in(now)
    state, cache = _read(STATE_FILE, {}), _read(LOOKUP_CACHE_FILE, {})
    rows = []
    for ip, found in logins.items():
        bad = [x for x in found if x[2] in ("failed", "rejected")]
        times = [t for t, _, _ in bad]
        contact = cache.get(ip) if now - cache.get(ip, {}).get("t", 0) < LOOKUP_CACHE_DAYS * 86400 else None
        last = state.get(ip, {}).get("last_reported")
        why = _why_not(ip, bad, ip in let_in, state, contact, now)
        rows.append({"ip": ip, "failed": sum(o == "failed" for _, _, o in bad), "rejected": sum(o == "rejected" for _, _, o in bad),
                     "other": len(found) - len(bad), "first": found[0][0], "last": found[-1][0],
                     "usual_gap_s": router_analysis.usual_gap(times), "peak": peak(times), "brute_force": brute_force(times),
                     "via": sorted({v for _, v, _ in found}), "looked_up": contact is not None,
                     "provider": contact.get("desc") if contact else None, "abuse_email": contact.get("email") if contact else None,
                     "public": reportable_address(ip), "let_in": ip in let_in,
                     "last_reported": last, "again_after": last + COOLDOWN_DAYS * 86400 if last else None,
                     "can_report": why is None, "why_not": why,
                     "attempts": [{"t": t, "via": v, "outcome": o} for t, v, o in found[-50:]][::-1]})
    rows.sort(key=lambda r: (not r["let_in"], -(r["failed"] + r["rejected"]), -r["last"]))
    mail = mailer.load_config()
    return {"days": days, "now": now, "addresses": len(rows), "rows": rows[:ROWS_MAX],
            "history": _read(SENT_FILE, [])[::-1][:50], "mail_ready": bool(mail.get("smtp_host") and mail.get("from_address")),
            "automatic": enabled(), "min_attempts": MIN_ATTEMPTS, "cooldown_days": COOLDOWN_DAYS,
            "brute": {"window_s": BRUTE_WINDOW_S, "in_window": BRUTE_IN_WINDOW, "total": BRUTE_TOTAL}}


def look_up(ip, days=30, now=None):
    """Find who is responsible for an address that is in the router's login lines (and no other)."""
    now = now or time.time()
    ip = canonical(ip)
    if ip not in all_outside_logins(days, now=now) or not reportable_address(ip):
        raise ValueError("That address is not an outside address in the router's login lines.")
    with _locked():
        email, desc = lookup(ip, _read(LOOKUP_CACHE_FILE, {}), now)
    if desc is None:
        raise ValueError("The lookup failed. Try again later.")
    return {"ip": ip, "abuse_email": email, "provider": desc}


def draft(ip, days=7, net_id=None, now=None):
    """The exact email that send_reviewed() would send. ValueError says why there is none."""
    now = now or time.time()
    ip = canonical(ip)
    found = all_outside_logins(days, net_id, now).get(ip)
    if not found:
        raise ValueError("No login lines from that address in this period.")
    bad = [x for x in found if x[2] in ("failed", "rejected")]
    state, cache = _read(STATE_FILE, {}), _read(LOOKUP_CACHE_FILE, {})
    contact = cache.get(ip) if now - cache.get(ip, {}).get("t", 0) < LOOKUP_CACHE_DAYS * 86400 else None
    why = _why_not(ip, bad, ip in _let_in(now), state, contact, now)
    if why:
        raise ValueError(why)
    subject, body = build_email(ip, contact["desc"], bad)
    sender = mailer.load_config().get("from_address") or ""
    review = hashlib.sha256("\0".join((sender, contact["email"], subject, body)).encode()).hexdigest()
    return {"ip": ip, "to": contact["email"], "from": sender, "subject": subject, "body": body, "review": review,
            "attempts": len(bad), "provider": contact["desc"]}


def send_reviewed(ip, review, days=7, net_id=None, now=None, send=mailer.send_email):
    """Send the email the owner read. `review` is the id draft() gave with it: if anything differs now, nothing is sent."""
    now = now or time.time()
    with _locked():
        d = draft(ip, days, net_id, now)
        if review != d["review"]:
            raise ValueError("The email has changed since you read it (new attempts, or new details). Review it again.")
        result, error = _deliver_report(d["to"], d["subject"], d["body"], send)
        _record(_read(STATE_FILE, {}), d["ip"], d["to"], d["subject"], d["body"], d["attempts"], d["provider"], "by hand", result, now, error)
    return {"result": result, "error": error, "to": d["to"]}


if __name__ == "__main__":
    config.setup_logging("abuse_report")
    dry_run = "--dry-run" in sys.argv[1:]
    if not dry_run and not enabled():
        print("Abuse reporting is off (set ABUSE_REPORT_ENABLED=true in netmon.conf to turn it on; "
              "use --dry-run to preview without sending anything).")
        sys.exit(0)
    results = run(dry_run=dry_run)
    if not results:
        print("Nothing to report.")
    for r in results:
        status = r.get("error") and f"FAILED: {r['error']}" or "sent" if not dry_run else "would send"
        print(f"{r['ip']} -> {r['email']} ({r['attempts']} attempts, {r['desc']}): {status}")
