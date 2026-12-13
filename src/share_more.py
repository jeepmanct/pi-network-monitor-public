#!/usr/bin/env python3
"""The "drops, speeds and graphs" page a shared link may open, if its owner switched that on for that link.

Built here from numbers only and listed field by field, so nothing else can ride along: no addresses, device or server
names, location, router lines or settings. The result goes through share.py's guard too. Read-only by construction.
"""
import time
from datetime import datetime

import requests

import blipmon
import config
import outage_summary
import share
import netsetup

LONGEST = 25
GRAPHS = (("download", "speedtest_download_mbps"), ("upload", "speedtest_upload_mbps"), ("latency", "ping_latency_ms"),
          ("loss", "packet_loss_percent"), ("jitter", "ping_jitter_ms"))
WHERE = {"gateway": "Home router also stopped answering", "isp": "Provider's first hop also stopped answering",
         "beyond": "Beyond the provider's first hop", "upstream": "Beyond the home router"}


def where_text(w):
    if not w.at_modem and w.setup != "mixed":
        return WHERE
    return dict(WHERE, gateway=f"{w.Gw} also stopped answering", upstream=f"Beyond the {w.gw}")


def _query(q):
    r = requests.get(config.INFLUX_QUERY_URL, params={"db": config.INFLUX_DB, "q": q, "epoch": "s"}, timeout=15)
    r.raise_for_status()
    result = r.json()["results"][0]
    if "error" in result:
        raise share.ShareError("the database refused a query")
    series = result.get("series")
    return series[0]["values"] if series else []


def drops(net_id, since):
    found = [b for b in blipmon.load_blips(net_id, since) if b.get("target") == "internet" and blipmon.trusted(b)]
    daily = {}
    for b in found:
        d = daily.setdefault(datetime.fromtimestamp(b["t"]).strftime("%Y-%m-%d"), {"count": 0, "seconds": 0})
        d["count"] += 1
        d["seconds"] += b["seconds"]
    return {"count": len(found), "total_seconds": sum(b["seconds"] for b in found),
            "estimated": sum(1 for b in found if b.get("seconds_estimated")),
            "daily": [{"date": k, **daily[k]} for k in sorted(daily)],
            "longest": [{"t": b["t"], "seconds": b["seconds"], "where": where_text(netsetup.words(net_id, b["t"])).get(b.get("where"), "Not determined"),
                         "estimated": bool(b.get("seconds_estimated"))} for b in sorted(found, key=lambda b: -b["seconds"])[:LONGEST]]}


def build(net_id, days, query=_query, now=None, hours=None):
    now = now or time.time()
    since = now - (hours * 3600 if hours else days * 86400)
    # about 240 points however long the range; an hour view goes down to single minutes
    step = max(1, int(hours * 60 / 240)) if hours else max(15, int(days * 1440 / 240))
    graphs = {}
    for key, measurement in GRAPHS:
        rows = query(f"SELECT mean(value) FROM {measurement} WHERE time >= {int(since)}s AND time <= {int(now)}s"
                     f"{outage_summary._scope(net_id)} GROUP BY time({step}m) fill(none)")
        graphs[key] = [[int(t), round(float(v), 2)] for t, v in rows if v is not None]
    return share.guard({**({"hours": hours} if hours else {}), "days": days, "generated": int(now), "from": int(since), "step_s": step * 60,
                        "drops": drops(net_id, since), "graphs": graphs})
