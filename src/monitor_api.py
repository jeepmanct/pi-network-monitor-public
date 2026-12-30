
from flask import Flask, jsonify, send_file, request, Response
from functools import wraps
from werkzeug.security import check_password_hash
import logging
import shutil
import subprocess
import shlex
import sys
import os
import re
import csv
import io
import json
import requests
import threading
import time
from datetime import datetime, timedelta, timezone
import alerts
import apiauth
import baseline
import blipmon
import callmode
import case
import events
import gateway_check
import incidents
import ledger
import link_health
import modem_stats
import multi_speed
import netsettings
import netsetup
import path_monitor
import recovery
import trends
import weather
import wifilog
import port_scan
import quality
import service_check
import sla
import snooze
import talking
import config
import devices
import insights
import outage_diag
import outage_charts
import outage_summary
import outage_pdf
import selfimprove_page
import share
import mailer
import monitor_health
import notify
import daily_summary
import degraded
from network_id import get_label, get_network_id, list_networks, same_location_ids, set_label

app = Flask(__name__)
apiauth.init(app)


CREDENTIALS_FILE = config.API_CREDENTIALS_FILE

def _load_credentials():
    try:
        with open(CREDENTIALS_FILE) as f:
            username, pwhash = f.read().strip().split(":", 1)
        return username, pwhash
    except (FileNotFoundError, ValueError):
        # No credentials set up yet: fail closed (nobody can authenticate)
        # rather than crashing. Fix with: netmon passwd
        return None, None

def signed_in():
    """True when this caller may see protected things: trusted (see apiauth) or sent the right login."""
    if apiauth.trusted():
        return True
    auth = request.authorization
    username, pwhash = _load_credentials()
    return bool(username and auth and auth.username == username and check_password_hash(pwhash, auth.password))

