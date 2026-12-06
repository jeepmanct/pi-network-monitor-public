#!/usr/bin/env python3
"""The "Live status" part of a shared link: is the internet up now, and the last 24 hours.

Built here from a handful of readings, and listed field by field, so nothing else can ride along: no addresses, device
names, location or diagnosis text, only the short cause label. The result goes through share.py's scrub and guard too.
A reading older than STALE_S is never presented as the present state.
"""
import time

import requests

import config
import outage_charts
import outage_diag
import outage_summary
import share
from network_id import get_network_id

STALE_S = 600            # the check runs every minute
DAY = 86400
STEP = 900               # one block of the 24-hour strip
CHARTS = (("latency", "Latency, last 24 hours", "Average round-trip time to the internet. Red marks are outages.", " ms", "ping_latency_ms", 300),
          ("loss", "Packet loss, last 24 hours", "Share of test packets that never came back.", " %", "packet_loss_percent", 300),
          ("download", "Download speed, last 24 hours", "Speed tests run from the monitor.", " Mbps", "speedtest_download_mbps", 3600))


def _latest(measurement, net_id, extra=""):
    """(time, value) of the newest reading, or None. Raises if the database cannot be asked."""
    q = f"SELECT last(value) FROM {measurement} WHERE time <= now(){outage_summary._scope(net_id)}{extra}"
    r = requests.get(config.INFLUX_QUERY_URL, params={"db": config.INFLUX_DB, "q": q, "epoch": "s"}, timeout=10)
    r.raise_for_status()
    try:
        t, v = r.json()["results"][0]["series"][0]["values"][0]
    except (KeyError, IndexError):
        return None
    return t, v


def _strip(net_id, now):
    """96 quarter hours, oldest first: "down" (a check failed), "loss" (over 2%), "up", or "none" (nothing recorded)."""
    start = (int(now) // STEP - DAY // STEP + 1) * STEP
    worst = outage_summary._series("network_up", "min", start, now, STEP, net_id)
    loss = outage_summary._series("packet_loss_percent", "mean", start, now, STEP, net_id)
    state = lambda t: "none" if t not in worst else "down" if worst[t] < 1 else "loss" if loss.get(t, 0) > 2 else "up"
    return [state(start + i * STEP) for i in range(DAY // STEP)]


def build(net_id, now=None):
    now = now or time.time()
    up = _latest("network_up", net_id)
    fresh = up is not None and now - up[0] <= STALE_S
    out = {"generated": int(now), "last_reading": int(up[0]) if up else None, "up": bool(up[1] >= 1) if fresh else None,
           "latency_ms": None, "down_since": None, "cause": None}
    if out["up"]:
        latency = _latest("ping_latency_ms", net_id)
        if latency and now - latency[0] <= STALE_S:
            out["latency_ms"] = round(latency[1], 1)
    elif out["up"] is False:
        last_good = _latest("network_up", net_id, " AND value >= 1")
        out["down_since"] = int(last_good[0]) if last_good else None
        if not net_id or net_id == get_network_id():          # the diagnosis is about where the Pi is now
            out["cause"] = (outage_diag.current() or {}).get("label")
    outages = outage_summary.load_outages(1, net_id, now)
    out["outages_24h"] = len(outages)
    out["down_seconds_24h"] = round(sum(max(0, min(o["_end"], now) - max(o["_start"], now - DAY)) for o in outages))
    out["strip"] = _strip(net_id, now)
    marks = [o["_start"] for o in outages]
    specs = [outage_charts._line(cid, title, note, unit, outage_summary._series(measurement, "mean", now - DAY, now, bucket, net_id),
                                 now - DAY, now, marks if cid == "latency" else [], bucket)
             for cid, title, note, unit, measurement, bucket in CHARTS]
    out["charts"] = outage_charts.with_svg([s for s in specs if s])
    return share.guard(share._scrub_deep(out))
