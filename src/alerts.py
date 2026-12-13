#!/usr/bin/env python3
"""Threshold alerts: watches the metrics already in InfluxDB and tells you
(ntfy push and/or email) when something goes wrong, and again when it's fixed.

Run by a one-minute timer (`netmon run alerts`). Each rule is evaluated
against recent data; a rule must be in breach on `confirm` consecutive runs
before it fires, so one bad ping never pages you. While firing it reminds you
every `renotify_hours`. Optional quiet hours hold non-critical notifications
until the morning. Rules, thresholds, channels and quiet hours are editable on
the Alerts page; overrides live in data/alert_rules.json / alert_settings.json.
"""
import fcntl
import json
import logging
import os
import time
from contextlib import contextmanager
from datetime import datetime

import requests

import baseline
import blipmon
import config
import device_watch
import events
import incidents
import insights
import link_health
import mailer
import notify
import outage_diag
import recovery
import router_analysis
import routerlog_watch
import modem_stats
import path_monitor
import port_scan
import service_check
import snooze
import netsetup
from network_id import get_network_id

RULES_FILE = config.DATA_DIR / "alert_rules.json"
SETTINGS_FILE = config.DATA_DIR / "alert_settings.json"
STATE_FILE = config.DATA_DIR / "alert_state.json"
HISTORY_FILE = config.DATA_DIR / "alert_history.json"
HISTORY_MAX = 200
LONG_DROP_S = 60          # a drop this long counts towards "long drops repeating"
HEALTH_FILE = config.DATA_DIR / "rule_health.json"       # when each rule last ran and last had a value, for the self-check
PRIORITY = {"info": 3, "warning": 4, "critical": 5}
EMOJI = {"info": ["information_source"], "warning": ["warning"], "critical": ["rotating_light"]}