def require_auth(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        if not signed_in():
            return Response("Authentication required", 401, {"WWW-Authenticate": 'Basic realm="monitor_api"'})
        return f(*args, **kwargs)
    return wrapped

def run_command(args):
    """Run a fixed command (a list, never through a shell); its output, or "Error: ..."."""
    try:
        result = subprocess.run(args, check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=300)
        return result.stdout.strip()
    except subprocess.CalledProcessError as e:
        return f"Error: {e.output}"
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"Error: {e}"

@app.route("/run/speedtest", methods=["POST"])
@require_auth
def run_speedtest():
    output = run_command([config.SPEEDTEST_BIN, "--accept-license", "--accept-gdpr"])
    return jsonify({"action": "speedtest", "output": output, "status": "success"})

@app.route("/run/ping", methods=["POST"])
@require_auth
def run_ping():
    output = run_command(["ping", "-c", "20", "-i", "0.2", "-W", "1", config.PING_TARGET])
    return jsonify({"action": "ping", "output": output, "status": "success"})

@app.route("/run/traceroute", methods=["POST"])
@require_auth
def run_traceroute():
    output = run_command(["traceroute", config.PING_TARGET])
    return jsonify({"action": "traceroute", "output": output, "status": "success"})

@app.route("/restart/all", methods=["POST"])
@require_auth
def restart_all_services():
    # System services need sudo (a narrow sudoers rule is installed by
    # install.sh); our own units are user units and need none.
    services = [(True, "influxdb")] + [(False, u) for u in monitor_units() if u != "netmon-api.service"] + [(False, "netmon-api.service")]  # last: restarting ourselves ends this request
    output = ""
    for system, service in services:
        try:
            cmd = ["sudo", "-n", "/usr/bin/systemctl", "restart", service] if system else ["systemctl", "--user", "restart", service]
            result = subprocess.run(cmd, capture_output=True, text=True)
            output += f"✅ {service}: restarted\n" if result.returncode == 0 else f"❌ {service}: failed\n{result.stderr}\n"
        except Exception as e:
            output += f"❌ {service}: {str(e)}\n"
    return jsonify({"status": "done", "output": output})



@app.route("/shutdown", methods=["POST"])
@require_auth
def shutdown_pi():
    try:
        subprocess.run(["sudo", "-n", "/usr/sbin/shutdown", "now"], check=True)
        return jsonify({"status": "success", "output": "Shutdown command sent."})
    except Exception as e:
        return jsonify({"status": "error", "output": str(e)})

@app.route("/reboot", methods=["POST"])
@require_auth
def reboot_pi():
    try:
        subprocess.run(["sudo", "-n", "/usr/sbin/reboot"], check=True)
        return jsonify({"status": "success", "output": "Reboot command sent."})
    except Exception as e:
        return jsonify({"status": "error", "output": str(e)})


MAIL_FIELDS = {
    "smtp_host", "smtp_port", "smtp_user", "smtp_password", "use_tls",
    "from_address", "to_address", "outage_alerts_enabled", "daily_summary_enabled",
    "new_device_alerts_enabled", "monthly_report_enabled",
}

@app.route("/mail/settings", methods=["GET"])
@require_auth
def get_mail_settings():
    return jsonify(mailer.public_config())

@app.route("/mail/settings", methods=["POST"])
@require_auth
def save_mail_settings():
    body = request.get_json(force=True, silent=True) or {}
    updates = {k: v for k, v in body.items() if k in MAIL_FIELDS}
    mailer.save_config(updates)
    return jsonify(mailer.public_config())

@app.route("/mail/test", methods=["POST"])
@require_auth
def send_test_email():
    try:
        # Use whatever's currently in the settings form, not just what's been
        # saved -- otherwise "Send Test Email" silently tests stale/empty
        # settings if you haven't hit Save yet.
        body = request.get_json(force=True, silent=True) or {}
        overrides = {k: v for k, v in body.items() if k in MAIL_FIELDS}
        cfg = mailer.load_config()
        cfg.update(overrides)
        if not overrides.get("smtp_password"):
            cfg["smtp_password"] = mailer.load_config().get("smtp_password", "")
        mailer.send_email(
            "Pi Network Monitor: test email",
            "This is a test email from your Pi Network Monitor mail settings. If you received this, sending is configured correctly.",
            cfg,
            retry=False,   # someone is waiting on the button: answer at once
        )
        return jsonify({"status": "success", "output": "Test email sent."})
    except Exception as e:
        return jsonify({"status": "error", "output": str(e)}), 400

@app.route("/alerts", methods=["GET"])
@require_auth
def alerts_get():
    return jsonify({"rules": alerts.status(), "settings": alerts.get_settings(), "history": [dict(h, text=gateway_check.display_text(h)) for h in alerts.history(get_network_id())[:60]],
                    "snooze_until": snooze.until(),
                    "available": {"ntfy": notify.configured(), "email": mailer.is_configured()}})

@app.route("/alerts/rules/<rule_id>", methods=["POST"])
@require_auth
def alerts_rule(rule_id):
    try:
        alerts.set_rule(rule_id, request.get_json(force=True, silent=True) or {})
    except KeyError:
        return jsonify({"status": "error", "output": "unknown rule"}), 404
    except (TypeError, ValueError) as e:
        return jsonify({"status": "error", "output": str(e)}), 400
    return jsonify({"status": "success"})

@app.route("/alerts/settings", methods=["POST"])
@require_auth
def alerts_settings():
    try:
        return jsonify(alerts.save_settings(request.get_json(force=True, silent=True) or {}))
    except (TypeError, ValueError) as e:
        return jsonify({"status": "error", "output": str(e)}), 400

@app.route("/alerts/snooze", methods=["POST"])
@require_auth
def alerts_snooze():
    body = request.get_json(force=True, silent=True) or {}
    try:
        return jsonify({"status": "success", "snooze_until": snooze.set_minutes(body.get("minutes", 0))})
    except (TypeError, ValueError) as e:
        return jsonify({"status": "error", "output": str(e)}), 400

@app.route("/alerts/ack/<path:rule_id>", methods=["POST"])
@require_auth
def alerts_ack(rule_id):
    body = request.get_json(force=True, silent=True) or {}
    try:
        alerts.ack(rule_id, body.get("ack", True))
    except KeyError:
        return jsonify({"status": "error", "output": "that alert is not firing"}), 404
    return jsonify({"status": "success"})

@app.route("/alerts/test", methods=["POST"])
@require_auth
def alerts_test():
    results = alerts.deliver("Test alert", "This is a test of your alert channels.", "info")
    if not results:
        return jsonify({"status": "error", "output": "No channel is available. Set up ntfy (netmon notify-setup) or email on the Settings page."}), 400
    failed = [f"{c}: {e}" for c, e in results if e]
    return jsonify({"status": "error" if failed else "success",
                    "output": "; ".join(failed) if failed else "Sent via " + ", ".join(c for c, _ in results)}), (500 if failed else 200)

@app.route("/notify/test", methods=["POST"])
@require_auth
def notify_test():
    try:
        notify.send("Test notification", "If you can read this on your phone, push alerts are working.", 3, ["white_check_mark"])
        return jsonify({"status": "success", "output": "Push notification sent."})
    except Exception as e:
        return jsonify({"status": "error", "output": str(e)}), 400

@app.route("/mail/send-report", methods=["POST"])
@require_auth
def send_current_report():
    # On-demand version of daily_summary.py's automated email -- reuses the
    # same stat-building/formatting so the two stay consistent, but sends
    # immediately regardless of the daily_summary_enabled toggle.
    try:
        stats = daily_summary.build_summary(24)
        body = daily_summary.format_email(stats, 24)
        subject = f"Pi Network Monitor: report ({stats['uptime_pct']}% uptime, {stats['outage_count']} outages)"
        mailer.send_email(subject, body)
        return jsonify({"status": "success", "output": "Report email sent."})
    except Exception as e:
        return jsonify({"status": "error", "output": str(e)}), 400


TIMER_DIR = str(config.SYSTEMD_USER_DIR)
INTERVAL_CHECKS = {
    "device_scan":  {"timer": "device_scan.timer",  "label": "Device Discovery",     "min_seconds": 60},
    "dns_check":    {"timer": "dns_check.timer",    "label": "DNS Comparison",       "min_seconds": 60},
    "wifi_scan":    {"timer": "wifi_scan.timer",    "label": "Wi-Fi Survey",         "min_seconds": 120},
    "pi_health":    {"timer": "pi_health.timer",    "label": "Pi Health",            "min_seconds": 30},
    "alerts":       {"timer": "alerts.timer",       "label": "Alert Checks",         "min_seconds": 30},
    "multi_speed":  {"timer": "multi_speed.timer",  "label": "Multi-Server Speed",   "min_seconds": 3600},
    "modem_stats":  {"timer": "modem_stats.timer",  "label": "Cable Modem Levels",   "min_seconds": 60},
    "port_scan":    {"timer": "port_scan.timer",    "label": "Open-Port Scan",       "min_seconds": 3600},
    "path_monitor": {"timer": "path_monitor.timer", "label": "Route Monitoring",     "min_seconds": 120},
    "link_health":  {"timer": "link_health.timer",  "label": "Ethernet Link Health", "min_seconds": 30},
    "lan_speed":    {"timer": "lan_speed.timer",    "label": "LAN Speed Test",       "min_seconds": 600},
    "service_check":{"timer": "service_check.timer","label": "Service Checks",       "min_seconds": 60},
    "quality_score":{"timer": "quality_score.timer","label": "Call Quality Score",   "min_seconds": 60},
    "weather":      {"timer": "weather.timer",      "label": "Weather Log",          "min_seconds": 600},
    "netcheck":     {"timer": "netcheck.timer",     "label": "Ping Check",           "min_seconds": 10},
    "net_advanced": {"timer": "net_advanced.timer", "label": "Network Diagnostics",  "min_seconds": 30},
    "speed_logger": {"timer": "speed_logger.timer", "label": "Speedtest",            "min_seconds": 60},
    "sys_monitor":  {"timer": "sys_monitor.timer",  "label": "System Stats",         "min_seconds": 10},
}
MAX_INTERVAL_SECONDS = 86400

_DURATION_UNITS = {
    "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
    "min": 60, "mins": 60, "minute": 60, "minutes": 60,
    "h": 3600, "hr": 3600, "hour": 3600, "hours": 3600,
    "d": 86400, "day": 86400, "days": 86400,
}

def parse_systemd_duration(text):
    """Parse a systemd time-span value like '60s', '5min', '1h30min' into seconds."""
    total = 0
    for amount, unit in re.findall(r'(\d+)\s*([a-zA-Z]+)', text):
        unit = unit.lower()
        if unit not in _DURATION_UNITS:
            raise ValueError(f"unknown duration unit: {unit}")
        total += int(amount) * _DURATION_UNITS[unit]
    return total

def read_timer_interval_seconds(timer_name):
    path = os.path.join(TIMER_DIR, timer_name)
    with open(path) as f:
        for line in f:
            if line.strip().startswith("OnUnitActiveSec="):
                return parse_systemd_duration(line.split("=", 1)[1].strip())
    raise ValueError(f"no OnUnitActiveSec found in {timer_name}")

@app.route("/settings/intervals", methods=["GET"])
@require_auth
def get_intervals():
    result = {}
    for key, meta in INTERVAL_CHECKS.items():
        try:
            seconds = read_timer_interval_seconds(meta["timer"])
        except Exception as e:
            result[key] = {"error": str(e), "label": meta["label"], "min_seconds": meta["min_seconds"]}
            continue
        result[key] = {"seconds": seconds, "label": meta["label"], "min_seconds": meta["min_seconds"]}
    return jsonify(result)

@app.route("/settings/intervals", methods=["POST"])
@require_auth
def set_intervals():
    body = request.get_json(force=True, silent=True) or {}
    errors = {}
    changed = []
    for key, seconds in body.items():
        meta = INTERVAL_CHECKS.get(key)
        if not meta:
            errors[key] = "unknown check"
            continue
        try:
            seconds = int(seconds)
        except (TypeError, ValueError):
            errors[key] = "must be a whole number of seconds"
            continue
        if seconds < meta["min_seconds"]:
            errors[key] = f"must be at least {meta['min_seconds']}s"
            continue
        if seconds > MAX_INTERVAL_SECONDS:
            errors[key] = f"must be at most {MAX_INTERVAL_SECONDS}s"
            continue
        timer_path = os.path.join(TIMER_DIR, meta["timer"])
        try:
            with open(timer_path) as f:
                text = f.read()
            new_text, n = re.subn(r"(?m)^OnUnitActiveSec=.*$", f"OnUnitActiveSec={seconds}s", text)
            if n == 0:
                raise ValueError("no OnUnitActiveSec line found")
            with open(timer_path, "w") as f:
                f.write(new_text)
            changed.append(meta["timer"])
        except (OSError, ValueError) as e:
            errors[key] = f"failed to update timer file: {e}"

    if changed:
        try:
            subprocess.run(["systemctl", "--user", "daemon-reload"], check=True, capture_output=True, text=True)
            for timer in changed:
                # restart (not just reload) so the new interval takes effect
                # immediately instead of after the old interval finishes.
                subprocess.run(["systemctl", "--user", "restart", timer], check=True, capture_output=True, text=True)
        except subprocess.CalledProcessError as e:
            errors["_apply"] = f"daemon-reload/restart failed: {e.stderr}"

    status = "success" if not errors else ("partial" if changed else "error")
    return jsonify({"status": status, "errors": errors, "current": get_intervals().get_json()}), (200 if status != "error" else 400)


def _devices_network():
    return get_network_id()

@app.route("/devices", methods=["GET"])
@require_auth
def devices_list():
    items = devices.list_devices(_devices_network())
    return jsonify({
        "network_id": _devices_network(),
        "devices": items,
        "online": sum(1 for d in items if d.get("online")),
        "unknown": sum(1 for d in items if d.get("online") and not d.get("known")),
    })

@app.route("/ports", methods=["GET"])
@require_auth
def ports_list():
    return jsonify({"devices": port_scan.summary(get_network_id())})

@app.route("/ports/<mac>/<int:port>/accept", methods=["POST"])
@require_auth
def ports_accept(mac, port):
    body = request.get_json(force=True, silent=True) or {}
    try:
        port_scan.accept(get_network_id(), devices.normalize_mac(mac), port, body.get("accepted", True))
    except (KeyError, ValueError):
        return jsonify({"status": "error", "output": "unknown device or port"}), 404
    return jsonify({"status": "success"})

@app.route("/ports/scan", methods=["POST"])
@require_auth
def ports_scan_now():
    output = run_command(f"{shlex.quote(sys.executable)} {shlex.quote(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'port_scan.py'))}")
    return jsonify({"status": "success", "output": output})

@app.route("/devices/<mac>", methods=["POST"])
@require_auth
def devices_update(mac):
    body = request.get_json(force=True, silent=True) or {}
    try:
        dev = devices.update_device(_devices_network(), mac,
                                    name=body.get("name") if "name" in body else None,
                                    known=body.get("known") if "known" in body else None,
                                    watch=body.get("watch") if isinstance(body.get("watch"), dict) else None)
    except (ValueError, TypeError) as e:
        return jsonify({"status": "error", "output": str(e)}), 400
    except KeyError:
        return jsonify({"status": "error", "output": "unknown device"}), 404
    return jsonify({"status": "success", "device": dev})

@app.route("/devices/<mac>", methods=["DELETE"])
@require_auth
def devices_forget(mac):
    try:
        devices.forget_device(_devices_network(), mac)
    except ValueError as e:
        return jsonify({"status": "error", "output": str(e)}), 400
    except KeyError:
        return jsonify({"status": "error", "output": "unknown device"}), 404
    return jsonify({"status": "success"})

@app.route("/devices/scan", methods=["POST"])
@require_auth
def devices_scan_now():
    output = run_command(f"{shlex.quote(sys.executable)} {shlex.quote(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'device_scan.py'))}")
    ok = "Error" not in output[:10]
    return jsonify({"status": "success" if ok else "error", "output": output}), (200 if ok else 500)


INFLUX_URL = config.INFLUX_QUERY_URL
INFLUX_DB = config.INFLUX_DB

# Metrics allowed in the generic timeseries endpoint. Whitelisted because the
# metric name is interpolated directly into an InfluxQL query string.
ALLOWED_METRICS = {
    "ping_latency_ms", "ping_jitter_ms", "packet_loss_percent", "network_up",
    "ping_gateway_ms", "ping_google_ms", "ping_cloudflare_ms",
    "speedtest_download_mbps", "speedtest_upload_mbps", "speedtest_ping_ms",
    "dns_resolution_ms", "gateway_reachable",
    "modem_reachable", "modem_ping_ms", "modem_ping_loss_percent",
}

def influx_query(q):
    resp = requests.get(INFLUX_URL, params={"db": INFLUX_DB, "q": q}, timeout=5)
    resp.raise_for_status()
    data = resp.json()
    try:
        series = data["results"][0]["series"]
    except (KeyError, IndexError):
        return []
    if not series:
        return []
    columns = series[0]["columns"]
    return [dict(zip(columns, row)) for row in series[0]["values"]]

def parse_days(default=1):
    try:
        days = float(request.args.get("days", default))
        return max(0.01, min(days, 365))
    except (TypeError, ValueError):
        return default

def resolve_network_filter():
    """Query param `network`: omitted/'current' = current network plus
    legacy untagged data (everything collected before this feature existed
    belongs to whichever network was active before rollout - which is
    'current' until the Pi is actually moved); 'all' = no filtering at all;
    any other value = exactly that network_id, no legacy fallback (legacy
    data can't be attributed to a specific *other* past network)."""
    requested = request.args.get("network", "current")
    if requested == "all":
        return None
    if requested == "current":
        # this place: the current router plus any router linked as the same location (graphs only; evidence stays per router)
        ids = " OR ".join(f"network_id = '{n}'" for n in same_location_ids(get_network_id()))
        return f"({ids} OR network_id = '')"
    return f"network_id = '{requested}'"

def days_clause(days, network_filter=True):
    # InfluxQL duration literals must be integers, so express as whole minutes.
    minutes = max(1, int(round(days * 1440)))
    clauses = [f"time > now() - {minutes}m"]
    if network_filter:
        nf = resolve_network_filter()
        if nf:
            clauses.append(nf)
    return "WHERE " + " AND ".join(clauses)

@app.route("/report/status")
def report_status():
    where = f"WHERE {resolve_network_filter() or '1=1'}"
    rows = influx_query(f"SELECT last(value) FROM network_up {where}")
    latency_rows = influx_query(f"SELECT last(value) FROM ping_latency_ms {where}")
    up = bool(rows[0]["last"]) if rows else None
    latency = latency_rows[0]["last"] if latency_rows else None
    out = {"up": up, "latency_ms": latency}
    if up is False:                                          # how long, and what the monitor thinks is wrong
        try:
            ok = influx_query(f"SELECT last(value) FROM network_up {where} AND value >= 1")
            out["down_since"] = ok[0]["time"] if ok else None
            out["diagnosis"] = outage_diag.current()
        except Exception:
            pass
    return jsonify(out)

CONNECTIVITY_BUCKETS, CONNECTIVITY_MIN_STEP_MIN = 150, 2


def connectivity_step(days):
    """Bucket width in minutes for the connectivity bar: about 150 buckets across the range, never finer than the
    per-minute checks can fill (2 min). A day gets 10-minute buckets (was 12), the last few hours 2-3 minutes, so a
    burst's start and end are visible instead of one pink block."""
    return max(CONNECTIVITY_MIN_STEP_MIN, int(-(-days * 1440 // CONNECTIVITY_BUCKETS)))


@app.route("/report/connectivity")
def report_connectivity():
    """Data behind the dashboard's connectivity bar: coarse buckets of online/loss/latency (a missing bucket means the
    monitor recorded nothing then) and the short drops, so the bar can show degraded time and gaps next to outages."""
    days = parse_days(1)
    where = days_clause(days)
    step = connectivity_step(days)
    def series(measurement, extra=""):
        rows = influx_query(f"SELECT mean(value) AS v FROM {measurement} {where}{extra} GROUP BY time({step}m) fill(none)")
        return {r["time"]: r["v"] for r in rows if r.get("v") is not None}
    up, loss, lat = series("network_up"), series("packet_loss_percent"), series("ping_latency_ms")
    jitter, mos = series("ping_jitter_ms"), series("call_quality_mos")
    dns, sites = series("dns_resolver_up", " AND \"resolver\" = 'system'"), series("service_up")
    since = time.time() - days * 86400
    net_id = _network_param()
    found = [b for b in blipmon.load_blips(net_id, since) if b.get("target") == "internet"]
    bursts = degraded.burst_times([b["t"] for b in found if blipmon.trusted(b)])
    bursts = {int(t // (step * 60)) for t in bursts}
    usual = baseline.baseline_for("ping_latency_ms", net_id, influx_query) if net_id else None
    limits = {r["id"]: r.get("threshold") for r in alerts.effective_rules()}
    buckets = []
    for t in sorted(set(up) | set(loss) | set(lat)):
        values = {"t": t, "up": up.get(t), "loss": loss.get(t), "lat": lat.get(t)}
        slot = int(datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp() // (step * 60))
        values["why"] = degraded.reasons({**values, "jitter": jitter.get(t), "mos": mos.get(t), "dns": dns.get(t), "sites": sites.get(t),
                                          "burst": slot in bursts}, usual, limits.get("high_jitter") or degraded.JITTER_MS,
                                         limits.get("call_quality") or degraded.MOS_MIN)
        buckets.append(values)
    blips = [{"t": b["t"], "s": b["seconds"], "c": b.get("confirmed"), "f": b.get("felt"), **({"e": True} if b.get("seconds_estimated") else {})}
             for b in found]
    return jsonify({"step_min": step, "buckets": buckets, "blips": blips[-300:]})

# Units the monitor depends on: (system-wide?, name). Timers are checked together with the service they start.
ENABLED_STATES = {"enabled", "enabled-runtime", "static", "linked", "linked-runtime", "alias"}


def monitor_units(run=subprocess.run):
    """The monitor's own user units that are switched on, read from systemd/*.in so a new check is never left out: each timer
    (scheduled checks) and each service that has no timer (the always-on ones). If systemctl cannot say, all of them."""
    names = sorted(p.name[:-3] for p in (config.APP_DIR / "systemd").glob("*.in"))
    timed = {n[:-len(".timer")] for n in names if n.endswith(".timer")}
    units = [n for n in names if n.endswith(".timer")] + [n for n in names if n.endswith(".service") and n[:-len(".service")] not in timed]
    try:
        states = run(["systemctl", "--user", "is-enabled", *units], capture_output=True, text=True, timeout=15).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return units
    if len(states) != len(units) or all(st == "not-found" for st in states):
        return units                    # systemctl cannot say, or none is installed as a unit (run by hand, a container, CI)
    return [u for u, st in zip(units, states) if st in ENABLED_STATES]


def health_units():
    return [(True, "influxdb")] + [(False, u) for u in monitor_units()]


def _systemctl_state(system, units):
    """{unit: {"ActiveState":…, "Result":…}} for the given units."""
    cmd = ["systemctl"] + ([] if system else ["--user"]) + ["show", "-p", "Id", "-p", "ActiveState", "-p", "Result"] + units
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=15).stdout
    states = {}
    for block in out.strip().split("\n\n"):
        props = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if props.get("Id"):
            states[props["Id"]] = props
    return states

def service_health():
    problems = []
    units = health_units()
    for system in (True, False):
        names = [u for sysflag, u in units if sysflag == system]
        names = [u if u.endswith((".service", ".timer")) else u + ".service" for u in names]     # systemd reports Ids with the suffix
        wanted = names + [u[:-6] + ".service" for u in names if u.endswith(".timer")]
        try:
            states = _systemctl_state(system, wanted)
        except Exception as e:
            problems.append({"unit": "systemctl", "problem": f"could not check units: {e}"})
            continue
        for u in names:
            st = states.get(u, {})
            if st.get("ActiveState") != "active":
                problems.append({"unit": u, "problem": f"is {st.get('ActiveState', 'missing')}"})
            if u.endswith(".timer"):
                svc = states.get(u[:-6] + ".service", {})
                if svc.get("ActiveState") == "failed":
                    problems.append({"unit": u[:-6] + ".service", "problem": f"last run failed ({svc.get('Result', 'error')})"})
    age = None
    try:
        rows = influx_query(f"SELECT last(value) FROM network_up WHERE {resolve_network_filter() or '1=1'}")
        if rows:
            age = max(0, int(time.time() - datetime.strptime(rows[0]["time"].split(".")[0].rstrip("Z"), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()))
            if age > 600:
                problems.append({"unit": "data", "problem": f"nothing recorded for {age // 60} min"})
    except Exception:
        pass
    return {"ok": not problems, "problems": problems, "checked": len(units), "data_age_s": age}

@app.route("/health/services")
@require_auth
def health_services():
    return jsonify(service_health())

@app.route("/report/patterns")
def report_patterns():
    """When problems happen: downtime minutes and short drops by weekday and hour (the Pi's local time)."""
    days = parse_days(30)
    down = [[0.0] * 24 for _ in range(7)]
    drops = [[0] * 24 for _ in range(7)]
    to_ts = lambda t: datetime.strptime(t[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    outages = _fetch_outages(days)
    for o in outages:
        t, end = to_ts(o["start"]), to_ts(o["end"])
        while t < end:
            d = datetime.fromtimestamp(t)
            nxt = min(end, (d.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)).timestamp())
            down[d.weekday()][d.hour] += (nxt - t) / 60
            t = nxt
    for b in blipmon.load_blips(_network_param(), time.time() - days * 86400):
        if b.get("target") == "internet" and blipmon.trusted(b):
            d = datetime.fromtimestamp(b["t"])
            drops[d.weekday()][d.hour] += 1
    return jsonify({"days": days, "outages": len(outages), "down_min": [[round(v, 1) for v in row] for row in down], "drops": drops})

@app.route("/insights/trends")
def insights_trends():
    return jsonify({"trends": trends.analyse(influx_query)})

@app.route("/integrations/homeassistant")
def integration_homeassistant():
    """One flat JSON for Home Assistant's REST sensors (see the README)."""
    where = f"WHERE {resolve_network_filter() or '1=1'}"
    day = days_clause(1)
    last = lambda m: (influx_query(f"SELECT last(value) FROM {m} {where}") or [{}])[0].get("last")
    mean = lambda m: (influx_query(f"SELECT mean(value) AS v FROM {m} {day}") or [{}])[0].get("v")
    up, uptime, loss = last("network_up"), mean("network_up"), mean("packet_loss_percent")
    return jsonify({"internet_up": None if up is None else bool(up), "latency_ms": last("ping_latency_ms"),
                    "uptime_percent_24h": None if uptime is None else round(100 * uptime, 2),
                    "packet_loss_percent_24h": None if loss is None else round(loss, 2),
                    "outages_24h": len(_fetch_outages(1)), "alerts_firing": sum(1 for r in alerts.status() if r["status"] == "firing"),
                    "location": get_label(get_network_id())})

@app.route("/network/overview")
def network_overview():
    current, out = get_network_id(), []
    for n in list_networks():
        f = f"network_id = '{n['id']}'"
        last = influx_query(f"SELECT last(value) FROM network_up WHERE {f}")
        pct = lambda days: next(iter([round(100 * r["v"], 2) for r in influx_query(f"SELECT mean(value) AS v FROM network_up WHERE {f} AND time > now() - {days}d") if r.get("v") is not None]), None)
        out.append({"id": n["id"], "label": n["label"] or n["id"], "is_current": n["id"] == current,
                    "up": bool(last[0]["last"]) if last else None, "last_seen": last[0]["time"] if last else None,
                    "uptime_24h": pct(1), "uptime_7d": pct(7)})
    return jsonify({"networks": out})

@app.route("/recovery", methods=["GET"])
@require_auth
def recovery_get():
    return jsonify(recovery.get())

@app.route("/recovery", methods=["POST"])
@require_auth
def recovery_save():
    try:
        return jsonify(recovery.save(request.get_json(force=True, silent=True) or {}))
    except (TypeError, ValueError) as e:
        return jsonify({"status": "error", "output": str(e)}), 400

@app.route("/recovery/cycle", methods=["POST"])
@require_auth
def recovery_cycle():
    if not (request.get_json(force=True, silent=True) or {}).get("confirm"):
        return jsonify({"status": "error", "output": "confirmation required"}), 400
    try:
        return jsonify(recovery.power_cycle(reason="manual"))
    except Exception as e:
        return jsonify({"status": "error", "output": str(e)}), 400

@app.route("/report/spark")
def report_spark():
    """Small series for the dashboard's tile sparklines: latency and packet loss over the last day."""
    days = parse_days(1)
    where = days_clause(days)
    step = max(5, int(round(days * 1440 / 48)))
    out = {}
    for key, meas in (("latency", "ping_latency_ms"), ("loss", "packet_loss_percent")):
        rows = influx_query(f"SELECT mean(value) AS v FROM {meas} {where} GROUP BY time({step}m) fill(none)")
        out[key] = [round(r["v"], 2) for r in rows if r.get("v") is not None]
    return jsonify(out)

def _network_param(default="current"):
    """Resolve ?network=: 'current' (default) -> this location's id, 'all' -> None (no filtering), or an explicit id."""
    requested = request.args.get("network", default)
    if requested == "all":
        return None
    if requested == "current":
        return get_network_id()
    return requested if requested in {n["id"] for n in list_networks()} else get_network_id()


@app.route("/networks", methods=["GET"])
@require_auth
def networks_detail():
    """Every location the Pi has been on, with its own settings, for the Locations page."""
    current = get_network_id()
    settings = netsettings.all_settings()
    out = []
    for n in list_networks():
        last_seen = None
        try:
            rows = requests.get(INFLUX_URL, params={"db": INFLUX_DB, "q": f"SELECT last(value) FROM network_up WHERE network_id = '{n['id']}'", "epoch": "s"}, timeout=5).json()
            last_seen = rows["results"][0]["series"][0]["values"][0][0]
        except Exception:
            pass
        isp = None
        try:
            r = requests.get(INFLUX_URL, params={"db": INFLUX_DB, "q": f"SELECT last(value) FROM isp_org WHERE network_id = '{n['id']}'"}, timeout=5).json()
            isp = r["results"][0]["series"][0]["values"][0][1]
        except Exception:
            pass
        st = json.loads(json.dumps(settings.get(n["id"]) or netsettings.get(n["id"])))
        st["modem"] = {"url": st["modem"]["url"], "user": st["modem"]["user"], "password_set": bool(st["modem"]["password"])}      # never echo the password
        out.append({"id": n["id"], "label": n["label"], "name": n["label"] or n["id"], "first_seen": n["first_seen"], "last_seen": last_seen,
                    "is_current": n["id"] == current, "detected_isp": isp, "settings": st})
    out.sort(key=lambda x: (not x["is_current"], -(x["last_seen"] or 0)))
    return jsonify({"current": current, "networks": out})


@app.route("/sla")
@require_auth
def sla_report():
    try:
        months = max(1, min(int(request.args.get("months", 3)), 12))
    except ValueError:
        months = 3
    net = _network_param() or get_network_id()
    rows = sla.recent(months, net)
    return jsonify({"months": rows, "sentences": [sla.describe(r) for r in rows]})

@app.route("/network/setup")
def network_setup():
    """What the pages should call the device the monitor is cabled to. Names only, so it needs no sign-in."""
    return jsonify(netsetup.public())


@app.route("/networks/<net_id>/settings", methods=["POST"])
@require_auth
def networks_settings_update(net_id):
    if net_id not in {n["id"] for n in list_networks()}:
        return jsonify({"status": "error", "output": "unknown network"}), 404
    body = request.get_json(force=True, silent=True) or {}
    try:
        saved = netsettings.update(net_id, body)
    except (ValueError, TypeError) as e:
        return jsonify({"status": "error", "output": str(e)}), 400
    if "coords" in body and net_id == get_network_id():
        threading.Thread(target=lambda: weather.collect(net_id), daemon=True).start()      # first reading from the new spot, now
    return jsonify({"status": "success", "settings": saved})


@app.route("/report/networks")
@app.route("/network/list")
def report_networks():
    current = get_network_id()
    networks = list_networks()
    return jsonify({
        "current": current,
        "networks": [
            {"id": n["id"], "label": n["label"] or n["id"], "first_seen": n["first_seen"], "is_current": n["id"] == current}
            for n in networks
        ],
    })

@app.route("/network/label", methods=["POST"])
@require_auth
def set_network_label():
    body = request.get_json(force=True, silent=True) or {}
    net_id = (body.get("network_id") or "").strip()
    label = body.get("label", "")
    known_ids = {n["id"] for n in list_networks()}
    if net_id not in known_ids:
        return jsonify({"status": "error", "error": "unknown network_id"}), 400
    set_label(net_id, label)
    return jsonify({"status": "success", "networks": list_networks()})

@app.route("/report/summary")
def report_summary():
    days = parse_days(1)
    where = days_clause(days)

    uptime_rows = influx_query(f"SELECT mean(value) FROM network_up {where}")
    uptime_pct = round(uptime_rows[0]["mean"] * 100, 3) if uptime_rows and uptime_rows[0]["mean"] is not None else None

    outage_rows = influx_query(f"SELECT count(value), sum(value) FROM network_outage_duration {where}")
    outage_count = outage_rows[0]["count"] if outage_rows else 0
    total_downtime_s = outage_rows[0]["sum"] if outage_rows and outage_rows[0].get("sum") is not None else 0

    latency_rows = influx_query(f"SELECT mean(value), max(value) FROM ping_latency_ms {where}")
    avg_latency = round(latency_rows[0]["mean"], 2) if latency_rows and latency_rows[0]["mean"] is not None else None
    max_latency = round(latency_rows[0]["max"], 2) if latency_rows and latency_rows[0]["max"] is not None else None

    jitter_rows = influx_query(f"SELECT mean(value) FROM ping_jitter_ms {where}")
    avg_jitter = round(jitter_rows[0]["mean"], 2) if jitter_rows and jitter_rows[0]["mean"] is not None else None

    loss_rows = influx_query(f"SELECT mean(value) FROM packet_loss_percent {where}")
    avg_loss = round(loss_rows[0]["mean"], 2) if loss_rows and loss_rows[0]["mean"] is not None else None

    return jsonify({
        "days": days,
        "uptime_pct": uptime_pct,
        "outage_count": outage_count,
        "total_downtime_seconds": round(total_downtime_s, 1) if total_downtime_s else 0,
        "avg_latency_ms": avg_latency,
        "max_latency_ms": max_latency,
        "avg_jitter_ms": avg_jitter,
        "avg_packet_loss_percent": avg_loss,
    })

def _fetch_outages(days):
    where = days_clause(days)
    rows = influx_query(f"SELECT value FROM network_outage_duration {where} ORDER BY time DESC")
    outages = []
    blips = blipmon.load_blips(since=time.time() - (float(days) + 1) * 86400) if rows else []
    drops_near = outage_diag.near(blips)
    net = _network_param() if rows else None                       # both read once: a month holds hundreds of outages
    log = outage_diag.load_log(net) if rows else []
    for r in rows:
        end = r["time"]
        duration = r["value"]
        end_dt = datetime.strptime(end.split(".")[0], "%Y-%m-%dT%H:%M:%S")
        start_dt = end_dt - timedelta(seconds=duration)
        diag = outage_diag.lookup(end, log=log)
        measured = (outage_diag.offline(diag, drops_near(diag)) if diag else None) or {}
        outages.append({
            "drop_lengths_estimated": bool(measured.get("estimated")),
            "offline_seconds": measured.get("offline_seconds"),
            "longest_drop_seconds": measured.get("longest_drop_seconds"),
            "start": start_dt.strftime("%Y-%m-%d %H:%M:%S") + " UTC",
            "end": end_dt.strftime("%Y-%m-%d %H:%M:%S") + " UTC",
            "duration_seconds": round(duration, 1),
            "cause": diag["cause"] if diag else None,
            "cause_label": outage_diag.labels(outage_diag.entry_words(diag)).get(diag["cause"]) if diag else None,
            "cause_summary": diag["summary"] if diag else None,
            "weather": diag.get("weather") if diag else None,
            "weather_end": diag.get("weather_end") if diag else None,
        })
    return outages

@app.route("/report/outages")
def report_outages():
    days = parse_days(7)
    return jsonify({"days": days, "outages": _fetch_outages(days)})

@app.route("/report/outages.csv")
def report_outages_csv():
    days = parse_days(30)
    outages = _fetch_outages(days)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["start_utc", "end_utc", "duration_seconds", "likely_cause", "temp_f", "humidity_pct", "raining", "wind_mph", "temp_f_end", "humidity_pct_end", "sun", "solar_wm2", "offline_seconds_per_second_monitor", "longest_unbroken_drop_seconds", "drop_lengths_corrected_estimate"])
    for o in outages:
        w = o.get("weather") or {}
        writer.writerow([o["start"], o["end"], o["duration_seconds"], o.get("cause_label") or "",
                         round(weather.c_to_f(w["temp_c"]), 1) if w else "", round(w["humidity_pct"]) if w else "",
                         ("yes" if w.get("precip_mm", 0) > 0 else "no") if w else "", round(w.get("wind_kmh", 0) * 0.621) if w else "",
                         round(weather.c_to_f(o["weather_end"]["temp_c"]), 1) if o.get("weather_end") else "",
                         round(o["weather_end"]["humidity_pct"]) if o.get("weather_end") else "",
                         weather.sun_state(w.get("direct_wm2"), w.get("is_day")) or "",
                         round(w["solar_wm2"]) if w.get("solar_wm2") is not None else "",
                         o["offline_seconds"] or "", o["longest_drop_seconds"] or ""])
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=outage_report_{days}d.csv"},
    )

def _summary_range():
    """(days, extra build() arguments, filename tag) for the outage summary: ?hours= for the short views, else ?days=."""
    asked = request.args.get("hours", "")
    hours = next((h for h in share.HOUR_CHOICES if str(h) == asked), None)
    days = 1 if hours else int(parse_days(7))
    return days, {"hours": hours} if hours else {}, f"{hours}h" if hours else f"{days}d"

@app.route("/outage-summary")
@require_auth
def outage_summary_get():
    days, extra, _ = _summary_range()
    summary = outage_summary.build(days, _network_param(), **extra)
    summary["ai"] = {"configured": outage_summary.ai_configured(), "analysis": outage_summary.cached_analysis(summary)}
    summary["charts"] = outage_charts.with_svg(summary.get("charts"))
    return jsonify(summary)

@app.route("/outage-summary/report.pdf")
@require_auth
def outage_summary_pdf():
    """PDF of the outage summary for the chosen period, with owner-only details removed (safe to send to support)."""
    days, extra, tag = _summary_range()
    try:
        summary = outage_summary.build(days, _network_param(), **extra)
        ai = outage_summary.cached_analysis(summary)
        payload = share.sanitize(summary, ai, None)
        pdf = outage_pdf.build(payload, summary.get("charts") if payload["charts"] else None)
        return Response(pdf, mimetype="application/pdf", headers={"Content-Disposition": f'attachment; filename="outage-report-{tag}.pdf"'})
    except Exception as e:
        logging.exception("outage pdf")
        return jsonify({"error": str(e)}), 500

@app.route("/outage-summary/ai", methods=["POST"])
@require_auth
def outage_summary_ai():
    body = request.get_json(silent=True) or {}
    try:
        days = max(1, min(int(body.get("days", 7)), 90))
    except (TypeError, ValueError):
        return jsonify({"error": "days must be a number"}), 400
    net = body.get("network", "current")
    net_id = None if net == "all" else get_network_id() if net == "current" else (net if net in {n["id"] for n in list_networks()} else get_network_id())
    summary = outage_summary.build(days, net_id)
    try:
        return jsonify(outage_summary.ask_ai(summary, refresh=bool(body.get("refresh"))))
    except outage_summary.AIError as e:
        return jsonify({"error": str(e)}), 503

def _share_state():
    st = share.public_status()
    return {"links": share.summary(), "access": share.access_summary(), **st, "expiry_choices": list(share.EXPIRY_CHOICES),
            "day_choices": list(share.DAY_CHOICES), "sections": [{"key": k, "label": l} for k, l in share.SECTIONS]}

@app.route("/outage-summary/shares", methods=["GET"])
@require_auth
def outage_shares_list():
    return jsonify(_share_state())

@app.route("/outage-summary/shares", methods=["POST"])
@require_auth
def outage_shares_create():
    b = request.get_json(silent=True) or {}
    try:
        share.add_link(get_network_id(), b.get("name", ""), b.get("note", ""), int(b.get("expires_days", 30)), int(b.get("max_days", 30)),
                       b.get("sections") or [], b.get("welcome", ""), bool(b.get("notify", True)),
                       graphs=b.get("graphs") is True)
    except (TypeError, ValueError) as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(_share_state()), 201

@app.route("/outage-summary/shares/<link_id>/<action>", methods=["POST"])
@require_auth
def outage_shares_act(link_id, action):
    try:
        if action == "rotate":
            share.rotate_link(link_id)
        elif action == "graphs":
            share.set_graphs(link_id, (request.get_json(silent=True) or {}).get("on") is True)
        elif action == "full":
            share.set_full(link_id, (request.get_json(silent=True) or {}).get("on") is True)
        elif action == "extend":
            share.extend_link(link_id, int((request.get_json(silent=True) or {}).get("days", 30)))
        else:
            return jsonify({"error": "unknown action"}), 404
    except (TypeError, ValueError) as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(_share_state())

@app.route("/outage-summary/shares/<link_id>", methods=["DELETE"])
@require_auth
def outage_shares_revoke(link_id):
    if not share.revoke_link(link_id):
        return jsonify({"error": "No such link."}), 404
    return jsonify(_share_state())

@app.route("/outage-summary/shares-revoke-idle", methods=["POST"])
@require_auth
def outage_shares_revoke_idle():
    gone = share.revoke_idle((request.get_json(silent=True) or {}).get("days", share.IDLE_DAYS))
    return jsonify({**_share_state(), "revoked": gone})

@app.route("/report/timeseries")
def report_timeseries():
    metric = request.args.get("metric", "ping_latency_ms")
    if metric not in ALLOWED_METRICS:
        return jsonify({"status": "error", "output": "unknown metric"}), 400
    days = parse_days(1)
    # aim for roughly 200 buckets across the requested range
    bucket_minutes = max(1, round((days * 24 * 60) / 200))
    q = (
        f"SELECT mean(value) FROM {metric} "
        f"{days_clause(days)} "
        f"GROUP BY time({bucket_minutes}m) fill(none)"
    )
    rows = influx_query(q)
    points = [{"time": r["time"], "value": r["mean"]} for r in rows if r.get("mean") is not None]
    return jsonify({"metric": metric, "days": days, "bucket_minutes": bucket_minutes, "points": points})

# ------------------------------------------------------------------ insights
def influx_query_by_tag(q, tag):
    """Like influx_query, but for GROUP BY <tag> queries: {tag_value: first_row_dict}."""
    resp = requests.get(INFLUX_URL, params={"db": INFLUX_DB, "q": q}, timeout=8)
    resp.raise_for_status()
    try:
        series = resp.json()["results"][0]["series"]
    except (KeyError, IndexError):
        return {}
    return {s["tags"][tag]: dict(zip(s["columns"], s["values"][0])) for s in series if s.get("values")}

@app.route("/insights/isp")
def insights_isp():
    days = parse_days(30)
    cutoff = time.time() - days * 86400
    causes = {}
    for e in outage_diag.load_log(_network_param()):
        try:
            if datetime.strptime(e["end"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp() >= cutoff:
                causes[e["cause"]] = causes.get(e["cause"], 0) + 1
        except ValueError:
            pass
    return jsonify(insights.isp_report(influx_query, days_clause(days), days, causes=causes,
                                       words=netsetup.words(_network_param(), None, time.time() - days * 86400)))

def blip_data(days, net_id):
    """Short-drop summary for one location (or all if net_id is None)."""
    since = time.time() - days * 86400
    every = [b for b in blipmon.load_blips(net_id, since) if b["target"] == "internet"]
    blips = [b for b in every if blipmon.trusted(b)]
    seg = {}
    scope = f" AND network_id = '{net_id}'" if net_id else ""
    for target in ("gateway", "isp", "internet"):
        rows = influx_query(f"SELECT mean(value) AS v FROM blip_loss_percent WHERE time > now() - {int(days * 1440)}m AND target = '{target}'{scope}{blipmon.segment_clause(target)}")
        if rows and rows[0].get("v") is not None:
            seg[target] = rows[0]["v"]
    if not blipmon.credible_loss(seg.get("isp"), seg.get("internet")):
        del seg["isp"]
    return insights.blip_report(blips, days, seg, ignored=len(every) - len(blips))

@app.route("/insights/blips")
def insights_blips():
    days = parse_days(7)
    return jsonify(blip_data(days, _network_param()))

@app.route("/insights/servers")
def insights_servers():
    days = parse_days(30)
    net = _network_param() or get_network_id()
    prov = netsettings.get(net)["provider"]["name"] or "your provider"
    return jsonify({"days": days, **multi_speed.compare(multi_speed.load(net, time.time() - days * 86400), prov)})

@app.route("/graphs/data")
def graphs_data():
    import blipmon
    import graph_tiles
    import graphs
    net = _network_param()                      # only ever a known location id, or None for all
    where = None
    if net:                                     # this location also owns the readings from before locations were tagged
        where = f"(network_id = '{net}' OR network_id = '')" if net == get_network_id() else f"network_id = '{net}'"
    days, now = parse_days(1), time.time()
    view = request.args.get("view")
    view = view if view in graphs.VIEWS else "graphs"
    out = graphs.data(days, where, graphs.influx_series, outage_diag.load_log(net), now, view,
                      drops=(lambda since: blipmon.load_blips(net, since)) if net else None)
    out["tiles"] = graph_tiles.tiles(days, where, graphs.influx_series, signed_in(), now, graphs.VIEWS[view][1])
    return jsonify(out)

@app.route("/insights/outage-patterns")
def insights_outage_patterns():
    import outage_patterns
    return jsonify(outage_patterns.report(parse_days(30), _network_param() or get_network_id()))

@app.route("/insights/sun")
def insights_sun():
    import sun_page
    return _weather_page(sun_page)

@app.route("/insights/rain")
def insights_rain():
    import rain_page
    return _weather_page(rain_page)

@app.route("/insights/noise")
def insights_noise():
    import noise
    import noise_page
    kind = request.args.get("range")
    return _weather_page(noise_page, lambda net, where, days, rows: noise_page.report(
        net, where, days, rows, kind if kind in noise.RANGES else "low", request.args.get("setup")))

def _noise_change(change):
    try:
        return jsonify({"status": "success", "saved": change()})
    except ValueError as e:
        return jsonify({"status": "error", "output": str(e)}), 400

@app.route("/noise/setup", methods=["POST"])
@require_auth
def noise_setup():
    import noise
    body = request.get_json(force=True, silent=True)
    body = body if isinstance(body, dict) else {}
    return _noise_change(lambda: noise.add_setup(body.get("place"), body.get("attenuation", 0), body.get("lna")))

@app.route("/noise/marks", methods=["POST"])
@require_auth
def noise_mark():
    import noise
    body = request.get_json(force=True, silent=True)
    return _noise_change(lambda: noise.add_mark(body.get("text") if isinstance(body, dict) else None))

@app.route("/noise/marks/<mark_id>", methods=["DELETE"])
@require_auth
def noise_mark_remove(mark_id):
    import noise
    if not noise.remove_mark(mark_id):
        return jsonify({"status": "error", "output": "no such mark"}), 404
    return jsonify({"status": "success"})

def _weather_page(page, make=None):
    import graphs
    net = _network_param() or get_network_id()              # one place only: its weather says nothing about another's drops
    where = f"(network_id = '{net}' OR network_id = '')" if net == get_network_id() else f"network_id = '{net}'"
    rows = lambda sql: [r for _, found in graphs.influx_series(sql) for r in found]
    if make:
        return jsonify(make(net, where, min(parse_days(1), 90), rows))
    earlier = [n for n in same_location_ids(net) if n != net]
    return jsonify(page.report(net, where, min(parse_days(30), 90), rows, earlier=earlier, include_earlier=request.args.get("earlier") != "0"))

@app.route("/insights/weather/charts")
def insights_weather_charts():
    import weather_report
    return jsonify(weather_report.charts(parse_days(90), _network_param() or get_network_id()))

@app.route("/insights/weather")
def insights_weather():
    import weather_report
    days = parse_days(90)
    return jsonify(weather_report.report(days, _network_param() or get_network_id()))

@app.route("/insights/plan", methods=["GET"])
def insights_plan_get():
    return jsonify(insights.load_plan())

@app.route("/insights/plan", methods=["POST"])
@require_auth
def insights_plan_set():
    body = request.get_json(force=True, silent=True) or {}
    try:
        return jsonify(insights.save_plan(body.get("down", 0), body.get("up", 0)))
    except (TypeError, ValueError) as e:
        return jsonify({"status": "error", "output": str(e)}), 400

@app.route("/insights/dns")
def insights_dns():
    days = parse_days(1)
    where = days_clause(days)
    cached = influx_query_by_tag(f"SELECT mean(value) AS mean FROM dns_resolver_cached_ms {where} GROUP BY resolver", "resolver")
    uncached = influx_query_by_tag(f"SELECT mean(value) AS mean, max(value) AS max, count(value) AS n FROM dns_resolver_uncached_ms {where} GROUP BY resolver", "resolver")
    last = influx_query_by_tag(f"SELECT last(value) AS last FROM dns_resolver_uncached_ms {where} GROUP BY resolver", "resolver")
    up = influx_query_by_tag(f"SELECT mean(value) AS mean FROM dns_resolver_up {where} GROUP BY resolver", "resolver")
    out = []
    for name in sorted(set(cached) | set(uncached) | set(up)):
        r = lambda d, k: (round(d[name][k], 1) if name in d and d[name].get(k) is not None else None)
        out.append({"resolver": name, "cached_ms": r(cached, "mean"), "uncached_ms": r(uncached, "mean"),
                    "uncached_max_ms": r(uncached, "max"), "last_uncached_ms": r(last, "last"),
                    "reliability_pct": round(100 * up[name]["mean"], 1) if name in up and up[name].get("mean") is not None else None})
    out.sort(key=lambda x: (x["uncached_ms"] is None, x["uncached_ms"] or 0))
    best = next((x for x in out if x["uncached_ms"] is not None), None)
    return jsonify({"days": days, "resolvers": out, "fastest": best["resolver"] if best else None})

@app.route("/report/evidence.pdf")
@require_auth
def evidence_pdf():
    try:
        import evidence
    except ImportError:
        return jsonify({"status": "error", "output": "PDF support (reportlab) is not installed; re-run ./install.sh --no-system"}), 501
    days = parse_days(30)
    path = config.state_file(f"evidence_{os.getpid()}.pdf")
    try:
        data = evidence.gather(days, _network_param() or get_network_id())
        data["report_id"] = ledger.next_id()
        evidence.build_pdf(path, data)
        ledger.record_file(path, "evidence", meta={"days": days, "network_id": data["network_id"]})
        return send_file(path, mimetype="application/pdf", as_attachment=True,
                         download_name=f"isp-evidence-{datetime.now():%Y%m%d}-{days:g}d.pdf")
    except Exception as e:
        return jsonify({"status": "error", "output": str(e)}), 500

# ---------------------------------------------------------------- diagnostics
def _last(measurement, extra=""):
    rows = influx_query(f'SELECT last(value) AS v FROM "{measurement}" WHERE time > now() - 3h {extra}')
    return rows[0]["v"] if rows and rows[0].get("v") is not None else None

@app.route("/diagnostics/path")
def diagnostics_path():
    try:
        with open(path_monitor.SNAPSHOT) as f:
            snap = json.load(f)
    except (OSError, ValueError):
        return jsonify({"status": "error", "output": "No route scan yet (runs every 10 minutes)."}), 404
    if snap.get("network_id") not in (None, get_network_id()):
        return jsonify({"status": "error", "output": "No route scan yet for this location (runs every 10 minutes)."}), 404
    snap = gateway_check.review(snap)
    snap["route_changes_30d"] = len(events.list_events(30, {"route_change"}, network_id=get_network_id()))
    return jsonify(snap)

@app.route("/diagnostics/link")
def diagnostics_link():
    iface = config.NET_IFACE
    link = link_health.read_link(iface)
    if link is None:
        return jsonify({"status": "error", "output": f"Interface {iface} not found."}), 404
    since = "time > now() - 24h"
    def agg(metric, fn):
        rows = influx_query(f'SELECT {fn}("value") AS v FROM "{metric}" WHERE {since}')
        return rows[0]["v"] if rows and rows[0].get("v") is not None else 0
    best = link_health.best_speed(get_network_id())
    return jsonify({"iface": iface, "carrier": link["carrier"], "speed_mbps": link["speed"], "duplex": link["duplex"], "best_speed_mbps": best,
                    "errors_24h": agg("link_errors_delta", "sum"), "drops_24h": agg("link_drops_delta", "sum"),
                    "flaps_24h": agg("link_carrier_changes_delta", "sum"), "min_speed_24h": agg("link_speed_mbps", "min") or None})

@app.route("/diagnostics/modem")
def diagnostics_modem():
    cfg = netsettings.get(get_network_id()).get("modem") or {}
    out = {"configured": bool(cfg.get("url")), "limits": modem_stats.LIMITS}
    try:
        with open(modem_stats.SNAPSHOT) as f:
            snap = json.load(f)
        if snap.get("network_id") in (None, get_network_id()):
            out.update(time=snap["time"], parsed=snap["parsed"], summary=snap["summary"])
    except (OSError, ValueError):
        pass
    return jsonify(out)

@app.route("/diagnostics/lan")
def diagnostics_lan():
    host, _port = netsettings.lan_peer(get_network_id())
    out = {"configured": bool(host), "host": host, "iperf3_installed": bool(shutil.which("iperf3") or config.get("IPERF3_BIN"))}
    if host:
        try:
            with open(config.state_file("lan_speed.json")) as f:
                st = json.load(f)
            same = st.get("network_id") in (None, get_network_id())
            out["last_run"] = st.get("time") if same else None
            out["error"] = (None if st.get("ok") else st.get("message")) if same else None
        except (OSError, ValueError):
            out["error"] = None
        week = "time > now() - 7d"
        med = lambda m: (influx_query(f'SELECT median("value") AS v FROM "{m}" WHERE {week}') or [{}])[0].get("v")
        out.update({"down_mbps": _last("lan_down_mbps"), "up_mbps": _last("lan_up_mbps"), "retransmits": _last("lan_retransmits"),
                    "median_down_7d": med("lan_down_mbps"), "median_up_7d": med("lan_up_mbps"),
                    "wan_down_7d": med("speedtest_download_mbps")})
        lan, wan = out["median_down_7d"], out["wan_down_7d"]
        if lan and wan:
            if lan < 0.4 * 1000 and lan < 1.3 * wan:
                out["verdict"] = f"Your LAN ({lan:.0f} Mbps) is barely faster than your internet ({wan:.0f} Mbps), so the LAN could be limiting you. Check cables, the switch and Wi-Fi."
            elif lan >= 2 * wan:
                out["verdict"] = f"Your LAN ({lan:.0f} Mbps) is much faster than your internet ({wan:.0f} Mbps), so any slowness is on the provider's side."
            else:
                out["verdict"] = f"LAN {lan:.0f} Mbps, internet {wan:.0f} Mbps."
    return jsonify(out)

@app.route("/diagnostics/quality")
def diagnostics_quality():
    days = parse_days(1)
    now_mos = _last("call_quality_mos")
    where = days_clause(days)
    rows = influx_query(f'SELECT mean(value) AS v FROM call_quality_mos {where} GROUP BY time(1h) fill(none)')
    hours = [None] * 24
    buckets = [[] for _ in range(24)]
    for r in rows:
        if r.get("v") is not None:
            buckets[insights._local(r["time"]).hour].append(r["v"])
    hours = [round(sum(b) / len(b), 2) if b else None for b in buckets]
    return jsonify({"mos": now_mos, "rating": quality.rating(now_mos) if now_mos else None, "by_hour": hours})

@app.route("/diagnostics/services", methods=["GET"])
@require_auth
def diagnostics_services():
    out = []
    for s in service_check.load_services():
        sid = service_check.safe_name(s["name"])
        tag = f"AND \"service\" = '{sid}'"
        up = (influx_query(f'SELECT mean(value) AS v FROM service_up WHERE time > now() - 24h {tag}') or [{}])[0].get("v")
        stats = (influx_query(f'SELECT mean(value) AS m, max(value) AS mx FROM service_total_ms WHERE time > now() - 24h {tag}') or [{}])[0]
        parts = {k: _last(f"service_{k}_ms", tag) for k in ("dns", "connect", "tls", "ttfb", "total")}
        out.append({"name": s["name"], "url": s["url"], "id": sid, "up_pct_24h": round(100 * up, 1) if up is not None else None,
                    "avg_total_ms": round(stats["m"], 1) if stats.get("m") is not None else None,
                    "worst_total_ms": round(stats["mx"], 1) if stats.get("mx") is not None else None, "last": parts,
                    "up_now": (_last("service_up", tag) or 0) >= 1 if _last("service_up", tag) is not None else None})
    net = {"ipv6_available": _last("ipv6_available"), "ipv6_ok": _last("ipv6_ok"), "mtu_ok": _last("path_mtu_ok")}
    return jsonify({"services": out, "network": net})

@app.route("/diagnostics/services", methods=["POST"])
@require_auth
def diagnostics_services_set():
    body = request.get_json(force=True, silent=True) or {}
    try:
        return jsonify({"status": "success", "services": service_check.save_services(body.get("services", []))})
    except (TypeError, ValueError, AttributeError) as e:
        return jsonify({"status": "error", "output": str(e)}), 400

@app.route("/events")
@require_auth
def events_list():
    kinds = set(filter(None, request.args.get("kinds", "").split(","))) or None
    days, net = parse_days(7), _network_param()
    place = same_location_ids(net) if net and request.args.get("network", "current") == "current" else net   # the Timeline shows the whole place
    found = events.list_events(days, kinds, limit=1500, network_id=place)
    if request.args.get("router") != "1" or kinds and "router" not in kinds:
        return jsonify({"events": found, "current": get_network_id()})
    import router_analysis
    import router_log
    found += router_analysis.timeline_events(router_analysis.key_events(min(days, router_log.KEEP_DAYS), net))
    found.sort(key=lambda e: e["t"], reverse=True)
    return _private_json({"events": found, "current": get_network_id()})

@app.route("/monitor-health")
@require_auth
def monitor_health_summary():
    return jsonify(monitor_health.summary())

# ---------------------------------------------------------------- incidents
def _incident_or_404(incident_id):
    inc = incidents.get(incident_id)
    return inc

@app.route("/incidents", methods=["GET"])
@require_auth
def incidents_list():
    items = incidents.list_all(_network_param())
    for i in items:
        i["tickets"] = incidents.tickets(i)
    return jsonify({"incidents": items})

@app.route("/incidents", methods=["POST"])
@require_auth
def incidents_create():
    body = request.get_json(force=True, silent=True) or {}
    try:
        inc = incidents.create(body.get("title"), body.get("start"), body.get("end"), note=body.get("note", ""))
    except (ValueError, TypeError) as e:
        return jsonify({"status": "error", "output": str(e)}), 400
    return jsonify({"status": "success", "incident": inc})

@app.route("/incidents/<incident_id>", methods=["GET"])
@require_auth
def incidents_get(incident_id):
    inc = incidents.get(incident_id)
    return (jsonify(inc), 200) if inc else (jsonify({"status": "error", "output": "unknown incident"}), 404)

def _incident_edit(incident_id, fn):
    try:
        return jsonify({"status": "success", "incident": fn()})
    except KeyError:
        return jsonify({"status": "error", "output": "unknown incident"}), 404
    except (ValueError, TypeError, IndexError) as e:
        return jsonify({"status": "error", "output": str(e)}), 400

@app.route("/incidents/<incident_id>", methods=["POST"])
@require_auth
def incidents_update(incident_id):
    b = request.get_json(force=True, silent=True) or {}
    return _incident_edit(incident_id, lambda: incidents.update(incident_id, title=b.get("title"), status=b.get("status"),
                                                                start=b.get("start"), end=b.get("end"), clear_end=bool(b.get("clear_end"))))

@app.route("/incidents/<incident_id>/notes", methods=["POST"])
@require_auth
def incidents_note(incident_id):
    b = request.get_json(force=True, silent=True) or {}
    return _incident_edit(incident_id, lambda: incidents.add_note(incident_id, b.get("text", "")))

@app.route("/incidents/<incident_id>/contacts", methods=["POST"])
@require_auth
def incidents_contact(incident_id):
    b = request.get_json(force=True, silent=True) or {}
    return _incident_edit(incident_id, lambda: incidents.add_contact(incident_id, b.get("channel", "phone"), b.get("rep", ""), b.get("ticket", ""),
                                                                    b.get("outcome", ""), b.get("followup"), b.get("when")))

@app.route("/incidents/<incident_id>/contacts/<int:index>/done", methods=["POST"])
@require_auth
def incidents_followup_done(incident_id, index):
    b = request.get_json(force=True, silent=True) or {}
    return _incident_edit(incident_id, lambda: incidents.mark_followup_done(incident_id, index, b.get("done", True)))

@app.route("/incidents/<incident_id>", methods=["DELETE"])
@require_auth
def incidents_delete(incident_id):
    try:
        incidents.delete(incident_id)
    except KeyError:
        return jsonify({"status": "error", "output": "unknown incident"}), 404
    return jsonify({"status": "success"})

@app.route("/incidents/<incident_id>/case.json")
@require_auth
def incidents_case_json(incident_id):
    try:
        return jsonify(case.gather(incident_id))
    except KeyError:
        return jsonify({"status": "error", "output": "unknown incident"}), 404

@app.route("/incidents/<incident_id>/case.pdf")
@require_auth
def incidents_case_pdf(incident_id):
    path = config.state_file(f"case_{os.getpid()}.pdf")
    try:
        data = case.gather(incident_id)
        data["report_id"] = ledger.next_id()
        case.build_pdf(path, data)
        ledger.record_file(path, "case", meta={"incident": incident_id})
    except KeyError:
        return jsonify({"status": "error", "output": "unknown incident"}), 404
    except Exception as e:
        return jsonify({"status": "error", "output": str(e)}), 500
    return send_file(path, mimetype="application/pdf", as_attachment=True, download_name=f"case-{incident_id}.pdf")

# ------------------------------------------------------------- support-call mode
@app.route("/callmode/start", methods=["POST"])
@require_auth
def callmode_start():
    try:
        return jsonify({"status": "success", "job": callmode.start()})
    except RuntimeError as e:
        return jsonify({"status": "error", "output": str(e)}), 409

@app.route("/callmode/<job_id>")
@require_auth
def callmode_get(job_id):
    job = callmode.get(job_id)
    return (jsonify(job), 200) if job else (jsonify({"status": "error", "output": "unknown or expired diagnostic"}), 404)

@app.route("/callmode/<job_id>/save", methods=["POST"])
@require_auth
def callmode_save(job_id):
    job = callmode.get(job_id)
    if not job or not job["done"]:
        return jsonify({"status": "error", "output": "that diagnostic has not finished"}), 400
    b = request.get_json(force=True, silent=True) or {}
    text = (f"Support-call diagnostic ({datetime.fromtimestamp(job['finished']):%Y-%m-%d %H:%M}):\n" + "\n".join(s["summary"] for s in job["steps"] if s.get("summary"))
            + "\nConclusion: " + " ".join(job["verdict"]))
    try:
        return jsonify({"status": "success", "incident": incidents.add_note(b.get("incident_id", ""), text)})
    except KeyError:
        return jsonify({"status": "error", "output": "unknown incident"}), 404

@app.route("/talking-points")
@require_auth
def talking_points():
    return jsonify({"points": talking.build(parse_days(30), _network_param() or get_network_id())})

@app.route("/ledger/lookup")
def ledger_lookup():
    """Does this file fingerprint belong to a report this monitor produced? Reveals nothing beyond that."""
    sha = request.args.get("sha256", "").strip().lower()
    if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
        return jsonify({"status": "error", "output": "give a 64-character SHA-256"}), 400
    ok, bad = ledger.verify_chain()
    entry = ledger.find(sha)
    return jsonify({"chain_ok": ok, "found": bool(entry) and ok,
                    "report": {"seq": entry["seq"], "kind": entry["kind"], "time": entry["t"]} if entry else None})

# ---------------------------------------------------------------- router log
# The lines hold device addresses and names, so both routes need the login (or Tailscale), are never stored by the
# browser, and are not part of the read-only share server.
def _private_json(payload):
    resp = jsonify(payload)
    resp.headers["Cache-Control"] = "no-store"
    return resp

def _case(fn):
    """Run a case-file action, turning its explanations into a 400 the page can show."""
    try:
        import casefile
        return fn(casefile)
    except ImportError:
        return jsonify({"status": "error", "output": "PDF support (reportlab) is not installed; re-run ./install.sh --no-system"}), 501
    except Exception as e:
        known = type(e).__name__ == "CaseError"
        if not known:
            logging.exception("case file failed")
        return jsonify({"status": "error", "output": str(e) if known else "The case file could not be made; see the API log."}), 400 if known else 500

@app.route("/case-file", methods=["GET", "POST"])
@require_auth
def case_file():
    if request.method == "POST":
        body = request.get_json(silent=True)                  # JSON only: another website cannot send it without being allowed to
        if not isinstance(body, dict):
            return jsonify({"status": "error", "output": "Send the period as JSON."}), 400
        return _case(lambda c: _private_json(c.draft(body)))
    def info(c):
        settings = netsettings.get(get_network_id())
        return _private_json({"drafts": c.drafts(), "ai": bool(config.get("ANTHROPIC_API_KEY")),
                              "provider": settings["provider"]["name"], "account": settings["provider"]["account"]})
    return _case(info)

@app.route("/case-file/<draft_id>")
@require_auth
def case_file_draft(draft_id):
    return _case(lambda c: _private_json(c.load(draft_id)))

@app.route("/case-file/<draft_id>/download", methods=["POST"])
@require_auth
def case_file_download(draft_id):
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"status": "error", "output": "Send the wording as JSON."}), 400
    def make(c):
        data, name = c.build(draft_id, body.get("sections"), as_zip=bool(body.get("zip")))
        resp = send_file(io.BytesIO(data), mimetype="application/zip" if name.endswith(".zip") else "application/pdf",
                         as_attachment=True, download_name=name)
        resp.headers["Cache-Control"] = "no-store"
        return resp
    return _case(make)

# Periods with a known cause (moving equipment, a support restart): reports leave them out and list them. See known_causes.py.
def _known_list():
    import known_causes
    return _private_json({"periods": [{k: p[k] for k in ("id", "start", "end", "reason")} for p in reversed(known_causes.load())]})

@app.route("/known-causes", methods=["GET", "POST"])
@require_auth
def known_causes_list():
    import known_causes
    if request.method == "POST":
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"status": "error", "output": "Send the period as JSON."}), 400
        try:
            known_causes.add(str(body.get("from") or ""), str(body.get("to") or ""), str(body.get("reason") or ""))
        except ValueError as e:
            return jsonify({"status": "error", "output": str(e)}), 400
    return _known_list()

@app.route("/known-causes/<pid>/remove", methods=["POST"])
@require_auth
def known_causes_remove(pid):
    import known_causes
    if not re.fullmatch(r"[0-9a-f]{6}", pid) or not known_causes.remove(pid):
        return jsonify({"status": "error", "output": "No such period."}), 404
    return _known_list()

@app.route("/live-drops")
@require_auth
def live_drops_status():
    import live_drops
    return _private_json(live_drops.status(min(parse_days(1), 30), net_id=get_network_id()))

@app.route("/live-drops/packets")
@require_auth
def live_drops_packets():
    import live_drops
    try:
        at = float(request.args["at"]) if request.args.get("at") else None
        if at is not None and not 0 < at < 1e11:
            raise ValueError
    except ValueError:
        return jsonify({"error": "bad time"}), 400
    return _private_json(live_drops.packets(at))

@app.route("/router-log")
@require_auth
def router_log_report():
    import router_analysis
    import router_log
    days = min(parse_days(1), router_log.KEEP_DAYS)
    return _private_json(router_analysis.report(days, _network_param()))

@app.route("/router-log/events")
@require_auth
def router_log_events():
    import router_analysis
    import router_log
    days = min(parse_days(7), router_log.KEEP_DAYS)
    return _private_json({"events": router_analysis.key_events(days, _network_param()),
                          "before_s": router_analysis.MATCH_BEFORE_S, "after_s": router_analysis.MATCH_AFTER_S})

@app.route("/router-log/lines")
@require_auth
def router_log_lines():
    import router_analysis
    import router_log
    a = request.args
    try:
        limit = int(a.get("limit", 100))
        at = float(a["at"]) if a.get("at") else None
        window = float(a.get("window", 120))
        if at is not None and not 0 < at < 1e11 or not 0 <= window < 1e6:
            raise ValueError
    except ValueError:
        return jsonify({"status": "error", "output": "limit, at and window must be numbers"}), 400
    return _private_json(router_analysis.lines(min(parse_days(1), router_log.KEEP_DAYS), _network_param(), a.get("kind") or None,
                                               a.get("process") or None, a.get("q", ""), a.get("before"), limit,
                                               at=at, window=window, sort=a.get("type") or None))

# Outside addresses that tried the router's login, and reporting them to their provider by hand. Owner only (the same
# login as the other controls); never part of the read-only share server.
@app.route("/router-log/outside")
@require_auth
def router_log_outside():
    import abuse_report
    import router_log
    return _private_json(abuse_report.overview(min(parse_days(7), router_log.KEEP_DAYS), _network_param()))

def _outside_call(work):
    try:
        return _private_json(work())
    except ValueError as e:
        return jsonify({"status": "error", "output": str(e)}), 409

@app.route("/router-log/outside/lookup", methods=["POST"])
@require_auth
def router_log_outside_lookup():
    import abuse_report
    import router_log
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("ip"), str):
        return jsonify({"status": "error", "output": "ip is required"}), 400
    return _outside_call(lambda: abuse_report.look_up(data["ip"], router_log.KEEP_DAYS))

@app.route("/router-log/outside/draft")
@require_auth
def router_log_outside_draft():
    import abuse_report
    import router_log
    return _outside_call(lambda: abuse_report.draft(request.args.get("ip", ""), min(parse_days(7), router_log.KEEP_DAYS), _network_param()))

@app.route("/router-log/outside/send", methods=["POST"])
@require_auth
def router_log_outside_send():
    import abuse_report
    import router_log
    data = request.get_json(silent=True)                   # JSON only: a plain form on another site cannot send it
    if not isinstance(data, dict) or data.get("confirm") is not True or not isinstance(data.get("ip"), str) or not isinstance(data.get("review"), str):
        return jsonify({"status": "error", "output": "ip, review and confirm are required"}), 400
    return _outside_call(lambda: abuse_report.send_reviewed(data["ip"], data["review"], min(parse_days(7), router_log.KEEP_DAYS), _network_param()))

@app.route("/insights/wifi")
@require_auth
def insights_wifi():
    try:
        with open(config.DATA_DIR / "wifi_scan.json") as f:
            snap = json.load(f)
        if snap.get("network_id") not in (None, get_network_id()):
            raise OSError("snapshot is from another location")
        return jsonify(snap)
    except (OSError, ValueError):
        return jsonify({"status": "error", "output": "No Wi-Fi scan yet (needs a Wi-Fi interface and NetworkManager)."}), 404


selfimprove_page.register(app, require_auth)
wifilog.register(app, require_auth)


def quiet_access_log():
    """Stop werkzeug logging one line per request. The web page polls the API every few seconds, which
    wrote 3-9 MB a day to the SD card (into daily_summary_<date>.log, because importing daily_summary
    sets up logging under that name). Warnings and errors are still logged."""
    logging.getLogger("werkzeug").setLevel(logging.WARNING)


if __name__ == "__main__":
    quiet_access_log()
    app.run(host="0.0.0.0", port=config.API_PORT)
