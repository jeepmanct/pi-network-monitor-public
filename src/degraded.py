#!/usr/bin/env python3
"""Why a stretch of the dashboard's connectivity bar is "degraded": connected, but working poorly. Pure logic (no I/O)."""
from datetime import datetime

import baseline

LOSS_PCT = 2.0            # average packet loss above this
LATENCY_MS = 150          # average latency above this, whatever is normal
JITTER_MS = 30            # defaults, replaced by the limits set for the matching alerts
MOS_MIN = 3.6
USUAL_RATIO, USUAL_DELTA_MS = 2.0, 20       # latency this many times the usual for the hour, and at least this much above it
DNS_MIN = 0.5             # share of the system resolver's lookups answered, at or below this
SITES_MIN = 0.75          # share of website checks that succeeded; one site of several being down stays above it
BURST_DROPS, BURST_WINDOW_S = 5, 600        # this many confirmed short drops within this long


def burst_times(starts):
    """The start times that belong to a cluster of BURST_DROPS or more drops within BURST_WINDOW_S."""
    starts, found = sorted(starts), set()
    for i in range(len(starts) - BURST_DROPS + 1):
        group = starts[i:i + BURST_DROPS]
        if group[-1] - group[0] <= BURST_WINDOW_S:
            found.update(group)
    return sorted(found)


def reasons(bucket, usual=None, jitter_ms=JITTER_MS, mos_min=MOS_MIN):
    """Plain-language reasons one bucket counts as degraded; empty when it does not. `bucket` holds averages (any may be
    missing): loss, lat, jitter, mos, dns, sites, and burst (True if a cluster of short drops started in it).
    `usual` is baseline.build() output for latency."""
    get, out = bucket.get, []
    if (get("loss") or 0) > LOSS_PCT:
        out.append("packet loss")
    lat = get("lat")
    if (lat or 0) > LATENCY_MS:
        out.append("high latency")
    elif lat and usual:
        normal = baseline.lookup(usual, datetime.fromisoformat(bucket["t"].replace("Z", "+00:00")).astimezone())
        if normal and baseline.judge(lat, normal, "high", USUAL_RATIO, USUAL_DELTA_MS)[1]:
            out.append("latency far above usual")
    if (get("jitter") or 0) > jitter_ms:
        out.append("jitter")
    if get("mos") is not None and get("mos") < mos_min:
        out.append("poor call quality")
    if get("burst"):
        out.append("repeated short drops")
    if get("dns") is not None and get("dns") <= DNS_MIN:
        out.append("DNS lookups failing")
    if get("sites") is not None and get("sites") < SITES_MIN:
        out.append("websites failing")
    return out