# Built-in rules. type "value": compare an aggregate of the metric over the last
# `window_min` minutes with `threshold`. "age_hours": hours since the metric's last
# value (a timestamp) - for "no recent backup". `network` = metric is tagged with network_id.
DEFAULT_RULES = [
    {"id": "high_latency", "name": "High latency", "measurement": "ping_latency_ms", "agg": "mean", "window_min": 5,
     "op": ">", "threshold": 100, "unit": "ms", "severity": "warning", "confirm": 2, "network": True,
     "for_min": 10, "text": "Ping latency averaged {value} over the last {window} min (limit {threshold})."},
    {"id": "packet_loss", "name": "Packet loss", "measurement": "packet_loss_percent", "agg": "mean", "window_min": 15,
     "op": ">", "threshold": 2, "unit": "%", "severity": "warning", "confirm": 1, "network": True, "detail": "outage",
     "for_min": 5, "text": "Packet loss averaged {value} over the last {window} min (limit {threshold})."},
    {"id": "high_jitter", "name": "High jitter", "measurement": "ping_jitter_ms", "agg": "mean", "window_min": 15,
     "op": ">", "threshold": 30, "unit": "ms", "severity": "info", "confirm": 1, "network": True,
     "for_min": 15, "text": "Jitter averaged {value} over the last {window} min (limit {threshold}). Calls and games will stutter."},
    {"id": "bufferbloat", "name": "Bufferbloat", "measurement": "bufferbloat_increase_ms", "agg": "mean", "window_min": 120,
     "op": ">", "threshold": 200, "unit": "ms", "severity": "info", "confirm": 1, "network": True, "enabled": False,
     "text": "Latency rises by {value} under load (limit {threshold}). The router is queueing too much."},
    {"id": "slow_speed", "name": "Slow download speed", "measurement": "speedtest_download_mbps", "agg": "last", "window_min": 120,
     "op": "<", "pct_of_plan": 50, "unit": "Mbps", "severity": "warning", "confirm": 1, "network": True,
     "text": "Latest speedtest was {value} ({pct}% of your plan; alert below {threshold})."},
    {"id": "dns_failing", "name": "DNS failing", "measurement": "dns_resolver_up", "agg": "mean", "window_min": 10, "tags": {"resolver": "system"},
     "op": "<", "threshold": 0.5, "unit": "", "severity": "warning", "confirm": 2, "network": True,
     "for_min": 5, "text": "The system DNS resolver answered only {pct100}% of lookups in the last {window} min. Websites may not load even though the internet is up."},
    {"id": "cpu_hot", "name": "Pi running hot", "measurement": "cpu_temp_c", "agg": "max", "window_min": 10,
     "op": ">", "threshold": 80, "unit": "°C", "severity": "warning", "confirm": 2, "network": True,
     "text": "CPU temperature peaked at {value} in the last {window} min (limit {threshold}). It will throttle near 85°C."},
    {"id": "low_disk", "name": "Disk almost full", "measurement": "disk_free_percent", "agg": "last", "window_min": 30,
     "op": "<", "threshold": 10, "unit": "%", "severity": "warning", "confirm": 1, "network": True,
     "text": "Only {value} of the SD card is free (alert below {threshold})."},
    {"id": "pi_power", "name": "Pi power problem", "measurement": "pi_undervoltage_now", "agg": "max", "window_min": 10,
     "op": ">", "threshold": 0, "unit": "", "severity": "warning", "confirm": 1, "network": True,
     "text": "The Pi reported undervoltage in the last {window} min. Use a better power supply or cable; this causes flaky measurements."},
    {"id": "sd_failing", "name": "SD card errors", "measurement": "sd_io_errors_24h", "agg": "last", "window_min": 30,
     "op": ">", "threshold": 0, "unit": "", "severity": "critical", "confirm": 1, "network": True,
     "text": "The kernel logged {value} SD-card/filesystem errors in the last 24 h. Back up now and consider replacing the card."},
    {"id": "readonly_fs", "name": "Filesystem read-only", "measurement": "rootfs_readonly", "agg": "max", "window_min": 10,
     "op": ">", "threshold": 0, "unit": "", "severity": "critical", "confirm": 1, "network": True,
     "text": "Linux has remounted the root filesystem read-only, a sign the SD card is failing. The monitor can no longer save data."},
    {"id": "backup_stale", "name": "No recent backup", "type": "age_hours", "measurement": "backup_last_success_ts", "window_min": 0,
     "op": ">", "threshold": 36, "unit": "h", "severity": "warning", "confirm": 1, "network": False,
     "text": "The last successful backup was {value} ago (limit {threshold}). Check `netmon backup`."},
    {"id": "path_loss", "name": "Loss along the route", "measurement": "path_loss_hop", "agg": "last", "window_min": 25,
     "op": ">", "threshold": 0, "unit": "", "severity": "warning", "confirm": 1, "network": True, "detail": "path",
     "text": "Packets are being lost on the route to the internet."},
    {"id": "link_downgraded", "name": "Ethernet link slowed down", "measurement": "link_downgraded", "agg": "max", "window_min": 10,
     "op": ">", "threshold": 0, "unit": "", "severity": "warning", "confirm": 2, "network": False, "detail": "link",
     "text": "The Pi's Ethernet link negotiated a lower speed than before."},
    {"id": "link_errors", "name": "Ethernet errors", "measurement": "link_errors_delta", "agg": "sum", "window_min": 30,
     "op": ">", "threshold": 20, "unit": "", "severity": "warning", "confirm": 1, "network": False,
     "text": "The Ethernet port logged {value} receive/transmit errors in the last {window} min (limit {threshold}). A damaged cable or port is likely."},
    {"id": "link_flapping", "name": "Ethernet link flapping", "measurement": "link_carrier_changes_delta", "agg": "sum", "window_min": 60,
     "op": ">", "threshold": 2, "unit": "", "severity": "warning", "confirm": 1, "network": False,
     "text": "The Ethernet link went up and down {value} times in the last {window} min. Check the cable and switch port."},
    {"id": "call_quality", "name": "Poor call quality", "measurement": "call_quality_mos", "agg": "mean", "window_min": 15,
     "op": "<", "threshold": 3.6, "unit": "", "severity": "info", "confirm": 2, "network": True, "enabled": False,
     "text": "Estimated call quality fell to {value} out of 4.5 over the last {window} min (alert below {threshold}). Voice and video calls would sound poor."},
    {"id": "latency_anomaly", "name": "Latency unusually high", "type": "baseline", "measurement": "ping_latency_ms", "agg": "mean", "window_min": 30,
     "direction": "high", "op": ">", "threshold": 2.0, "min_delta": 20, "unit": "×", "unit_value": "ms", "severity": "info", "confirm": 2, "network": True,
     "text": "Latency is {value} its usual level for this time of day ({current} now, {typical} typical)."},
    {"id": "speed_anomaly", "name": "Speed unusually low", "type": "baseline", "measurement": "speedtest_download_mbps", "agg": "last", "window_min": 120,
     "direction": "low", "op": ">", "threshold": 1.6, "min_delta": 50, "unit": "×", "unit_value": "Mbps", "severity": "warning", "confirm": 1, "network": True,
     "text": "Download speed is {current} against a typical {typical} for this time of day (about {value} slower than usual)."},
    {"id": "micro_drops", "name": "Short connection drops", "measurement": "blip_confirmed_count", "agg": "sum", "window_min": 60, "tags": {"target": "internet"},
     "op": ">", "threshold": 5, "unit": "", "severity": "info", "confirm": 1, "network": True,
     "text": "{value} short connection drops (2 seconds or longer) in the last hour (limit {threshold}). See the Insights page for where they happen."},
    {"id": "isp_segment_loss", "name": "Loss at your provider's first hop", "measurement": "blip_loss_percent", "agg": "mean", "window_min": 30, "tags": {"target": "isp"},
     "op": ">", "threshold": 1.0, "unit": "%", "severity": "warning", "confirm": 2, "network": True, "renotify_hours": 24,
     "for_min": 5, "text": "Packet loss to your provider's first hop averaged {value} over the last {window} min (limit {threshold}). Your own router is not the cause if it shows no loss."},
    {"id": "gateway_loss", "name": "Loss to your router", "measurement": "blip_loss_percent", "agg": "mean", "window_min": 30, "tags": {"target": "gateway"},
     "op": ">", "threshold": 1.0, "unit": "%", "severity": "warning", "confirm": 2, "network": True,
     "for_min": 3, "text": "Packet loss between the Pi and your router averaged {value} over the last {window} min (limit {threshold}). Check the cable, the switch port or the router itself."},
    {"id": "modem_levels", "name": "Cable signal out of range", "measurement": "modem_levels_bad", "agg": "max", "window_min": 15,
     "op": ">", "threshold": 0, "unit": "", "severity": "warning", "confirm": 2, "network": True, "detail": "modem",
     "text": "Your cable modem reports signal levels outside the healthy range."},
    {"id": "modem_errors", "name": "Cable uncorrectable errors", "measurement": "modem_uncorrected_delta", "agg": "sum", "window_min": 60,
     "op": ">", "threshold": 100, "unit": "", "severity": "warning", "confirm": 1, "network": True,
     "text": "The cable modem logged {value} new uncorrectable errors in the last hour (limit {threshold}). These are lost data on the provider's cable plant, not your equipment."},
    {"id": "risky_ports", "name": "Risky open ports", "measurement": "ports_risky_unaccepted", "agg": "last", "window_min": 720,
     "op": ">", "threshold": 0, "unit": "", "severity": "warning", "confirm": 1, "network": True, "detail": "ports", "renotify_hours": 24, "enabled": False,
     "text": "{value} risky network services are open on devices at this location."},
    {"id": "repeating_drops", "name": "Long drops repeating", "type": "long_drops", "measurement": "blip_count", "agg": "count", "window_min": 30,
     "op": ">", "threshold": 2, "unit": "", "severity": "warning", "confirm": 1, "network": True, "renotify_hours": 6,
     "text": "{value} drops of a minute or longer began in the last {window} min. While this is going on, look at your modem's lights and status page, "
             "note what you see, and consider calling your provider.",
     "resolved_text": "Long drops are no longer repeating."},
    {"id": "router_login", "name": "Router login from outside", "type": "router_login", "measurement": "router_login", "agg": "count", "window_min": 60,
     "op": ">", "threshold": 0, "unit": "", "severity": "critical", "confirm": 1, "network": True, "renotify_hours": 24,
     "text": "The router logged {value} login line(s) from an internet address in the last {window} min that did not report a failure. "
             "See the Router Log page. If it was not you, change the router password and turn off access from the internet.",
     "resolved_text": "No further such router login line in the last hour. That does not undo an earlier one."},
    {"id": "router_link", "name": "Router Wi-Fi link down", "type": "router_link", "measurement": "router_link", "agg": "last", "window_min": 5,
     "op": ">", "threshold": 5, "unit": "min", "severity": "warning", "confirm": 1, "network": True, "renotify_hours": 24,
     "text": "The Pi has been off the router's Wi-Fi for {value} (limit {threshold}) and reconnecting has not worked. Router log lines "
             "are being lost. See the Router Wi-Fi page.",
     "resolved_text": "The router Wi-Fi link is back."},
    {"id": "router_silent", "name": "Router log gone quiet", "type": "router_silent", "measurement": "router_silent", "agg": "last", "window_min": 5,
     "op": ">", "threshold": 60, "unit": "min", "severity": "warning", "confirm": 1, "network": True, "renotify_hours": 24,
     "text": "The router has sent no log line for {value} (limit {threshold}). Check that its Remote Log Server still points at this Pi's address.",
     "resolved_text": "No router log silence to report now."},
    {"id": "monitor_silent", "name": "Monitor stopped reporting", "measurement": "network_up", "agg": "count", "window_min": 6,
     "op": "<", "threshold": 1, "unit": "", "severity": "critical", "confirm": 1, "network": True,
     "text": "No connectivity checks were recorded in the last {window} min. The monitor's collectors may have stopped (try `netmon status`)."},
]

