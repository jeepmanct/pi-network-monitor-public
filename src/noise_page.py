#!/usr/bin/env python3
"""Data for the Line Noise page (web/noise.html): what the tinySA heard, beside the drops, outages, sun and wind of the same time.

Levels are in dBm as measured at the antenna or loop. They say how noise changes in one spot, not how much of it is inside the cable.
"""
import bisect
import statistics
import time
from collections import Counter

import known_causes
import noise
import sun_page

STEPS = (60, 120, 300, 600, 900, 1800, 3600, 7200)
MOST_COLUMNS = 300
MAX_DAYS = 14
AROUND_S = 600                    # a mark compares this long before it with this long after it
MIN_MINUTES = 3                   # fewer minutes than this on either side say nothing
MIN_HOURS, MIN_DROPS = 4, 10      # less than this and the drops are not compared with the noise
TOO_STRONG = -25                  # dBm at the mixer above which the tinySA itself starts to make false signals


def columns(rows, kind, since, until):
    """The rows gathered into at most MOST_COLUMNS equal steps; steps with nothing recorded are left out."""
    least = 600 if kind == "wide" else 60
    step = next((s for s in STEPS if s >= least and (until - since) / s <= MOST_COLUMNS), STEPS[-1])
    groups = {}
    for r in rows:
        groups.setdefault(r["t"] // step * step, []).append(r)
    typ = [[sorted(v)[len(v) // 2] for v in zip(*(r["typ"] for r in g))] for g in groups.values()]
    top = [[max(v) for v in zip(*(r["max"] for r in g))] for g in groups.values()]
    return {"step": step, "t": list(groups), "typ": typ, "max": top, "bands_typ": [noise.band_levels(kind, v) for v in typ], "bands_max": [noise.band_levels(kind, v) for v in top]}


def compare_marks(marks, rows):
    """For each mark, each band's usual level in the minutes before and after it, up to the marks either side."""
    out, times = [], sorted(m["t"] for m in marks)
    by_minute = [(r["t"], r["b"], r["bm"]) for r in rows]
    for m in sorted(marks, key=lambda m: m["t"], reverse=True):
        i = bisect.bisect_left(times, m["t"])
        first = max(m["t"] - AROUND_S - 60, times[i - 1] if i else 0)
        j = bisect.bisect_right(times, m["t"])
        last = min(m["t"] + AROUND_S + 60, times[j] if j < len(times) else float("inf"))
        before = [r for r in by_minute if first <= r[0] and r[0] + 60 <= m["t"]]
        after = [r for r in by_minute if m["t"] < r[0] and r[0] + 60 <= last]             # the minute of the mark itself is left out
        enough = min(len(before), len(after)) >= MIN_MINUTES
        mid = lambda side, k: [round(statistics.median(v), 1) for v in zip(*(r[k] for r in side))] if enough else None
        out.append({**m, "minutes": [len(before), len(after)], "before": mid(before, 1), "after": mid(after, 1), "before_max": mid(before, 2), "after_max": mid(after, 2)})
    return out


def against_drops(rows, drops, known=()):
    """Drops per hour in the noisiest quarter of the minutes of each band and in the rest. None while there is too little."""
    kept = [r for r in rows if not known_causes.match(list(known), r["t"], r["t"] + 60)]
    count = Counter(int(t // 60) * 60 for t in drops)
    total = sum(count[r["t"]] for r in kept)
    out = {"hours": round(len(kept) / 60, 1), "drops": total, "bands": None}
    if len(kept) < MIN_HOURS * 60 or total < MIN_DROPS:
        return out
    out["bands"] = []
    levels = [r["bm"] for r in kept]
    for b in range(len(noise.BANDS["low"])):
        order = sorted(range(len(kept)), key=lambda i: levels[i][b])
        cut = len(kept) * 3 // 4
        rate = lambda some: round(sum(count[kept[i]["t"]] for i in some) * 60 / len(some), 1)
        out["bands"].append({"noisy": rate(order[cut:]), "rest": rate(order[:cut]), "from_dbm": levels[order[cut]][b]})
    return out


def report(net_id, network_filter, days, query, kind="low", setup=None, now=None):
    now = int(now or time.time())
    since = now - int(min(days, MAX_DAYS) * 86400)
    known_setups = {s["id"]: s for s in (noise.FIRST, *noise.setups())}
    current = noise.setups()[-1]
    chosen = known_setups.get(setup, current)
    every = noise.load(since, now, kind)
    rows = [r for r in every if r["s"] == chosen["id"]]
    minutes = rows if kind == "low" else noise.load(since, now, "low", chosen["id"])
    counts = Counter(r["s"] for r in every)
    weather, outages, drops, _, known = sun_page.fetch(net_id, network_filter, since, now, query)
    state = noise.read("status.json", None)
    if state and now - state["t"] > 180:
        state = {**state, "state": "stopped"}
    latest = noise.read("latest.json", None)
    if latest and (latest["s"] != chosen["id"] or now - latest["t"] > 600):
        latest = None
    r = noise.RANGES[kind]
    strongest = max((max(x["max"]) for x in rows[-10:]), default=None)
    first, last = (rows[0]["t"], rows[-1]["t"] + 60) if rows else (since, now)
    in_view = [m for m in noise.marks() if first <= m["t"] <= max(last, now if chosen["id"] == current["id"] else last)]
    return {"from": since, "to": now, "status": state, "range": kind, "start": r["start"], "stop": r["stop"], "slices": r["slices"],
            "bands": noise.BANDS[kind], "setup": chosen, "current": current["id"],
            "setups": [{**s, "minutes": counts[i]} for i, s in known_setups.items() if counts[i] or i == current["id"]],
            "attenuations": noise.ATTENUATIONS, "columns": columns(rows, kind, since, now), "latest": latest,
            "too_strong": strongest is not None and strongest - chosen["attenuation"] + (20 if chosen["lna"] else 0) > TOO_STRONG, "strongest": strongest,
            "marks": compare_marks(in_view, minutes), "mark_bands": noise.BANDS["low"], "against_drops": against_drops(minutes, drops, known),
            "drops": [int(t) for t in drops], "outages": [int(t) for t in outages], "known": [{"start": int(p["start"]), "end": int(p["end"])} for p in known],
            "weather": [[w["time"], w.get("solar_wm2"), w.get("wind_kmh"), w.get("gust_kmh")] for w in sorted(weather, key=lambda w: w["time"])]}
