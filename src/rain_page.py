#!/usr/bin/env python3
"""Data for the Rain and Wind page (web/rain.html): short drops, outages and packet loss set against rain and wind.

Same quarter hours and rules as the Sun and Drops page (sun_page.py), with two differences, both so that rain and wind are not credited
with something else. Time with the sun out is kept apart, because drops follow the sun too and it seldom rains then. Long unbroken
runs of outages are left out of the figures, because each is one lasting fault that would count dozens of times for the weather it
happened in; the comparison with them in is given as well, and they stay on the maps.

"Rain" is at least WET_MM in the hour up to the end of the quarter hour, "windy" a steady wind of WINDY_KMH or more. Rain is in mm
(snow as melted), wind and gusts in km/h: weather-model estimates for the area.
"""
import time
from collections import defaultdict
from datetime import datetime

import netsetup
import sun_page
from sun_case import long_runs

SLOT = sun_page.SLOT
MEASURES = sun_page.MEASURES
WET_MM = 0.1
WINDY_KMH = 24                    # 15 mph
MPH = 1.609344
KINDS = ("both", "rain", "wind", "neither")
RAIN = ((WET_MM, "No rain"), (0.5, "Trace (under 0.02 in an hour)"), (2.5, "Light (0.02 to 0.1 in an hour)"), (float("inf"), "Heavier (0.1 in an hour or more)"))
WIND = ((5, "Under 5 mph"), (10, "5 to 10 mph"), (15, "10 to 15 mph"), (20, "15 to 20 mph"), (float("inf"), "20 mph or more"))
GUST = ((15, "Under 15 mph"), (25, "15 to 25 mph"), (35, "25 to 35 mph"), (float("inf"), "35 mph or more"))
AFTER = ((1, "Raining, or within the hour"), (3, "1 to 3 hours after"), (6, "3 to 6 hours after"), (12, "6 to 12 hours after"), (float("inf"), "Over 12 hours after"))
DAY_MM, DAY_KMH = 2.5, 32         # a wet day has 0.1 in of rain, a windy one a steady wind of 20 mph at some time


def mark(rows):
    """Add to each row: hour_mm (rain in the hour up to its end), dry_h (hours since it last rained), and kind: "sun", one of KINDS,
    or None when rain or wind was not recorded."""
    fell = {r["t"]: r["rain"] for r in rows if r["rain"] is not None}
    last = None
    for r in rows:
        r["hour_mm"] = r["dry_h"] = r["kind"] = None
        if r["rain"] is not None:
            r["hour_mm"] = round(sum(fell.get(r["t"] - i * SLOT, 0) for i in range(4)), 2)
            if r["rain"] >= WET_MM:
                last = r["t"]
            if last is not None:
                r["dry_h"] = (r["t"] - last) / 3600
            elif r["t"] - rows[0]["t"] >= AFTER[-2][0] * 3600:
                r["dry_h"] = AFTER[-2][0]                       # no rain since the readings began, long enough ago
        if r["state"] == "sun out":
            r["kind"] = "sun"
        elif r["hour_mm"] is not None and r["wind"] is not None:
            wet, windy = r["hour_mm"] >= WET_MM, r["wind"] >= WINDY_KMH
            r["kind"] = "both" if wet and windy else "rain" if wet else "wind" if windy else "neither"
    return rows


def figures(rows):
    return {**sun_page._figures(rows), "days": len({datetime.fromtimestamp(r["t"]).date() for r in rows})}


def bands(rows, key, steps, unit=1):
    out, low = [], float("-inf")
    for high, label in steps:
        out.append({"label": label, **figures([r for r in rows if r[key] is not None and low <= r[key] / unit < high])})
        low = high
    return out


def against_neither(rows, kind):
    """sun_page.compare for each measure: `kind` against dry, calm time at the same hours of the day."""
    return {m: sun_page.compare(rows, m, lambda r: r["kind"] == kind, lambda r: r["kind"] in (kind, "neither")) for m in MEASURES}


def notable_days(rows):
    """The wet or windy days, newest first. Faults with the sun out are counted apart."""
    days = defaultdict(list)
    for r in rows:
        days[datetime.fromtimestamp(r["t"]).date()].append(r)
    out = []
    for day, g in sorted(days.items(), reverse=True):
        rain, top = sum(r["rain"] or 0 for r in g), lambda k: max((r[k] for r in g if r[k] is not None), default=None)
        if rain < DAY_MM and (top("wind") or 0) < DAY_KMH:
            continue
        count = lambda key, sun: sum(r[key] for r in g if (r["kind"] == "sun") == sun)
        out.append({"date": f"{day:%Y-%m-%d}", "rain_mm": round(rain, 1), "wind_kmh": top("wind"), "gust_kmh": top("gust"),
                    "sun_out_hours": sum(r["kind"] == "sun" for r in g) * SLOT / 3600, "hours": len(g) * SLOT / 3600, "rain_and_wind_hours": sum(r["kind"] == "both" and not r["run"] for r in g) * SLOT / 3600, "in_long_run": any(r["run"] for r in g),
                    **{f"{k}{name}": count(k, sun) for k in ("drops", "outages") for name, sun in (("", False), ("_in_sun", True))}})
    return out


def build(weather, outage_starts, drop_starts, loss, known=()):
    """As sun_page.build. "slots" holds every quarter hour, the long runs too ("run"); the figures leave the runs out."""
    runs = long_runs(outage_starts)
    every = mark(sun_page.quarter_hours(weather, outage_starts, drop_starts, loss, known))
    for r in every:
        r["run"] = any(a < r["t"] + SLOT and b >= r["t"] for a, b in runs)
    rows = [r for r in every if not r["run"]]
    shade = [r for r in rows if r["kind"] not in ("sun", None)]
    return {"conditions": {k: figures([r for r in rows if r["kind"] == k]) for k in (*KINDS, "sun")},
            "same_hours": {k: against_neither(rows, k) for k in KINDS[:3]},
            "with_long_runs": against_neither(every, "both") if len(rows) < len(every) else None,
            "long_runs": [{"start": int(a), "end": int(b)} for a, b in runs],
            "by_rain": bands(shade, "hour_mm", RAIN), "by_wind": bands(shade, "wind", WIND, MPH), "by_gust": bands(shade, "gust", GUST, MPH),
            "after_rain": bands(shade, "dry_h", AFTER), "days": notable_days(every),
            "limits": {"wet_mm": WET_MM, "windy_kmh": WINDY_KMH},
            "slots": {k: [r[k] for r in every] for k in ("t", "solar", "drops", "outages", "loss", "rain", "wind", "gust", "kind", "run")}
            | {"state": [{"sun out": "sun", "no direct sun": "other"}.get(r["state"], "night") for r in every]}}


def report(net_id, network_filter, days, query, now=None, earlier=(), include_earlier=True):
    """As sun_page.report."""
    now = int(now or time.time())
    since = now - int(days * 86400)
    start = sun_page.began(net_id, query) if earlier else None
    until = start if start and start > since else None
    ids = net_id
    if until and include_earlier:
        ids, network_filter = [net_id, *earlier], f"({network_filter} OR {sun_page.any_of(earlier)})"
    weather, outages, drops, loss, known = sun_page.fetch(ids, network_filter, since, now, query)
    return {"from": since, "to": now, "earlier_until": until, "earlier_included": bool(until and include_earlier),
            "behind_router": bool(until and netsetup.move_for(net_id)), "known": [{"start": int(p["start"]), "end": int(p["end"])} for p in known],
            **build(weather, outages, drops, loss, known)}