# extra, situation-specific sentences appended to some alerts
def _outage_detail():
    cur = outage_diag.current()
    return f"Diagnosis so far: {cur['summary']}" if cur else ""


DETAILS = {"outage": _outage_detail, "path": path_monitor.culprit_text, "link": link_health.detail_text, "ports": port_scan.detail_text, "modem": modem_stats.detail_text}

# During an outage one fault trips many rules. While the root rule is firing, these
# dependent rules are folded into it: no message of their own, and one summary when it clears.
ROOT_RULE = "packet_loss"
DEPENDENT_RULES = {"call_quality", "micro_drops", "slow_speed", "high_latency", "high_jitter", "dns_failing",
                   "path_loss", "isp_segment_loss", "gateway_loss", "latency_anomaly", "speed_anomaly"}


def is_dependent(rule_id):
    return rule_id in DEPENDENT_RULES or rule_id.startswith("service:")


DEFAULT_SETTINGS = {"channels": {"ntfy": True, "email": True},
                    "quiet_enabled": False, "quiet_start": "23:00", "quiet_end": "07:00",
                    "renotify_hours": 6,
                    "digest_enabled": False, "digest_hour": 8,        # info-level alerts wait for one daily summary
                    "escalate_min": 30,
                    "weekly_enabled": True}                           # Monday summary of last week                                # a still-firing outage gets a louder second alert (0 = never)
