#!/usr/bin/env python3
"""Daily self-check: is the monitor itself still measuring properly?

Looks for the quiet failures that make reports wrong without anything crashing: a ping target that stopped answering, a drop
log about to throw away recent history, gaps in the recorded data, collectors that stopped or record impossible values, alert
rules that no longer work, and failed or stopped services. It only reports and changes nothing. Results go to data/selfcheck.json; a problem not seen on the previous run is also put on the Timeline and
sent through the alert channels.

`netmon run selfcheck` runs it now.
"""
import json
import logging
import os
import subprocess
import time
from datetime import date, timedelta

import alerts
import blipmon
import changescore
import config
import events
import netsetup
from network_id import get_network_id

RESULT_FILE = config.DATA_DIR / "selfcheck.json"
HISTORY_FILE = config.DATA_DIR / "selfcheck_history.json"    # which problems occurred each day, for the weekly review
HISTORY_DAYS = 400
DIGEST_STALE_DAYS = 8
LOG_FULL = 0.9              # share of the drop log in use before its age matters
KEEP_DAYS = 90              # the history the reports can ask for
GAP_BUCKET_MIN = 15
MAX_GAPS = 4                # empty quarter-hours in a day (one hour) before it is worth saying
STALE_MIN = {"network_up": ("Connection checks", 10), "blip_loss_percent": ("Short-drop monitor", 10), "weather": ("Weather log", 120)}
# Collectors that may be switched off or not apply here: stale only if they recorded something in the last 30 days. Minutes.
COLLECTOR_STALE_MIN = {"cpu_temp_c": 15, "link_speed_mbps": 20, "pi_undervoltage_now": 20, "packet_loss_percent": 30,
                       "dns_resolver_up": 30, "devices_total": 30, "service_up": 30, "call_quality_mos": 30, "path_loss_hop": 60,
                       "wifi_nearby_aps": 60, "speedtest_download_mbps": 120, "multispeed_down_mbps": 1500, "ports_open_total": 1500}
# the lowest and highest values that can be real
VALID = {"network_up": (0, 1), "ping_latency_ms": (0, 60000), "packet_loss_percent": (0, 100), "blip_loss_percent": (0, 100),
         "dns_resolver_up": (0, 1), "service_up": (0, 1), "cpu_temp_c": (-20, 120), "ram_usage_percent": (0, 100),
         "disk_free_percent": (0, 100), "call_quality_mos": (1, 4.5), "speedtest_download_mbps": (0, 100000),
         "speedtest_upload_mbps": (0, 100000)}
RULE_FAILING_H = 6          # no successful query for this long
RULE_SILENT_H = 48          # data arriving but the rule has had no value for this long
BASELINE_LEARNING_DAYS = 14
CORE_UNITS = ("netmon-api.service", "netmon-web.service", "netmon-blip.service", "netmon-routerlog.service",
              "netcheck.timer", "sys_monitor.timer",
              "path_monitor.timer", "weather.timer", "alerts.timer", "backup.timer")


def _problem(key, text):
    return {"id": key, "text": text}


def check_targets(query, nf):
    rows = {t: query(f"SELECT mean(value) AS v FROM blip_loss_percent WHERE time > now() - 24h AND target = '{t}' AND {nf}{blipmon.segment_clause(t)}")
            for t in ("gateway", "isp", "internet", "internet2")}
    loss = {t: r[0]["v"] for t, r in rows.items() if r and r[0].get("v") is not None}
    names = {"gateway": f"your {netsetup.words().gw}", "isp": "your provider's first hop", "internet": "the main ping target", "internet2": "the second ping target"}
    working = [v for v in loss.values() if v < 50]
    return [_problem(f"dead_target_{t}", f"{names[t].capitalize()} lost {v:.0f}% of pings in the last day while other targets answered, "
                                         "so it is probably ignoring pings and its figures cannot be trusted.")
            for t, v in loss.items() if v >= 90 and working]


def check_logs(blips, now, cap=None):
    cap = cap or blipmon.BLIPS_MAX
    if len(blips) < LOG_FULL * cap:
        return []
    days = (now - min(b["t"] for b in blips)) / 86400
    if days >= KEEP_DAYS:
        return []
    return [_problem("drop_log_full", f"The short-drop log is {100 * len(blips) / cap:.0f}% full and reaches back only {days:.0f} days; "
                                      f"older drops are being discarded before {KEEP_DAYS} days.")]


