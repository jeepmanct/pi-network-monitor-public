#!/usr/bin/env python3
"""Outages and short drops set against sunlight, as rates per hour of each condition, so that a condition that simply lasts
longer does not look worse. Used by the Graphs page (panels below) and the case file (table).

Each quarter hour with a weather reading counts as 15 minutes of that reading's condition: night, or in daylight "sun out"
(direct beam of at least 120 W/m2, see weather.py) or "no direct sun". The sunlight is a weather-model estimate for the area.
Periods with a known cause (known_causes.py) are left out: both their drops and their time.
"""
import bisect
from collections import Counter, defaultdict
from datetime import datetime, timedelta

import blipmon
import known_causes
import weather as wx

SLOT = 900
NEAR_S = 1200                     # a drop is matched with the reading nearest to it, at most this far away
LOOKBACK_DAYS = 30                # the rate charts and the case file table look back at least this far: a day or two proves nothing
MIN_DAY_SLOTS = 4                 # a day's bar needs at least an hour of that condition
MIN_HOURS = 5                     # a rate over less than this is marked as resting on little time
BANDS = ((50, "Under 50 W/m²"), (150, "50 to 150 W/m²"), (300, "150 to 300 W/m²"), (float("inf"), "300 W/m² or more"))
STATES = {"sun out": "Sun out", "no direct sun": "No direct sun", "night": "Night"}


def readings(rows):
    """Weather rows (epoch "time") that say how much sun there was, oldest first, each with its `state`."""
    out = []
    for r in rows:
        state = wx.sun_state(r.get("direct_wm2"), r.get("is_day"))
        if state and r.get("solar_wm2") is not None:
            out.append({"time": r["time"], "state": state, "solar": r["solar_wm2"]})
    return sorted(out, key=lambda r: r["time"])


def internet_drops(blips, until=None):
    """The short drops reports count: internet pings, confirmed by a second server."""
    return [b for b in blips if b.get("target") == "internet" and blipmon.trusted(b) and (until is None or b["t"] <= until)]


def nearest(rows, times, t):
    i = bisect.bisect_left(times, t)
    near = min(rows[max(0, i - 1):i + 1], key=lambda r: abs(r["time"] - t), default=None)
    return near if near and abs(near["time"] - t) <= NEAR_S else None