OVERRIDABLE = {"enabled", "threshold", "severity", "pct_of_plan", "window_min", "confirm", "min_delta", "for_min"}


# ------------------------------------------------------------------ storage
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
    os.replace(tmp, path)


def service_rules():
    """One rule per configured service: alert when most of its recent checks failed."""
    out = []
    for s in service_check.load_services():
        sid = service_check.safe_name(s["name"])
        out.append({"id": f"service:{sid}", "name": f"{s['name']} unreachable", "measurement": "service_up", "agg": "mean", "window_min": 15,
                    "tags": {"service": sid}, "op": "<", "threshold": 0.5, "unit": "", "severity": "warning", "confirm": 2, "network": True, "for_min": 5,
                    "text": f"{s['name']} failed most connection checks in the last {{window}} min. If other sites work, the problem is the service or the route to it.",
                    "resolved_text": f"{s['name']} is reachable again."})
    return out


def effective_rules():
    over = _read(RULES_FILE, {})
    out, w = [], netsetup.words()
    for r in DEFAULT_RULES + service_rules():
        r = dict(localize(r, w))
        r.setdefault("enabled", True)
        r.update({k: v for k, v in over.get(r["id"], {}).items() if k in OVERRIDABLE})
        out.append(r)
    return out


def set_rule(rule_id, changes):
    if rule_id not in {r["id"] for r in DEFAULT_RULES + service_rules()}:
        raise KeyError(rule_id)
    clean = {}
    for k, v in changes.items():
        if k not in OVERRIDABLE:
            continue
        if k == "enabled":
            clean[k] = bool(v)
        elif k == "severity":
            if v not in PRIORITY:
                raise ValueError("severity must be info, warning or critical")
            clean[k] = v
        else:
            v = float(v)
            if k == "for_min":
                v = int(v)
                if not 0 <= v <= 240:
                    raise ValueError("for_min out of range")
            elif k in ("window_min", "confirm"):
                v = int(v)
                if not 1 <= v <= (1440 if k == "window_min" else 20):
                    raise ValueError(f"{k} out of range")
            elif v < 0 or v > 1e6:
                raise ValueError(f"{k} out of range")
            clean[k] = v
    over = _read(RULES_FILE, {})
    over.setdefault(rule_id, {}).update(clean)
    _write(RULES_FILE, over)


def get_settings():
    s = json.loads(json.dumps(DEFAULT_SETTINGS))
    saved = _read(SETTINGS_FILE, {})
    s["channels"].update(saved.pop("channels", {}))
    s.update({k: v for k, v in saved.items() if k in DEFAULT_SETTINGS})
    return s


def save_settings(changes):
    s = get_settings()
    for k in ("quiet_start", "quiet_end"):
        if k in changes:
            datetime.strptime(changes[k], "%H:%M")
            s[k] = changes[k]
    if "quiet_enabled" in changes:
        s["quiet_enabled"] = bool(changes["quiet_enabled"])
    if "renotify_hours" in changes:
        s["renotify_hours"] = max(0, min(168, float(changes["renotify_hours"])))
    if "digest_enabled" in changes:
        s["digest_enabled"] = bool(changes["digest_enabled"])
    if "digest_hour" in changes:
        s["digest_hour"] = max(0, min(23, int(changes["digest_hour"])))
    if "weekly_enabled" in changes:
        s["weekly_enabled"] = bool(changes["weekly_enabled"])
    if "escalate_min" in changes:
        s["escalate_min"] = max(0, min(1440, int(float(changes["escalate_min"]))))
    for ch in ("ntfy", "email"):
        if ch in changes.get("channels", {}):
            s["channels"][ch] = bool(changes["channels"][ch])
    _write(SETTINGS_FILE, s)
    return s


