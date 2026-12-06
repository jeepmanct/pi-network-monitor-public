#!/usr/bin/env python3
"""Per-service checks: times a real HTTPS request to the sites you rely on
and breaks it into DNS, connect, TLS and first-byte time, so "the internet is
slow" becomes "only YouTube is slow" or "DNS is the slow part". Also reports
IPv6 health and whether full-size (1500-byte) packets pass.

Default services are below; add your own (a WebSDR, a bank...) on the
Diagnostics page. The list is kept per location (see netsettings.py).

Metrics (tagged service=<name>): service_up, service_total_ms, service_dns_ms,
service_connect_ms, service_tls_ms, service_ttfb_ms
Plus: ipv6_available, ipv6_ok, path_mtu_ok
"""
import logging
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor

import requests

import config
import netsettings
from network_id import get_network_id

influx_url = config.INFLUX_WRITE_URL
DEFAULT_SERVICES = [
    {"name": "Google", "url": "https://www.google.com/"},
    {"name": "YouTube", "url": "https://www.youtube.com/"},
    {"name": "Cloudflare", "url": "https://www.cloudflare.com/"},
    {"name": "Zoom", "url": "https://zoom.us/"},
    {"name": "Microsoft 365", "url": "https://outlook.office.com/"},
    {"name": "Apple", "url": "https://www.apple.com/"},
]
CURL_FORMAT = "%{time_namelookup} %{time_connect} %{time_appconnect} %{time_starttransfer} %{time_total} %{http_code}"


# ------------------------------------------------------------------ the list
def safe_name(name):
    """Tag-safe, unique-enough identifier for a service name."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name.strip())[:40].strip("_") or "service"


def validate_services(services):
    """Clean and validate a services list; raises ValueError on a bad entry."""
    clean = []
    for s in services:
        name, url = str(s.get("name", "")).strip()[:40], str(s.get("url", "")).strip()
        if not name or not re.match(r"^https?://[^\s/$.?#][^\s]*$", url):
            raise ValueError(f"'{name or url}': need a name and an http(s):// URL")
        clean.append({"name": name, "url": url})
    names = [safe_name(s["name"]) for s in clean]
    if len(set(names)) != len(names):
        raise ValueError("service names must be different from each other")
    if len(clean) > 40:
        raise ValueError("at most 40 services")
    return clean


def load_services(net_id=None):
    """The services watched at this location (the defaults until you customise them)."""
    saved = netsettings.get(net_id or get_network_id())["services"]
    if isinstance(saved, list) and saved:
        return [s for s in saved if s.get("name") and s.get("url")]
    return [dict(s) for s in DEFAULT_SERVICES]


def save_services(services, net_id=None):
    clean = validate_services(services)
    netsettings.update(net_id or get_network_id(), {"services": clean})
    return clean


# ------------------------------------------------------------------- probes
def parse_curl(text):
    """curl -w output -> timing breakdown in ms, or None if curl produced nothing usable."""
    parts = text.split()
    if len(parts) < 6:
        return None
    dns, connect, tls, ttfb, total = (float(x) * 1000 for x in parts[:5])
    code = int(parts[5])
    if code == 0:
        return None
    tcp = max(0.0, connect - dns)
    tls_ms = max(0.0, tls - connect) if tls > 0 else 0.0
    wait = max(0.0, ttfb - (tls if tls > 0 else connect))
    return {"dns": round(dns, 1), "connect": round(tcp, 1), "tls": round(tls_ms, 1), "ttfb": round(wait, 1),
            "total": round(total, 1), "code": code}


def check(service, timeout=10):
    try:
        out = subprocess.run(["curl", "-sS", "-o", "/dev/null", "-m", str(timeout), "-4", "-A", "Mozilla/5.0 (pi-network-monitor)",
                              "-w", CURL_FORMAT, service["url"]], capture_output=True, text=True, timeout=timeout + 5).stdout
        timing = parse_curl(out)
    except Exception:
        timing = None
    up = bool(timing) and timing["code"] < 500          # reachable; even a 403 means the service answered
    return {"name": service["name"], "up": up, "timing": timing}


def ipv6_status():
    """(available, working). Available = this network gives the Pi an IPv6 default route."""
    try:
        has_route = bool(subprocess.check_output(["ip", "-6", "route", "show", "default"], text=True).strip())
    except Exception:
        has_route = False
    if not has_route:
        return False, False
    r = subprocess.run(["curl", "-sS", "-6", "-o", "/dev/null", "-m", "6", "-w", "%{http_code}", "https://ipv6.google.com/"],
                       capture_output=True, text=True)
    return True, r.stdout.strip() not in ("", "000")


def mtu_ok():
    """True if a full 1500-byte packet (1472 payload) passes without fragmentation."""
    r = subprocess.run(["ping", "-c", "2", "-W", "2", "-M", "do", "-s", "1472", config.PING_TARGET],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return r.returncode == 0


def main():
    config.setup_logging("service_check")
    services = load_services()
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(check, services))
    nid = get_network_id()
    base = f"host={config.HOSTNAME},network_id={nid}"
    lines = []
    for r in results:
        tag = f"{base},service={safe_name(r['name'])}"
        lines.append(f"service_up,{tag} value={1 if r['up'] else 0}")
        t = r["timing"]
        if r["up"] and t:
            for key, metric in (("total", "total"), ("dns", "dns"), ("connect", "connect"), ("tls", "tls"), ("ttfb", "ttfb")):
                lines.append(f"service_{metric}_ms,{tag} value={t[key]}")
    avail, working = ipv6_status()
    lines.append(f"ipv6_available,{base} value={1 if avail else 0}")
    if avail:
        lines.append(f"ipv6_ok,{base} value={1 if working else 0}")
    mtu = mtu_ok()
    lines.append(f"path_mtu_ok,{base} value={1 if mtu else 0}")
    try:
        requests.post(influx_url, data="\n".join(lines), timeout=8)
    except Exception as e:
        logging.error("Failed to write service metrics: %s", e)
    for r in results:
        t = r["timing"] or {}
        print(f"{r['name']:<15} {'up  ' if r['up'] else 'DOWN'} total {t.get('total', '-')} ms (dns {t.get('dns', '-')}, tcp {t.get('connect', '-')}, tls {t.get('tls', '-')}, wait {t.get('ttfb', '-')})")
    print(f"IPv6: {'working' if working else 'broken' if avail else 'not provided by this network'} | full-size packets: {'ok' if mtu else 'BLOCKED (MTU problem)'}")


if __name__ == "__main__":
    main()