def check_data(query, nf, now):
    out = []
    for measurement, (name, limit) in STALE_MIN.items():
        rows = query(f"SELECT * FROM {measurement} WHERE time > now() - 7d AND {nf} ORDER BY time DESC LIMIT 1")
        age = (now - rows[0]["time"]) / 60 if rows else None
        if age is None or age > limit:
            when = "nothing in the last week" if age is None else f"nothing for {age:.0f} minutes"
            out.append(_problem(f"stale_{measurement}", f"{name}: {when} (expected within {limit} minutes)."))
    rows = query(f"SELECT count(value) AS n FROM network_up WHERE time > now() - 24h AND {nf} GROUP BY time({GAP_BUCKET_MIN}m) fill(0)")
    inner = rows[1:-1]                              # the first and last buckets are only partly inside the day
    # A new network id (the Pi moved) has no history: time before its first reading is not a gap in the checks.
    first = query(f"SELECT first(value) AS v FROM network_up WHERE time > now() - 24h AND {nf}")
    if first and first[0].get("time") is not None:
        inner = [r for r in inner if r.get("time") is None or r["time"] > first[0]["time"]]
    empty = sum(1 for r in inner if not r.get("n"))
    if empty >= MAX_GAPS:
        out.append(_problem("data_gaps", f"Connection checks are missing for about {empty * GAP_BUCKET_MIN} minutes of the last day "
                                         "(the Pi may have been off, or the check stopped)."))
    return out


def check_collectors(query, nf, now):
    out = []
    for measurement, limit in COLLECTOR_STALE_MIN.items():
        rows = query(f'SELECT last("value") AS v FROM {measurement} WHERE time > now() - 30d AND {nf}')
        age = (now - rows[0]["time"]) / 60 if rows else None
        if age is not None and age > limit:
            out.append(_problem(f"stale_{measurement}", f"{measurement}: nothing for {age:.0f} minutes (expected within {limit} minutes)."))
    for measurement, (low, high) in VALID.items():
        rows = query(f'SELECT min("value") AS lo, max("value") AS hi FROM {measurement} WHERE time > now() - 24h AND {nf}')
        if rows and rows[0].get("lo") is not None and (rows[0]["lo"] < low or rows[0]["hi"] > high):
            out.append(_problem(f"bad_value_{measurement}", f"{measurement}: recorded {rows[0]['lo']} to {rows[0]['hi']} in the last day; "
                                                            f"real values are between {low} and {high}."))
    return out


def check_rules(query, nid, now, rules, health):
    """Enabled alert rules that fail every time, or get no value although their data is arriving."""
    if health.get("_network") != nid:
        return []
    out = []
    for r in rules:
        h = health.get(r["id"])
        if not r["enabled"] or not h or now - h["tried"] > 3600:     # alerts not running is the services check's job
            continue
        if now - h.get("ok", h["first"]) > RULE_FAILING_H * 3600:
            out.append(_problem(f"rule_failing_{r['id']}", f"Alert rule '{r['name']}' has failed every time for over {RULE_FAILING_H} hours."))
            continue
        if now - h.get("value", h["first"]) <= RULE_SILENT_H * 3600:
            continue
        if r.get("type") == "baseline" and now - h["first"] < BASELINE_LEARNING_DAYS * 86400:
            continue
        where = ["time > now() - 24h"] + ([f"(network_id = '{nid}' OR network_id = '')"] if r.get("network") else [])
        where += [f"\"{k}\" = '{v}'" for k, v in (r.get("tags") or {}).items()]
        rows = query(f'SELECT count("value") AS n FROM "{r["measurement"]}" WHERE {" AND ".join(where)}')
        if rows and rows[0].get("n"):
            out.append(_problem(f"rule_silent_{r['id']}", f"Alert rule '{r['name']}' has had no value for over {RULE_SILENT_H} hours "
                                                          "although its data is arriving, so it cannot fire."))
    return out


def load_rule_health():
    try:
        with open(alerts.HEALTH_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}                       # alerts have not run since this was installed


def unit_states(units, run=subprocess.run):
    r = run(["systemctl", "--user", "is-active", *units], capture_output=True, text=True, timeout=20)
    return dict(zip(units, r.stdout.split()))