@contextmanager
def _state_lock():
    """Serialise the minute-by-minute evaluation with acknowledge requests from the API."""
    with open(f"{STATE_FILE}.lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def ack(rule_id, value=True):
    """Acknowledge a firing alert: stop its reminders until it resolves."""
    with _state_lock():
        states = _read(STATE_FILE, {})
        st = states.get(rule_id)
        if not st or st.get("status") != "firing":
            raise KeyError(rule_id)
        st["acked"] = bool(value)
        _write(STATE_FILE, states)


def history(network_id=None):
    """Recent alert events, newest first; with `network_id`, only that location's (untagged old ones count for any)."""
    return [h for h in _read(HISTORY_FILE, []) if network_id is None or h.get("network_id") in (None, network_id)]


def _log_event(kind, rule, text, severity):
    events.record("resolved" if kind == "resolved" else "alert", rule["name"] if kind != "resolved" else f"Resolved: {rule['name']}", text, severity)
    h = history()
    h.insert(0, {"time": time.time(), "kind": kind, "rule": rule["id"], "name": rule["name"], "severity": severity, "text": text,
                 "network_id": get_network_id()})
    _write(HISTORY_FILE, h[:HISTORY_MAX])


# --------------------------------------------------------------- evaluation
def influx_query(sql):
    r = requests.get(config.INFLUX_QUERY_URL, params={"db": config.INFLUX_DB, "q": sql, "epoch": "s"}, timeout=10)
    r.raise_for_status()
    try:
        s = r.json()["results"][0]["series"][0]
        return [dict(zip(s["columns"], row)) for row in s["values"]]
    except (KeyError, IndexError):
        return []


def localize(rule, w=None):
    """A copy of a built-in rule with the gateway named for the network's setup (see netsetup.py)."""
    w = w or netsetup.words()
    if not w.setup:
        return rule
    texts = {"bufferbloat": ("The router is queueing", f"The {w.gw} is queueing"),
             "isp_segment_loss": ("Your own router is not the cause if it shows no loss.",
                                  f"The link to your {w.gw} is not the cause if it shows no loss." if w.at_modem else f"Your own {w.gw} is not the cause if it shows no loss."),
             "gateway_loss": ("your router averaged {value} over the last {window} min (limit {threshold}). Check the cable, the switch port or the router itself.",
                              f"your {w.gw} averaged {{value}} over the last {{window}} min (limit {{threshold}}). Check the cable, the {w.gw if w.at_modem else 'switch'} port or the {w.gw} itself.")}
    out = dict(rule)
    if rule["id"] == "gateway_loss":
        out["name"] = f"Loss to your {w.gw}"
    if rule["id"] in texts and rule.get("text"):
        out["text"] = rule["text"].replace(*texts[rule["id"]])
    return out


def threshold_for(rule, plan):
    """Effective numeric threshold, or None if it can't be determined (plan not set)."""
    if rule.get("pct_of_plan") is not None:
        return plan["down"] * rule["pct_of_plan"] / 100 if plan["down"] else None
    return rule.get("threshold")


def measure(rule, net_id, query=influx_query, now=None):
    """Current value of the rule's metric, or None if there is no data."""
    now = now or time.time()
    if rule.get("type") == "long_drops":                      # counted from the drop log, which keeps each drop's length
        since = now - rule["window_min"] * 60
        return sum(1 for b in blipmon.load_blips(net_id, since)
                   if b.get("target") == "internet" and blipmon.trusted(b) and b["seconds"] >= LONG_DROP_S)
    if rule.get("type") == "router_link":
        return routerlog_watch.link_down_minutes(now)
    if rule.get("type") == "router_silent":
        return routerlog_watch.silent_minutes(net_id, now)
    if rule.get("type") == "router_login":
        return len(router_analysis.outside_logins(rule["window_min"] * 60, net_id, now))
    where = []
    if rule.get("window_min"):
        where.append(f"time > now() - {int(rule['window_min'])}m")
    if rule.get("network"):
        where.append(f"(network_id = '{net_id}' OR network_id = '')")
    for k, v in (rule.get("tags") or {}).items():
        where.append(f"\"{k}\" = '{v}'")
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    if rule.get("type") == "age_hours":
        rows = query(f'SELECT last("value") AS v FROM "{rule["measurement"]}" {clause}')
        return round((now - rows[0]["v"]) / 3600, 1) if rows and rows[0].get("v") is not None else None
    agg = rule["agg"]
    rows = query(f'SELECT {agg}("value") AS v FROM "{rule["measurement"]}" {clause}')
    value = rows[0]["v"] if rows and rows[0].get("v") is not None else (0 if agg == "count" else None)
    if rule.get("type") == "baseline":
        ratio, info = baseline.evaluate(rule, net_id, query, value, now)
        rule["_info"] = info                       # used when rendering the message
        return ratio
    return value


def breached(rule, value, threshold):
    return value > threshold if rule["op"] == ">" else value < threshold


def fmt(value, unit):
    if value is None:
        return "no data"
    v = f"{value:.0f}" if abs(value) >= 10 or float(value).is_integer() else f"{value:.1f}"
    return f"{v} {unit}".strip() if unit and unit not in "%°C×" else f"{v}{unit}"


def render(rule, value, threshold, plan):
    pct = round(100 * value / plan["down"]) if plan.get("down") and value is not None else 0
    text = rule["text"].format(value=fmt(value, rule["unit"]), threshold=fmt(threshold, rule["unit"]),
                               window=rule.get("window_min", ""), pct=pct, pct100=round(100 * (value or 0)),
                               **{k: str(v) for k, v in (rule.get("_info") or {}).items()})
    extra = DETAILS.get(rule.get("detail"), lambda: "")()
    return f"{text} {extra}".strip()


DIGEST_FILE = config.DATA_DIR / "alert_digest.json"


def digest_add(title, body, now_ts):
    q = _read(DIGEST_FILE, {"items": [], "last_day": ""})
    q["items"] = (q.get("items") or [])[-199:] + [{"t": now_ts, "title": title, "body": body}]
    _write(DIGEST_FILE, q)


def digest_flush(send, settings, now_ts):
    """Send the queued info-level alerts as one message once a day, after `digest_hour`."""
    q = _read(DIGEST_FILE, {"items": [], "last_day": ""})
    when = datetime.fromtimestamp(now_ts)
    today = when.strftime("%Y-%m-%d")
    if not q.get("items") or q.get("last_day") == today or when.hour < settings["digest_hour"] or snooze.active(now_ts):
        return
    lines = [f"{datetime.fromtimestamp(i['t']).strftime('%H:%M')} {i['title']}: {i['body']}" for i in q["items"]]
    send(f"Alert digest ({len(lines)})", "\n".join(lines), "info", settings)
    _write(DIGEST_FILE, {"items": [], "last_day": today})


BOOT_GRACE_S = 300          # after the Pi (re)starts, hold non-critical alerts while everything settles


def uptime_seconds():
    try:
        with open("/proc/uptime") as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return float("inf")


def in_quiet_hours(settings, now=None):
    if not settings["quiet_enabled"]:
        return False
    t = (now or datetime.now()).strftime("%H:%M")
    a, b = settings["quiet_start"], settings["quiet_end"]
    return (a <= t < b) if a <= b else (t >= a or t < b)


def step(rule, value, threshold, st, settings, now_ts, quiet):
    """Advance one rule's state machine. Returns (new_state, notification|None)
    where notification is ("firing"|"reminder"|"resolved", text_needed)."""
    st = dict(st or {"status": "ok", "breaches": 0, "clears": 0, "notified": False, "last_notified": 0})
    for_s = rule.get("for_min", 0) * 60
    if value is None or threshold is None:               # no data: hold state
        return st, None
    bad = breached(rule, value, threshold)
    event = None
    if bad:
        st["breaches"] += 1
        st["clears"] = 0
        if st["breaches"] == 1 or "breach_since" not in st:
            st["breach_since"] = now_ts
        lasted = now_ts - st["breach_since"] >= for_s - 30          # runs are a minute apart; allow for jitter
        if st["status"] != "firing" and st["breaches"] >= rule.get("confirm", 1) and lasted:
            st.update(status="firing", since=now_ts, notified=False, acked=False, escalated=False)
        if st["status"] == "firing":
            muted = quiet and rule["severity"] != "critical"
            remind = settings["renotify_hours"] * 3600
            if remind:                                   # a rule may remind less often than the global setting, never more
                remind = max(remind, rule.get("renotify_hours", 0) * 3600)
            if not st["notified"] and not muted:
                event = "firing"
            elif st["notified"] and remind and now_ts - st["last_notified"] >= remind and not muted and not st.get("acked"):
                event = "reminder"
            if event:
                st.update(notified=True, last_notified=now_ts)
    else:
        st["breaches"] = 0
        st.pop("breach_since", None)
        st["clears"] += 1
        if st["status"] == "firing" and st["clears"] >= 2:
            if st["notified"]:
                event = "resolved"
            st.update(status="ok", notified=False, acked=False, escalated=False)
    st["value"], st["threshold"] = value, threshold
    return st, event


# ------------------------------------------------------------------ delivery
_ctx = {"actions": None}          # ntfy buttons for the alert being sent right now (set by run())


def deliver(title, body, severity, settings=None):
    """Send through every enabled channel. Returns list of (channel, error|None)."""
    settings = settings or get_settings()
    results = []
    if settings["channels"].get("ntfy") and notify.configured():
        try:
            notify.send(title, body, PRIORITY[severity], EMOJI[severity], actions=_ctx.get("actions") or None)
            results.append(("ntfy", None))
        except Exception as e:
            results.append(("ntfy", str(e)))
    if settings["channels"].get("email"):
        try:
            cfg = mailer.load_config()
            if mailer.is_configured(cfg):
                mailer.send_email(f"Alert: {title}", body, cfg)
                results.append(("email", None))
        except Exception as e:
            results.append(("email", str(e)))
    return results


def run(query=influx_query, send=deliver, now_ts=None, watch_checks=None):
    now_ts = now_ts or time.time()
    with _state_lock():
        settings, plan, net_id = get_settings(), insights.load_plan(), get_network_id()
        quiet = in_quiet_hours(settings) or snooze.active(now_ts) or uptime_seconds() < BOOT_GRACE_S   # snooze and a fresh boot mute like quiet hours
        states = _read(STATE_FILE, {})
        if states.get("_network") not in (None, net_id):
            states = {}               # moved to another location: the old location's alerts no longer apply (no messages)
        states["_network"] = net_id
        seen, firing = set(), 0

        pending = []
        health = _read(HEALTH_FILE, {})
        if health.get("_network") != net_id:
            health = {}
        checked = {"_network": net_id}      # rebuilt each run, so disabled and removed rules drop out

        def process(rule, value, threshold):
            nonlocal firing
            rid = rule["id"]
            seen.add(rid)
            st, event = step(rule, value, threshold, states.get(rid), settings, now_ts, quiet)
            states[rid] = st
            firing += st["status"] == "firing"
            if event:
                pending.append((rule, value, threshold, event))

        for rule in effective_rules():
            if not rule["enabled"]:
                states.pop(rule["id"], None)
                continue
            seen_rule = checked[rule["id"]] = {"first": now_ts, **health.get(rule["id"], {}), "tried": now_ts}
            try:
                value = measure(rule, net_id, query)
            except Exception as e:
                logging.error("rule %s: query failed: %s", rule["id"], e)
                continue
            seen_rule["ok"] = now_ts
            if value is not None:
                seen_rule["value"] = now_ts
            process(rule, value, threshold_for(rule, plan))
        try:
            _write(HEALTH_FILE, checked)
        except OSError as e:
            logging.error("could not save the rule health: %s", e)

        try:
            for rule, value, threshold in (watch_checks or device_watch.checks)(net_id, now_ts):
                process(rule, value, threshold)
        except Exception as e:
            logging.error("device watch failed: %s", e)
        root_active = states.get(ROOT_RULE, {}).get("status") == "firing"
        group = set(states.get("_group") or [])
        for rule, value, threshold, event in pending:
            rid, st = rule["id"], states[rule["id"]]
            if is_dependent(rid):
                grouped = st.get("grouped")
                if event == "firing" and root_active:
                    grouped = st["grouped"] = True
                    group.add(rule["name"])
                if grouped and event in ("firing", "reminder", "resolved"):
                    _log_event("grouped", rule, render(rule, value, threshold, plan), rule["severity"])
                    logging.info("grouped %s under %s", rid, ROOT_RULE)
                    continue
            text = render(rule, value, threshold, plan)
            if event == "resolved":
                title, body, sev = f"Resolved: {rule['name']}", rule.get("resolved_text") or f"Back to normal. {text}", "info"
                if rid == ROOT_RULE and group:
                    body += " Also affected during this outage: " + ", ".join(sorted(group)) + "."
            else:
                title = rule["name"] if event == "firing" else f"Still: {rule['name']}"
                body, sev = text, rule["severity"]
            _log_event(event, rule, body, sev)
            logging.info("%s %s: %s", event, rid, body)
            if settings["digest_enabled"] and rule["severity"] == "info":
                digest_add(title, body, now_ts)                       # info-level: wait for the daily digest
                continue
            _ctx["actions"] = None if event == "resolved" else (notify.action_buttons(rid) or None)
            try:
                for ch, err in send(title, body, sev, settings):
                    if err:
                        logging.error("delivery via %s failed: %s", ch, err)
            finally:
                _ctx["actions"] = None
        root_st = states.get(ROOT_RULE) or {}
        esc = settings.get("escalate_min", 0)
        if (esc and root_st.get("status") == "firing" and root_st.get("notified") and not root_st.get("escalated")
                and now_ts - root_st.get("since", now_ts) >= esc * 60 and not snooze.active(now_ts)):
            root_st["escalated"] = True                               # a louder second alert, once per outage; quiet hours do not hold it
            mins = int((now_ts - root_st["since"]) // 60)
            body = f"Still down after {mins} minutes. {render(next(r for r in effective_rules() if r['id'] == ROOT_RULE), root_st.get('value'), root_st.get('threshold'), plan)}"
            _log_event("escalated", next(r for r in effective_rules() if r["id"] == ROOT_RULE), body, "critical")
            for ch, err in send("Still down: " + next(r for r in effective_rules() if r["id"] == ROOT_RULE)["name"], body, "critical", settings):
                if err:
                    logging.error("delivery via %s failed: %s", ch, err)
        for rid, st in states.items():
            if isinstance(st, dict) and st.get("status") == "ok":
                st.pop("grouped", None)
        if not root_active:
            group = set()
        if group:
            states["_group"] = sorted(group)
        else:
            states.pop("_group", None)

        try:
            for inc, idx in incidents.due_followups(now_ts):
                c = inc["contacts"][idx]
                title = "Time to follow up with your provider"
                body = (f"Incident '{inc['title']}'" + (f", ticket {c['ticket']}" if c.get("ticket") else "") +
                        (f": they said \"{c['outcome'][:140]}\"" if c.get("outcome") else "") + ". Mark it done on the Incidents page once you've called.")
                events.record("followup", title, body, "info")
                if not snooze.active(now_ts):
                    send(title, body, "info", settings)
                incidents.mark_reminded(inc["id"], idx)
        except Exception as e:
            logging.error("follow-up reminders failed: %s", e)
        for rid in [r for r in states if r.startswith("watch:") and r not in seen]:
            states.pop(rid)                                              # device no longer watched
        if settings["digest_enabled"]:
            try:
                digest_flush(send, settings, now_ts)
            except Exception as e:
                logging.error("digest failed: %s", e)
        _write(STATE_FILE, states)
    try:
        recovery.maybe_cycle(now_ts)                                  # off unless you set up a smart plug; never raises
    except Exception as e:
        logging.error("automatic router restart failed: %s", e)
    try:
        requests.post(config.INFLUX_WRITE_URL, timeout=5,
                      data=f"alerts_firing,host={config.HOSTNAME},network_id={net_id} value={firing}")
    except Exception as e:
        logging.error("could not record alerts_firing: %s", e)
    return states


def status():
    """Rules merged with live state, for the API/UI."""
    states, plan = _read(STATE_FILE, {}), insights.load_plan()
    if states.get("_network") not in (None, get_network_id()):
        states = {}
    out = []
    for r in effective_rules():
        st = states.get(r["id"], {})
        thr = threshold_for(r, plan)
        out.append({"id": r["id"], "name": r["name"], "enabled": r["enabled"], "severity": r["severity"],
                    "op": r["op"], "threshold": thr, "unit": r["unit"], "window_min": r.get("window_min"),
                    "confirm": r.get("confirm", 1), "for_min": r.get("for_min", 0), "pct_of_plan": r.get("pct_of_plan"),
                    "needs_plan": r.get("pct_of_plan") is not None and not plan["down"],
                    "status": st.get("status", "ok"), "since": st.get("since"), "value": st.get("value"),
                    "acked": bool(st.get("acked")), "baseline": r.get("type") == "baseline",
                    "text": r["text"].split("{")[0].strip() or r["name"]})
    try:
        for dev in device_watch.watched(get_network_id()):
            rid, st, w = "watch:" + dev["mac"], states.get("watch:" + dev["mac"], {}), dev["watch"]
            out.append({"id": rid, "name": f"Device: {device_watch.label(dev)}", "enabled": True, "severity": w.get("severity", "warning"),
                        "op": ">", "threshold": w.get("grace_min", 10), "unit": "min", "window_min": None, "confirm": 1,
                        "pct_of_plan": None, "needs_plan": False, "watch": True,
                        "status": st.get("status", "ok"), "since": st.get("since"), "value": st.get("value"),
                        "acked": bool(st.get("acked")), "text": "Alerts when this device is unreachable. Manage it on the Devices page."})
    except Exception:
        pass
    return out


if __name__ == "__main__":
    import sys
    config.setup_logging("alerts")
    if len(sys.argv) > 1 and sys.argv[1] == "test":
        print(deliver("Test alert", "This is a test of your alert channels.", "info"))
    else:
        s = run()
        print({k: v["status"] for k, v in s.items() if isinstance(v, dict)})
