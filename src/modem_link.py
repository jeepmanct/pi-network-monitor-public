#!/usr/bin/env python3
"""Reachability of the cable modem itself, pinged every minute (independent of any
login, unlike modem_stats.py's signal-level page).

The point: when the internet drops but this Pi can still ping the modem's LAN
address (e.g. 192.168.100.1) throughout, the break is beyond the modem - the
line or the provider. If the modem goes unreachable too, the problem is
between here and the modem instead (the router, the cabling between router
and modem, or the modem itself), not the provider's line. Comparing this
against the internet and router reachability on the Graphs page shows which
one it was for a given drop, even an intermittent one the provider's own test
doesn't catch.

Metrics: modem_reachable (0/1), modem_ping_ms, modem_ping_loss_percent.
"""
import logging

import requests

import config
import modem_stats
import pingutil
from network_id import get_network_id

influx_url = config.INFLUX_WRITE_URL
PING_SAMPLES = 10
DROP_SAMPLES = 3          # during a drop: fewer, so the check stays quick


def lines(ip, result, base):
    """InfluxDB line-protocol rows for one ping result ({"loss", "avg", "jitter"})."""
    out = [f"modem_reachable,{base} value={0 if result['loss'] >= 100 else 1}",
           f"modem_ping_loss_percent,{base} value={result['loss']}"]
    if result["avg"] is not None:
        out.append(f"modem_ping_ms,{base} value={result['avg']}")
    return out


def probe(count=PING_SAMPLES, nid=None):
    """Ping the modem once, write the metrics, and return (ip, result).

    The minute timer calls this with the full sample count. netcheck also calls it with a
    shorter one on every failed check, so a short drop has a modem reading from inside it
    (the timer alone can land just before and just after a 50-second drop)."""
    nid = nid or get_network_id()
    ip = modem_stats.modem_host(nid)
    try:
        result = pingutil.run_ping(ip, count=count, interval=0.2)
    except Exception as e:
        logging.error("Modem ping failed: %s", e)
        result = {"loss": 100.0, "avg": None, "jitter": None}
    base = f"host={config.HOSTNAME},network_id={nid}"
    try:
        requests.post(influx_url, data="\n".join(lines(ip, result, base)), timeout=5)
    except Exception as e:
        logging.error("Failed to write modem link metrics: %s", e)
    return ip, result


def main():
    config.setup_logging("modem_link")
    ip, result = probe()
    print(f"modem {ip}: loss={result['loss']}% avg={result['avg']} ms")


if __name__ == "__main__":
    main()