def failed_units(run=subprocess.run):
    r = run(["systemctl", "--user", "list-units", "--state=failed", "--no-legend", "--plain"], capture_output=True, text=True, timeout=20)
    return [line.split()[0] for line in r.stdout.splitlines() if line.split()]


def check_services(states, failed):
    out = [_problem(f"stopped_{u}", f"{u} is {s}.") for u, s in states.items() if s != "active" and u not in failed]
    return out + [_problem(f"failed_{u}", f"{u} failed on its last run.") for u in failed]


def check_review(now):
    """The weekly review digest has stopped appearing. Says nothing before the first one."""
    times = [p.stat().st_mtime for p in (config.DATA_DIR / "digests").glob("digest-*.json")]
    if not times or now - max(times) <= DIGEST_STALE_DAYS * 86400:
        return []
    return [_problem("review_stale", f"Weekly review: no digest for {(now - max(times)) / 86400:.0f} days.")]


def record_history(problems, now):
    """Add today's problem ids to the history. A day with an empty list was checked and found nothing."""
    try:
        with open(HISTORY_FILE) as f:
            history = json.load(f)
    except FileNotFoundError:
        history = {}                    # a damaged file raises instead: saving over it would lose the history
    day = date.fromtimestamp(now)
    history[day.isoformat()] = sorted(set(history.get(day.isoformat(), [])) | {p["id"] for p in problems})
    cutoff = (day - timedelta(days=HISTORY_DAYS)).isoformat()
    tmp = f"{HISTORY_FILE}.tmp"
    with open(tmp, "w") as f:
        json.dump({d: ids for d, ids in sorted(history.items()) if d >= cutoff}, f, indent=1)
    os.replace(tmp, HISTORY_FILE)


def run_checks(now=None, net_id=None, query=alerts.influx_query):
    """(problems, errors). A check that cannot run is reported as a problem rather than counted as a pass."""
    now = now or time.time()
    nid = net_id or get_network_id()
    nf = f"(network_id = '{nid}' OR network_id = '')"
    checks = (("ping targets", lambda: check_targets(query, nf)),
              ("logs", lambda: check_logs(blipmon.load_blips(), now)),
              ("recorded data", lambda: check_data(query, nf, now)),
              ("collectors", lambda: check_collectors(query, nf, now)),
              ("alert rules", lambda: check_rules(query, nid, now, alerts.effective_rules(), load_rule_health())),
              ("services", lambda: check_services(unit_states(CORE_UNITS), failed_units())),
              ("review", lambda: check_review(now)))
    problems = []
    for name, check in checks:
        try:
            problems += check()
        except Exception as e:
            logging.error("self-check of %s failed: %s", name, e)
            problems.append(_problem(f"check_{name}", f"The check of {name} could not run: {e}"))
    return problems


def load_result():
    try:
        with open(RESULT_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def report(problems, now=None):
    """Save the result and announce problems that were not there last time. Returns the new ones."""
    now = now or time.time()
    before = {p["id"] for p in load_result().get("problems", [])}
    new = [p for p in problems if p["id"] not in before]
    tmp = f"{RESULT_FILE}.tmp"
    with open(tmp, "w") as f:
        json.dump({"time": now, "problems": problems}, f, indent=1)
    os.replace(tmp, RESULT_FILE)
    if new:
        body = "\n".join(p["text"] for p in new)
        title = f"Self-check: {len(new)} new problem{'' if len(new) == 1 else 's'}"
        events.record("selfcheck", title, body, "warning", ts=now)
        for channel, error in alerts.deliver(title, body, "warning"):
            if error:
                logging.error("could not send self-check by %s: %s", channel, error)
    return new


def main():
    config.setup_logging("selfcheck")
    problems = run_checks()
    new = report(problems)
    try:
        record_history(problems, time.time())
    except Exception as e:
        logging.error("could not save the self-check history: %s", e)
    try:
        changescore.collect(problems)
        changescore.score_due()
    except Exception as e:                         # scoring must never fail the self-check
        logging.error("change scoring failed: %s", e)
    logging.info("self-check: %d problem(s), %d new", len(problems), len(new))
    print("\n".join(f"- {p['text']}" for p in problems) if problems else "Self-check passed: no problems found.")


if __name__ == "__main__":
    main()
