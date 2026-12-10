#!/usr/bin/env python3
"""Validates netmon.conf and says what is wrong before it causes a confusing
failure: typos in key names, ports out of range, malformed URLs and so on.
Exit status 1 if there are errors (warnings don't fail).

    configcheck.py [path/to/netmon.conf]
"""
import difflib
import re
import sys
from pathlib import Path

import config

EXAMPLE = config.APP_DIR / "netmon.conf.example"
PORTS = ("WEB_PORT", "API_PORT", "LAN_IPERF_PORT", "ROUTERLOG_PORT", "REMOTE_LOCAL_PORT")
URLS = ("INFLUX_URL", "NTFY_SERVER", "HEARTBEAT_URL")
# Grafana was removed; settings files written before then still carry these, which is harmless
RETIRED = {"GRAFANA_URL", "GRAFANA_USER", "GRAFANA_PASS", "GRAFANA_DATASOURCE_UID", "GRAFANA_DASHBOARD_UID", "GRAFANA_MOBILE_UID", "PDF_EXPORT_SCRIPT"}
INTS = ("PLAN_DOWN_MBPS", "PLAN_UP_MBPS", "BACKUP_KEEP", "LAN_IPERF_SECONDS", "BLIP_BUCKET_SECONDS", "ROUTERLOG_MAX_MB", "ROUTERLOG_KEEP_DAYS",
        "ABUSE_MIN_ATTEMPTS", "ABUSE_COOLDOWN_DAYS", "ABUSE_MAX_PER_RUN")
NTFY_EVENTS = {"outage", "new_device", "alert"}
RESOLVER_RE = re.compile(r"^(router|system|[A-Za-z0-9.\-:]+)$")


def known_keys():
    keys = set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]+)=", EXAMPLE.read_text(), re.M)) if EXAMPLE.exists() else set()
    return keys | RETIRED | {"SPEEDTEST_BIN", "IPERF3_BIN", "DATA_DIR", "LOG_DIR", "SYSTEMD_USER_DIR", "SD_DEVICE", "NTFY_TOKEN", "INFLUX_BACKUP_HOST", "BACKUP_DIR"}


def read(path):
    values = {}
    for n, line in enumerate(Path(path).read_text().splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            values[f"<line {n}>"] = line
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def check(values):
    """Returns (errors, warnings) as lists of strings."""
    errors, warnings = [], []
    known = known_keys()
    for k, v in values.items():
        if k.startswith("<line"):
            errors.append(f"{k}: not a KEY=VALUE line: {v!r}")
            continue
        if k not in known:
            near = difflib.get_close_matches(k, known, n=1)
            warnings.append(f"unknown setting {k}" + (f" (did you mean {near[0]}?)" if near else ""))
        if v == "":
            continue
        if k in PORTS and not (v.isdigit() and 1 <= int(v) <= 65535):
            errors.append(f"{k}={v}: must be a port number (1-65535)")
        elif k in INTS and not (v.isdigit() and int(v) >= 0):
            errors.append(f"{k}={v}: must be a whole number")
        elif k in URLS and not re.match(r"^https?://[^\s/]+", v):
            errors.append(f"{k}={v}: must be a URL starting with http:// or https://")
        elif k == "DNS_RESOLVERS" and not all(RESOLVER_RE.match(x.strip()) for x in v.split(",") if x.strip()):
            errors.append(f"DNS_RESOLVERS={v}: use a comma list of router, system or addresses")
        elif k == "NTFY_EVENTS" and not {x.strip() for x in v.split(",") if x.strip()} <= NTFY_EVENTS:
            errors.append(f"NTFY_EVENTS={v}: choose from {', '.join(sorted(NTFY_EVENTS))}")
        elif k == "BACKUP_TARGET" and not re.match(r"^[^@\s]+@[^:\s]+:/\S*$", v):
            errors.append(f"BACKUP_TARGET={v}: expected user@host:/path")
        elif k == "NET_IFACE" and not Path("/sys/class/net", v).exists():
            warnings.append(f"NET_IFACE={v}: no such network interface on this machine")
        elif k in ("WEB_PORT", "API_PORT") and values.get("WEB_PORT") == values.get("API_PORT") and values.get("WEB_PORT"):
            errors.append("WEB_PORT and API_PORT must be different")
    if values.get("NTFY_TOPIC") and len(values["NTFY_TOPIC"]) < 12:
        warnings.append("NTFY_TOPIC is short; anyone who guesses it can read and post to it (run: netmon notify-setup)")
    return errors, warnings


def main(argv):
    path = argv[1] if len(argv) > 1 else config.CONF_FILE
    if not Path(path).exists():
        print(f"No settings file at {path}; defaults will be used.")
        return 0
    errors, warnings = check(read(path))
    for w in warnings:
        print("warning:", w)
    for e in errors:
        print("ERROR:", e)
    if not errors:
        print(f"{path}: OK" + (f" ({len(warnings)} warning{'s' if len(warnings) != 1 else ''})" if warnings else ""))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
