#!/usr/bin/env python3
"""Learns what "normal" looks like for this connection, hour by hour, and
flags readings that are unusual FOR THAT TIME - something a fixed limit can't
do. 120 ms is fine at 8 PM when it's usually 110, and a disaster at 4 AM
when it's usually 12.

For each metric it takes the last 4 weeks of hourly averages (leaving out the
most recent 3 hours so a current problem can't pollute its own baseline),
groups them by weekday/weekend + hour of day, and keeps the median and spread
of each group. A reading is anomalous only if it is both far from the median
in relative terms (ratio) and several robust standard deviations away, and
exceeds a minimum absolute change.

Needs about a week of data before it says anything; until then it reports
"learning". Baselines are cached in data/state/baseline.json and refreshed
every few hours.
"""
import json
import os
import statistics
import time
from datetime import datetime, timezone

import config

CACHE = config.state_file("baseline.json")
REFRESH_SECONDS = 3 * 3600
LOOKBACK_DAYS = 28
HOLDOUT_HOURS = 3
MIN_SAMPLES = 5          # hourly samples needed in a bucket (about 5 days of that hour)
Z_GATE = 3.5


def bucket_key(dt, split_weekend=True):
    return f"{'we' if dt.weekday() >= 5 else 'wd'}-{dt.hour}" if split_weekend else f"all-{dt.hour}"


def build(rows):
    """rows: [{"time": epoch seconds or ISO text, "v": value}] hourly means -> {bucket: {"median","sigma","n"}} (both bucket
    schemes). The alert checks query InfluxDB for epoch seconds; a query without that option returns text."""
    groups = {}
    for r in rows:
        if r.get("v") is None:
            continue
        t = r["time"]
        dt = datetime.fromisoformat(t.replace("Z", "+00:00")) if isinstance(t, str) else datetime.fromtimestamp(t, timezone.utc)
        dt = dt.astimezone()
        for split in (True, False):
            groups.setdefault(bucket_key(dt, split), []).append(r["v"])
    out = {}
    for key, vals in groups.items():
        if len(vals) < MIN_SAMPLES:
            continue
        med = statistics.median(vals)
        mad = statistics.median(abs(v - med) for v in vals)
        out[key] = {"median": med, "sigma": max(1.4826 * mad, 0.1 * abs(med), 1e-6), "n": len(vals)}
    return out


def lookup(buckets, dt):
    """Most specific bucket with enough data: weekday/weekend + hour, else any-day hour."""
    return buckets.get(bucket_key(dt, True)) or buckets.get(bucket_key(dt, False))


def judge(current, bucket, direction, ratio_threshold, min_delta):
    """-> (ratio, anomalous). ratio > 1 always means 'worse than usual'."""
    med, sigma = bucket["median"], bucket["sigma"]
    if direction == "high":
        ratio = current / med if med > 0 else 1.0
        z, delta = (current - med) / sigma, current - med
    else:
        ratio = med / current if current > 0 else float("inf")
        z, delta = (med - current) / sigma, med - current
    anomalous = ratio >= ratio_threshold and z >= Z_GATE and delta >= min_delta
    return round(ratio, 2), anomalous


def _load():
    try:
        with open(CACHE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def baseline_for(measurement, net_id, query, now=None, tags=None):
    now = now or time.time()
    cache = _load()
    key = f"{measurement}|{net_id}|{json.dumps(tags or {}, sort_keys=True)}"
    entry = cache.get(key)
    if entry and now - entry["computed"] < REFRESH_SECONDS:
        return entry["buckets"]
    where = [f"time > now() - {LOOKBACK_DAYS}d", f"time < now() - {HOLDOUT_HOURS}h", f"(network_id = '{net_id}' OR network_id = '')"]
    for k, v in (tags or {}).items():
        where.append(f"\"{k}\" = '{v}'")
    rows = query(f'SELECT mean("value") AS v FROM "{measurement}" WHERE {" AND ".join(where)} GROUP BY time(1h) fill(none)')
    buckets = build(rows)
    cache[key] = {"computed": now, "buckets": buckets}
    tmp = CACHE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cache, f)
    os.replace(tmp, CACHE)
    return buckets


def evaluate(rule, net_id, query, current, now=None):
    """Judge `current` for a baseline rule. Returns (ratio|None, info dict). None = still learning."""
    when = datetime.fromtimestamp(now or time.time()).astimezone()
    buckets = baseline_for(rule["measurement"], net_id, query, now, rule.get("tags"))
    b = lookup(buckets, when)
    if not b or current is None:
        return None, {}
    ratio, bad = judge(current, b, rule.get("direction", "high"), rule["threshold"], rule.get("min_delta", 0))
    unit = rule.get("unit_value", "")
    fmt = lambda v: f"{v:.0f} {unit}".strip() if abs(v) >= 10 else f"{v:.1f} {unit}".strip()
    info = {"current": fmt(current), "typical": fmt(b["median"])}
    # report 1.0 ("normal") unless every gate passes, so the threshold alone decides the alert
    return (ratio if bad else min(ratio, 1.0)), info
