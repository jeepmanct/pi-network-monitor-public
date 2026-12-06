#!/usr/bin/env python3
"""Compares DNS resolvers: your router, the system resolver and public ones
(1.1.1.1, 8.8.8.8, 9.9.9.9 by default; change DNS_RESOLVERS in netmon.conf).

For each resolver it measures
  dns_resolver_cached_ms    a repeat query (answered from the resolver's cache)
  dns_resolver_uncached_ms  a made-up name, forcing a real lookup upstream
  dns_resolver_up           1 if it answered at all, else 0
tagged with resolver=<name>. Slow or flaky DNS is often mistaken for a slow
internet connection, so this tells them apart.
"""
import logging
import random
import re
import string
import subprocess
from concurrent.futures import ThreadPoolExecutor

import requests

import config
from network_id import get_network_id

influx_url = config.INFLUX_WRITE_URL
WARM_NAME = "www.google.com"
UNCACHED_SUFFIX = "google.com"


def default_gateway():
    try:
        out = subprocess.check_output(["ip", "route", "show", "default"]).decode()
        return re.search(r"default via (\S+)", out).group(1)
    except Exception:
        return None


def system_resolver():
    try:
        with open("/etc/resolv.conf") as f:
            for line in f:
                m = re.match(r"\s*nameserver\s+(\d+\.\d+\.\d+\.\d+)", line)
                if m:
                    return m.group(1)
    except OSError:
        pass
    return None


def resolvers():
    """[(name, address)] from DNS_RESOLVERS; 'router' and 'system' are placeholders."""
    out = []
    for item in config.get("DNS_RESOLVERS", "router,system,1.1.1.1,8.8.8.8,9.9.9.9").split(","):
        item = item.strip()
        if not item:
            continue
        addr = default_gateway() if item == "router" else system_resolver() if item == "system" else item
        if addr and (item, addr) not in out:
            out.append((item, addr))
    return out


def query(server, name, timeout=2):
    """Milliseconds for one query, or None if the resolver didn't answer."""
    try:
        out = subprocess.run(
            ["dig", f"+time={timeout}", "+tries=1", "+noall", "+comments", "+stats", f"@{server}", name],
            capture_output=True, text=True, timeout=timeout + 3).stdout
    except Exception:
        return None
    status = re.search(r"status: (\w+)", out)
    took = re.search(r"Query time: (\d+) msec", out)
    if not status or not took or status.group(1) not in ("NOERROR", "NXDOMAIN"):
        return None
    return int(took.group(1))


def measure(item):
    name, addr = item
    query(addr, WARM_NAME)                       # make sure it's cached
    cached = query(addr, WARM_NAME)
    label = "nm-" + "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
    uncached = query(addr, f"{label}.{UNCACHED_SUFFIX}")
    return name, cached, uncached


def main():
    config.setup_logging("dns_check")
    nid = get_network_id()
    lines = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        for name, cached, uncached in pool.map(measure, resolvers()):
            tags = f"host={config.HOSTNAME},network_id={nid},resolver={name}"
            up = 1 if (cached is not None or uncached is not None) else 0
            lines.append(f"dns_resolver_up,{tags} value={up}")
            if cached is not None:
                lines.append(f"dns_resolver_cached_ms,{tags} value={cached}")
            if uncached is not None:
                lines.append(f"dns_resolver_uncached_ms,{tags} value={uncached}")
            print(f"{name:<8} cached={cached} ms  uncached={uncached} ms")
            logging.info("%s cached=%s uncached=%s", name, cached, uncached)
    if lines:
        try:
            requests.post(influx_url, data="\n".join(lines), timeout=5)
        except Exception as e:
            logging.error("Failed to write DNS metrics: %s", e)


if __name__ == "__main__":
    main()
