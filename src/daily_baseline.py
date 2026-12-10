#!/usr/bin/env python3
"""Fixed-time wired baseline: once a day, at the same quiet hour, ping the same targets over the wired interface and log loss and
latency. Because the conditions never change (same time, same cable, same targets, nothing else asked of the line), days can be
compared fairly and a connection that is bad even at 3 a.m. cannot be blamed on the household's own use.

Small on purpose: BASELINE_PINGS pings per target (default 100 at 0.2 s, about 20 seconds in all, a few kilobytes).
Metrics: wired_baseline_loss_percent{target}, wired_baseline_rtt_ms{target}, wired_baseline_jitter_ms{target}.
Log: data/baseline_log.json (read by the evidence report).
"""
import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor

import requests

import config
import hop_loss
import outage_diag
import pingutil
from network_id import as_ids, get_network_id

LOG_FILE = config.DATA_DIR / "baseline_log.json"
LOG_MAX = 800
PINGS = max(10, config.get_int("BASELINE_PINGS", 100))


def targets(gateway):
    """name -> address: the modem (default gateway) and the independent destinations."""
    t = {"modem": gateway} if gateway else {}
    for d in hop_loss.destinations()[:3]:
        t[d] = d
    return t


def measure(count=PINGS, iface=None, gateway=None, ping=None):
    ping = ping or pingutil.run_ping
    gateway = gateway or outage_diag.default_gateway()
    iface = iface or config.NET_IFACE
    tg = targets(gateway)

    def one(item):
        name, ip = item
        try:
            r = ping(ip, count=count, interval=0.2, iface=iface)
        except Exception as e:
            logging.warning("baseline ping %s failed: %s", name, e)
            r = {"loss": 100.0, "avg": None, "jitter": None}
        return {"target": name, "ip": ip, **r}

    with ThreadPoolExecutor(max_workers=len(tg) or 1) as pool:
        return list(pool.map(one, tg.items()))


def load(net_id=None, since=0):
    try:
        with open(LOG_FILE) as f:
            log = json.load(f)
    except (OSError, ValueError):
        return []
    return [r for r in log if r["t"] >= since and (net_id is None or r.get("network_id") in (None, *as_ids(net_id)))]


def summary(entries):
    """For the report: runs, average loss over all runs, worst run, and average latency, over the baseline log entries given."""
    if not entries:
        return None
    losses = [max(r["loss"] for r in e["results"]) for e in entries if e.get("results")]
    rtts = [r["avg"] for e in entries for r in e.get("results", []) if r["avg"] is not None]
    worst = max(entries, key=lambda e: max((r["loss"] for r in e.get("results", [])), default=0))
    return {"runs": len(entries), "avg_loss": round(sum(losses) / len(losses), 2) if losses else None,
            "clean_runs": sum(1 for x in losses if x == 0), "worst_t": worst["t"], "worst_loss": max(losses) if losses else None,
            "avg_rtt": round(sum(rtts) / len(rtts), 1) if rtts else None, "iface": entries[-1].get("iface")}


def main():
    config.setup_logging("daily_baseline")
    nid = get_network_id()
    carrier = outage_diag.has_carrier()
    results = measure()
    base = f"host={config.HOSTNAME},network_id={nid}"
    lines = []
    for r in results:
        lines.append(f"wired_baseline_loss_percent,{base},target={r['target']} value={r['loss']}")
        if r["avg"] is not None:
            lines.append(f"wired_baseline_rtt_ms,{base},target={r['target']} value={r['avg']}")
        if r["jitter"] is not None:
            lines.append(f"wired_baseline_jitter_ms,{base},target={r['target']} value={r['jitter']}")
    try:
        requests.post(config.INFLUX_WRITE_URL, data="\n".join(lines), timeout=5)
    except Exception as e:
        logging.error("Failed to write baseline metrics: %s", e)
    log = load()
    log.append({"t": time.time(), "network_id": nid, "iface": config.NET_IFACE, "carrier": carrier, "pings": PINGS, "results": results})
    tmp = f"{LOG_FILE}.tmp"
    with open(tmp, "w") as f:
        json.dump(log[-LOG_MAX:], f)
    os.replace(tmp, LOG_FILE)
    for r in results:
        print(f"  {r['target']:<16} loss {r['loss']}%  avg {r['avg']} ms  jitter {r['jitter']} ms")


if __name__ == "__main__":
    main()
