#!/usr/bin/env python3
"""Data for the Sun and Drops page (web/sun.html): short drops, outages and packet loss set against sunlight and cloud.

Same rules as the Graphs page and the case file (sun_drops.py): quarter hours with a weather reading, rates per hour of each
condition, periods with a known cause left out. Packet loss is the average of the 5-minute checks and includes those made
during an outage (100%).
"""
import random
import time
from collections import defaultdict
from datetime import datetime

import blipmon
import known_causes
import sun_drops

SLOT = sun_drops.SLOT
MEASURES = ("drops", "outages", "loss")
CLOUD = ((20, "Clear (20% or less)"), (50, "Partly cloudy (to 50%)"), (80, "Mostly cloudy (to 80%)"), (float("inf"), "Overcast (over 80%)"))
MIN_DAYS = 7                      # fewer days than this cannot say how far the ratio might be off
RESAMPLES = 400


def _figures(rows):
    """Rates over some quarter hours. Loss is None when it was not measured in any of them."""
    hours = len(rows) * SLOT / 3600
    loss = [r["loss"] for r in rows if r["loss"] is not None]
    return {"hours": round(hours, 1), "little_data": hours < sun_drops.MIN_HOURS,
            "drops": round(sum(r["drops"] for r in rows) / hours, 1) if rows else None,
            "outages": round(sum(r["outages"] for r in rows) / hours, 2) if rows else None,
            "loss": round(sum(loss) / len(loss), 1) if loss else None}


def _bands(rows, key, bands):
    out, low = [], float("-inf")
    for high, label in bands:
        # sunlight bands start at their lower figure, cloud bands end at their upper one, as their labels say
        inside = (lambda v: low <= v < high) if key == "solar" else (lambda v: low < v <= high)
        out.append({"label": label, **_figures([r for r in rows if r[key] is not None and inside(r[key])])})
        low = high
    return out


def compare(rows, key):
    """How many times as high `key` was with the sun out as without, at the same hours of the day, and the range that 95% of
    redraws of the days fall in (whole days are redrawn, since faults come in runs). None for what cannot be worked out."""
    days = defaultdict(lambda: defaultdict(lambda: [0, 0, 0, 0]))        # day -> hour -> sun total, sun n, other total, other n
    for r in rows:
        if r["state"] != "night" and r[key] is not None:
            t = datetime.fromtimestamp(r["t"])
            cell, i = days[t.date()][t.hour], 0 if r["state"] == "sun out" else 2
            cell[i] += r[key]
            cell[i + 1] += 1

    def ratio(chosen):
        hours = defaultdict(lambda: [0, 0, 0, 0])
        for d in chosen:
            for h, cell in d.items():
                hours[h] = [a + b for a, b in zip(hours[h], cell)]
        sun = sum(a * m / (n + m) for a, n, _, m in hours.values())
        other = sum(b * n / (n + m) for _, n, b, m in hours.values())
        return sun / other if other else None

    whole, every = ratio(days.values()), list(days.values())
    out = {"times": round(whole, 1) if whole is not None else None, "low": None, "high": None}
    if whole is not None and len(every) >= MIN_DAYS:
        rng = random.Random(1)                                           # same data, same answer
        found = sorted(x for x in (ratio(rng.choices(every, k=len(every))) for _ in range(RESAMPLES)) if x is not None)
        if len(found) >= RESAMPLES * 0.9:
            out["low"], out["high"] = round(found[int(len(found) * 0.025)], 1), round(found[int(len(found) * 0.975) - 1], 1)
    return out


def build(weather, outage_starts, drop_starts, loss, known=()):
    """weather: rows with "time" and the logged fields; loss: [(time, percent)]."""
    rows = sun_drops.slots(sun_drops.readings(weather), outage_starts, drop_starts, known)
    cloud, lost = {}, defaultdict(list)
    for r in sorted(weather, key=lambda r: r["time"]):
        if r.get("cloud_pct") is not None:
            cloud.setdefault(int(r["time"] // SLOT) * SLOT, r["cloud_pct"])
    for t, v in loss:
        lost[int(t // SLOT) * SLOT].append(v)
    for r in rows:
        got = lost.get(r["t"])
        r["cloud"], r["loss"] = cloud.get(r["t"]), round(sum(got) / len(got), 1) if got else None
    day, night = ([r for r in rows if (r["state"] == "night") == dark] for dark in (False, True))
    of = lambda state, some=rows: [r for r in some if r["state"] == state]
    hours = defaultdict(list)
    for r in day:
        hours[datetime.fromtimestamp(r["t"]).hour].append(r)
    return {"conditions": {"sun": _figures(of("sun out")), "other": _figures(of("no direct sun")), "night": _figures(night)},
            "same_hours": {m: compare(rows, m) for m in MEASURES},
            "by_sun": _bands(day, "solar", sun_drops.BANDS),
            "by_cloud": {"day": _bands(day, "cloud", CLOUD), "night": _bands(night, "cloud", CLOUD)},
            "by_hour": [{"hour": h, "sun": _figures(of("sun out", g)), "other": _figures(of("no direct sun", g))} for h, g in sorted(hours.items())],
            "slots": {k: [r[k] for r in rows] for k in ("t", "solar", "cloud", "drops", "outages", "loss")}
            | {"state": [{"sun out": "sun", "no direct sun": "other"}.get(r["state"], "night") for r in rows]}}


def report(net_id, network_filter, days, query, now=None):
    """query: runs InfluxQL and returns rows with "time" in epoch seconds."""
    now = int(now or time.time())
    since = now - int(days * 86400)
    where = f"time > {since}s AND time <= {now}s AND {network_filter}"
    weather = query(f"SELECT {sun_drops.FIELDS}, cloud_pct FROM weather WHERE {where}")
    outages = [r["time"] - r["value"] for r in query(f"SELECT value FROM network_outage_duration WHERE {where}") if r.get("value") is not None]
    loss = [(r["time"], r["value"]) for r in query(f"SELECT value FROM packet_loss_percent WHERE {where}") if r.get("value") is not None]
    drops = [b["t"] for b in sun_drops.internet_drops(blipmon.load_blips(net_id, since), now)]
    known = known_causes.load(since, now)
    return {"from": since, "to": now, "known": [{"start": int(p["start"]), "end": int(p["end"])} for p in known],
            **build(weather, outages, drops, loss, known)}