def slots(rows, outage_starts, drop_starts, known=()):
    """One row per quarter hour that has a reading: its state, solar and the number of outages and drops that began in it."""
    first = {}
    for r in rows:
        first.setdefault(int(r["time"] // SLOT), r)
    o, d = (Counter(int(t // SLOT) for t in starts) for starts in (outage_starts, drop_starts))
    return [{"t": k * SLOT, "state": r["state"], "solar": r["solar"], "outages": o[k], "drops": d[k]} for k, r in sorted(first.items())
            if not any(p["start"] < (k + 1) * SLOT and p["end"] > k * SLOT for p in known)]


def _rate(label, rows):
    hours = len(rows) * SLOT / 3600
    o, d = sum(r["outages"] for r in rows), sum(r["drops"] for r in rows)
    return {"label": label, "hours": round(hours, 1), "outages": o, "drops": d, "outages_per_hour": round(o / hours, 2),
            "drops_per_hour": round(d / hours, 1), "little_data": hours < MIN_HOURS}


def table(rows):
    """Rates by condition, then daylight by strength of the sunlight. Conditions that never occurred are left out."""
    day = [r for r in rows if r["state"] != "night"]
    groups = [(label, [r for r in rows if r["state"] == state]) for state, label in STATES.items()]
    low, strength = 0, []
    for high, label in BANDS:
        strength.append((label, [r for r in day if low <= r["solar"] < high or (low == 0 and r["solar"] < 0)]))
        low = high
    return {"by_condition": [_rate(label, g) for label, g in groups if g], "by_strength": [_rate(label, g) for label, g in strength if g]}


def same_hour_ratio(rows, key="drops"):
    """How many times as frequent `key` was with the sun out as without, comparing only daylight at the same hours of the day
    (Mantel-Haenszel), so that a time-of-day pattern cannot pass for an effect of the sun. None when it cannot be worked out."""
    hours = defaultdict(list)
    for r in rows:
        if r["state"] != "night":
            hours[datetime.fromtimestamp(r["t"]).hour].append(r)
    sun_sum = other_sum = 0
    for g in hours.values():
        sun = [r for r in g if r["state"] == "sun out"]
        other = [r for r in g if r["state"] != "sun out"]
        sun_sum += sum(r[key] for r in sun) * len(other) / len(g)
        other_sum += sum(r[key] for r in other) * len(sun) / len(g)
    return round(sun_sum / other_sum, 1) if other_sum else None


def daily(rows):
    """Per local day: drops per hour with the sun out and without (daylight only), and the running average of each since the
    first day. {"t": local noons, "sun", "other", "sun_avg", "other_avg"}; None on a day with under an hour of the condition."""
    days = defaultdict(lambda: {"sun": [0, 0], "other": [0, 0]})
    for r in rows:
        if r["state"] != "night":
            cell = days[datetime.fromtimestamp(r["t"]).date()]["sun" if r["state"] == "sun out" else "other"]
            cell[0] += r["drops"]
            cell[1] += 1
    out = {"t": [], "sun": [], "other": [], "sun_avg": [], "other_avg": []}
    total = {"sun": [0, 0], "other": [0, 0]}
    per_hour = lambda drops, n: round(drops / (n * SLOT / 3600), 1)
    for day in sorted(days):
        out["t"].append(int((datetime(day.year, day.month, day.day) + timedelta(hours=12)).timestamp()))
        for k in ("sun", "other"):
            drops, n = days[day][k]
            total[k][0] += drops
            total[k][1] += n
            out[k].append(per_hour(drops, n) if n >= MIN_DAY_SLOTS else None)
            out[f"{k}_avg"].append(per_hour(*total[k]) if total[k][1] >= MIN_DAY_SLOTS else None)
    return out


def over_time(rows, drop_starts, step, known=()):
    """Per step: average sunlight, and the drops that began in it by the sunlight at that moment."""
    times = [r["time"] for r in rows]
    sun, drops = defaultdict(list), defaultdict(Counter)
    for r in rows:
        sun[int(r["time"] // step) * step].append(r["solar"])
    for t in drop_starts:
        near = nearest(rows, times, t)
        if near and not known_causes.match(list(known), t):
            drops[int(t // step) * step][near["state"]] += 1
    steps = sorted(set(sun) | set(drops))
    return {"t": steps, "solar": [round(sum(sun[s]) / len(sun[s]), 1) if s in sun else None for s in steps],
            **{state: [drops[s][state] for s in steps] for state in STATES}}


FIELDS = "solar_wm2, direct_wm2, is_day"


def case_table(net_id, since, end, query):
    """The case file's table: this connection over the case's period, or the LOOKBACK_DAYS before its end if that is longer
    (it starts later if sunlight or the connection was not recorded that far back). None without readings in daylight."""
    since = min(since, end - LOOKBACK_DAYS * 86400)
    where = f"time > {int(since)}s AND time <= {int(end)}s AND network_id = '{net_id}'"
    rows = readings(query(f"SELECT {FIELDS} FROM weather WHERE {where}"))
    if not any(r["state"] != "night" for r in rows):
        return None
    since = max(since, rows[0]["time"] // SLOT * SLOT)
    known = known_causes.load(since, end)
    outages = [r["time"] - r["value"] for r in query(f"SELECT value FROM network_outage_duration WHERE {where}") if r.get("value") is not None]
    drops = [b["t"] for b in internet_drops(blipmon.load_blips(net_id, since), end)]
    s = slots(rows, outages, drops, known)
    stamp = lambda t: f"{datetime.fromtimestamp(t):%Y-%m-%d %H:%M}"
    return {"from": stamp(since), "to": stamp(end), **table(s), "same_hours_drops_times_as_frequent_in_sun": same_hour_ratio(s)}
