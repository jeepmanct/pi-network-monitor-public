#!/usr/bin/env python3
"""Do outages and short drops line up with temperature, humidity, rain or sunshine?

The wrong way to ask is "what was the weather at each outage": if it is hot half the time, half of the
outages will be in hot weather whatever causes them. The right question is whether outages are
*over-represented* in some conditions compared with how many hours the area spent in them. So:

  1. Every hour of logged weather is sorted into a band: the coldest / middle / warmest third of the
     hours seen, the same for humidity, and rained-on vs dry.
     Where sunshine was logged, hours are also split into sun out / daylight without direct sun / night, and daylight
     hours into thirds by how strong the sun was over the previous 3 hours (equipment warms up and cools slowly).
  2. Each outage is filed under the band its start hour fell into.
  3. A band that holds 1/3 of the hours should hold about 1/3 of the outages. Two tests say how likely the observed count would
     be by chance: an exact binomial test (every outage on its own) and a day-level test (outages come in bursts, so each day is
     one piece of evidence). A pattern must pass both, so the larger p value is the one used.
  4. Sun out is also compared with no direct sun among hours of the same time of day and similar temperature.

Honest limits, stated in the output: it needs enough outages and enough days of weather before it
says anything; the weather is for the area (not the cable pole); and a few comparisons are made at
once, so one borderline result can still be chance. Warm afternoons are also busy evenings, so a link
to heat may really be a link to load. It shows association, never cause. The significance bar is divided by the number of
comparisons made (about 16), so luck alone flags a pattern in roughly 1 run in 20 rather than 1 in 2.

Pure functions over plain lists, so they are testable without a database.
"""
import random
import sys
import time
from datetime import date, datetime
from itertools import combinations
from math import comb, exp, lgamma, log, log1p

import weather

MIN_OUTAGES = 8           # fewer than this and no pattern can be told from chance
MIN_HOURS = 7 * 24        # a week of weather, so day/night and weekday cycles are covered
ALPHA = 0.05              # overall chance of a false alarm; split across every comparison made (Bonferroni)
SUNNY_SHARE, CLOUDY_SHARE = 0.6, 0.3   # share of daylight hours with the sun out
MIN_DAY_HOURS = 7         # daylight hours of weather before a day is compared
MIN_GROUP_DAYS = 4        # sunny days and cloudy days needed (fewer cannot reach p < 0.05)
MIN_BAND_HOURS = 12       # a band with less weather than this is too small to judge
EXACT_DAYS = 12           # up to this many days every sign pattern is tried; beyond it a fixed-seed sample is used
SAMPLES = 5000
MIN_MATCHED_DAYS = 6      # days with outages needed for the same-temperature sun comparison (fewer cannot reach p < 0.05)
TEMP_BIN_F = 5            # "similar temperature": the same 5 degree F step


def c_to_f(c):
    return c * 9 / 5 + 32


def p_text(p):
    return "p<0.001" if p < 0.001 else f"p={p:.3f}"


def binom_two_sided(k, n, p):
    """Probability, under 'outages fall at random', of a count at least this far from n*p (exact test; doubled tail).
    Each term is worked out with logarithms: comb(n, i) is too big for a float once n passes about a thousand."""
    if n == 0 or not 0 < p < 1:
        return 1.0
    log_p, log_q, top = log(p), log1p(-p), lgamma(n + 1)
    pmf = lambda i: exp(top - lgamma(i + 1) - lgamma(n - i + 1) + i * log_p + (n - i) * log_q)
    upper = sum(pmf(i) for i in range(k, n + 1))
    lower = sum(pmf(i) for i in range(0, k + 1))
    return min(1.0, 2 * min(upper, lower))


def day_of(hour_key):
    return datetime.fromtimestamp(hour_key * 3600).date()


def day_p(excess):
    """Two-sided sign-flip test. excess: one number per day, how far that day was above (+) or below (-) what chance predicts.
    If weather made no difference each day's sign would be a coin toss; this is how often coin tosses give a total at least as
    far from zero as the one seen. A burst of outages on one day stays one piece of evidence."""
    values = [x for x in excess if abs(x) > 1e-12]
    if not values:
        return 1.0
    seen = abs(sum(values)) - 1e-9
    if len(values) <= EXACT_DAYS:
        sums = [0.0]
        for x in values:
            sums = [s + x for s in sums] + [s - x for s in sums]
        return sum(abs(s) >= seen for s in sums) / len(sums)
    rng = random.Random(0)
    hits = 0
    for _ in range(SAMPLES):
        bits = rng.getrandbits(len(values))
        hits += abs(sum(x if bits >> i & 1 else -x for i, x in enumerate(values))) >= seen
    return (1 + hits) / (SAMPLES + 1)


def _band_row(label, hours, total_h, count, n, outage_days, outage_bands, band):
    """One table row. outage_days / outage_bands: the day and band of each placed outage. Without days only the binomial test runs."""
    share = hours / total_h
    p_events = binom_two_sided(count, n, share)
    row = {"label": label, "hours": hours, "hours_pct": round(100 * share), "outages": count, "per_100h": round(100 * count / hours, 2),
           "expected": round(n * share, 1), "p_events": round(p_events, 4)}
    p = p_events
    if outage_days is not None:
        excess = {}
        for d, b in zip(outage_days, outage_bands):
            excess[d] = excess.get(d, 0.0) + (b == band) - share
        by_day = day_p(excess.values())
        row["p_days"] = round(by_day, 4)
        p = max(p_events, by_day)
    row["p"] = round(p, 4)
    return row


def _edges(values):
    """Cut points that split the values into thirds."""
    s = sorted(values)
    return s[len(s) // 3], s[(2 * len(s)) // 3]


def _band(v, edges):
    return 0 if v <= edges[0] else (1 if v <= edges[1] else 2)


def _factor(name, unit, convert, hourly_vals, outage_vals, names, outage_days=None):
    """One variable cut into thirds. hourly_vals: one value per logged hour; outage_vals: one per outage (or None);
    outage_days: the date of each outage, for the day-level test."""
    edges = _edges(hourly_vals)
    hours = [0, 0, 0]
    for v in hourly_vals:
        hours[_band(v, edges)] += 1
    placed = [_band(v, edges) for v in outage_vals if v is not None]
    when = None if outage_days is None else [d for d, v in zip(outage_days, outage_vals) if v is not None]
    counts = [placed.count(i) for i in range(3)]
    total_h, n = sum(hours), len(placed)
    e = [convert(x) for x in edges]
    labels = [f"{names[0]} ({e[0]:.0f}{unit} or less)", f"{names[1]} ({e[0]:.0f}\u2013{e[1]:.0f}{unit})", f"{names[2]} (over {e[1]:.0f}{unit})"]
    bands = []
    for i in range(3):
        if hours[i] == 0:
            continue
        bands.append(_band_row(labels[i], hours[i], total_h, counts[i], n, when, placed, i))
    return {"name": name, "bands": bands, "outages_placed": n}


def _sun_factor(rows, outage_states, name="Sun", outage_days=None):
    """rows: hourly rows that have sunshine. outage_states: one sun state per outage (or None)."""
    placed = [x for x in outage_states if x is not None]
    when = None if outage_days is None else [d for d, x in zip(outage_days, outage_states) if x is not None]
    n, bands = len(placed), []
    for label, state in (("Sun out", "sun out"), ("Daylight, no direct sun", "no direct sun"), ("Night", "night")):
        h = sum(1 for r in rows if _sun_of(r) == state)
        if h == 0:
            continue
        bands.append(_band_row(label, h, len(rows), placed.count(state), n, when, placed, state))
    return {"name": name, "bands": bands, "outages_placed": n}


def _sun_of(row):
    return weather.sun_state(row.get("d"), row.get("day")) if row else None


def _sun_factors(outage_times, by_hour):
    rows = {h: r for h, r in by_hour.items() if _sun_of(r)}
    if len(rows) < 3:
        return []
    hours_of = [int(ts) // 3600 for ts in outage_times]
    when = [day_of(h) for h in hours_of]
    out = [_sun_factor(list(rows.values()), [_sun_of(rows.get(h)) for h in hours_of], outage_days=when)]
    # Heating builds up: mean sunlight over the 3 hours before, compared among daylight hours only so night does not swamp it.
    heat = {}
    for h, r in rows.items():
        before = [(by_hour.get(h - i) or {}).get("s") for i in (1, 2, 3)]
        if r["day"] >= 0.5 and None not in before:
            heat[h] = sum(before) / 3
    if len(heat) >= 3:
        out.append(_factor("Sun strength, previous 3 hours (daylight)", " W/m²", lambda x: x, list(heat.values()),
                           [heat.get(h) for h in hours_of], ("Weakest third", "Middle third", "Strongest third"), when))
    return out


def sunny_vs_cloudy(outage_times, by_hour, today=None):
    """Whole days compared: outages per 10 daylight hours on sunny days against cloudy ones. Each day counts once, so a burst
    of outages on one day is one piece of evidence, not dozens. A day is sunny if the sun was out for at least SUNNY_SHARE of
    its daylight hours, cloudy if at most CLOUDY_SHARE, otherwise mixed. Days with under MIN_DAY_HOURS of daylight weather,
    and today, are left out. Only daylight outages in hours that have weather are counted. None if no day qualifies."""
    today = today or date.today()
    days = {}
    for h, r in by_hour.items():
        if _sun_of(r) in ("sun out", "no direct sun"):
            days.setdefault(datetime.fromtimestamp(h * 3600).date(), {})[h] = r
    counts = {}
    for ts in outage_times:
        h = int(ts) // 3600
        counts[h] = counts.get(h, 0) + 1
    rows = []
    for d, hrs in sorted(days.items()):
        if d >= today or len(hrs) < MIN_DAY_HOURS:
            continue
        share = sum(_sun_of(r) == "sun out" for r in hrs.values()) / len(hrs)
        n = sum(counts.get(h, 0) for h in hrs)
        rows.append({"date": d.isoformat(), "kind": "sunny" if share >= SUNNY_SHARE else "cloudy" if share <= CLOUDY_SHARE else "mixed",
                     "sun_pct": round(100 * share), "hours": len(hrs), "outages": n, "per_10h": round(10 * n / len(hrs), 1),
                     "temp_f": round(c_to_f(sum(r["t"] for r in hrs.values()) / len(hrs)))})
    if not rows:
        return None
    groups = {}
    for kind in ("sunny", "mixed", "cloudy"):
        g = [r for r in rows if r["kind"] == kind]
        if g:
            groups[kind] = {"days": len(g), "per_10h": round(sum(r["per_10h"] for r in g) / len(g), 1),
                            "temp_f": round(sum(r["temp_f"] for r in g) / len(g))}
    sunny = [r["per_10h"] for r in rows if r["kind"] == "sunny"]
    cloudy = [r["per_10h"] for r in rows if r["kind"] == "cloudy"]
    enough = min(len(sunny), len(cloudy)) >= MIN_GROUP_DAYS
    p = round(permutation_p(sunny, cloudy), 4) if enough else None
    if not enough:
        finding = (f"Sunny vs cloudy days: too early to say. This needs at least {MIN_GROUP_DAYS} of each; there "
                   f"{'is' if len(sunny) == 1 else 'are'} {len(sunny)} sunny and {len(cloudy)} cloudy so far.")
    else:
        a, b = groups["sunny"], groups["cloudy"]
        finding = (f"Sunny vs cloudy days: {a['per_10h']} outages per 10 daylight hours on {a['days']} sunny days (average "
                   f"{a['temp_f']}°F), {b['per_10h']} on {b['days']} cloudy days (average {b['temp_f']}°F). "
                   + (f"A gap this large is unlikely to be chance ({p_text(p)}), though sunny days can differ in other ways too."
                      if p < ALPHA else f"A gap this size could easily be chance (p={p:.2f})."))
    return {"days": rows, "groups": groups, "enough": enough, "p": p, "finding": finding}


def sun_at_same_temperature(outage_times, by_hour):
    """Sun out against daylight without direct sun, only among hours that share a time of day and a temperature step, so that
    warm weather and busy hours cannot pass for solar heating. None when no sunshine was logged."""
    key = lambda h, r: (datetime.fromtimestamp(h * 3600).hour, int(c_to_f(r["t"]) // TEMP_BIN_F))
    strata, state_of = {}, {}
    for h, r in by_hour.items():
        state = _sun_of(r)
        if state in ("sun out", "no direct sun"):
            state_of[h] = (key(h, r), state == "sun out")
            cell = strata.setdefault(state_of[h][0], [0, 0])       # [hours without direct sun, hours with the sun out]
            cell[state_of[h][1]] += 1
    if not strata:
        return None
    both = {k: c for k, c in strata.items() if c[0] and c[1]}
    shade_h, sun_h = sum(c[0] for c in both.values()), sum(c[1] for c in both.values())
    excess, n, sunny, expected = {}, 0, 0, 0.0
    for ts in outage_times:
        h = int(ts) // 3600
        if h not in state_of or state_of[h][0] not in both:
            continue
        k, is_sun = state_of[h]
        share = both[k][1] / sum(both[k])
        n, sunny, expected = n + 1, sunny + is_sun, expected + share
        excess[day_of(h)] = excess.get(day_of(h), 0.0) + is_sun - share
    enough = min(shade_h, sun_h) >= MIN_BAND_HOURS and n >= MIN_OUTAGES and len(excess) >= MIN_MATCHED_DAYS
    p = round(day_p(excess.values()), 4) if enough else None
    start = "Same temperature and time of day: "
    if not enough:
        finding = (start + f"too early to say whether the sun itself matters. Comparable hours so far: {sun_h} with the sun out and {shade_h} "
                   f"without direct sun, with {n} outages on {len(excess)} days. This needs {MIN_BAND_HOURS} hours of each and "
                   f"{MIN_OUTAGES} outages on {MIN_MATCHED_DAYS} days.")
    else:
        finding = (start + f"{sunny} of {n} outages in comparable hours began with the sun out, against {expected:.1f} expected if the sun "
                   f"made no difference. " + (f"Counting whole days, a gap this large is unlikely to be chance ({p_text(p)})."
                                              if p < ALPHA else f"Counting whole days, a gap this size could easily be chance (p={p:.2f})."))
    return {"sun_hours": sun_h, "shade_hours": shade_h, "outages": n, "sunny_outages": sunny, "expected": round(expected, 1),
            "days": len(excess), "enough": enough, "p": p, "finding": finding}


def permutation_p(a, b, samples=20000):
    """How often shuffling the day labels gives a gap in means at least as large as the one seen (two-sided).
    Every split is tried when there are few enough, otherwise a fixed-seed random sample."""
    pool = list(a) + list(b)
    n, k, total = len(pool), len(a), sum(pool)
    gap = lambda s: abs(s / k - (total - s) / (n - k))
    seen = gap(sum(a)) - 1e-9
    if comb(n, k) <= samples:
        sums = [sum(c) for c in combinations(pool, k)]
        return sum(gap(s) >= seen for s in sums) / len(sums)
    rng = random.Random(0)
    return (1 + sum(gap(sum(rng.sample(pool, k))) >= seen for _ in range(samples))) / (samples + 1)


def _same_hours_of_day(outage_times, by_hour, temp_o, cover=0.8):
    """Temperature bands again, but only over the hours of the day that hold most outages. Outages cluster in the afternoon and
    afternoons are warm, so without this 'warm' can simply stand in for 'afternoon'. None if outages are spread across the day."""
    hod = lambda ts: datetime.fromtimestamp(ts).hour
    counts = {}
    for ts in outage_times:
        counts[hod(ts)] = counts.get(hod(ts), 0) + 1
    if not counts:
        return None
    chosen, got = set(), 0
    for h, c in sorted(counts.items(), key=lambda kv: -kv[1]):
        chosen.add(h)
        got += c
        if got >= cover * len(outage_times):
            break
    if len(chosen) > 12:
        return None
    rows = [r for h, r in by_hour.items() if hod(h * 3600) in chosen and r.get("t") is not None]
    placed = [t if hod(ts) in chosen else None for ts, t in zip(outage_times, temp_o)]
    if len(rows) < 3 or not any(v is not None for v in placed):
        return None
    lo, hi = min(chosen), max(chosen)
    clock = lambda h: f"{(h % 12) or 12} {'AM' if h < 12 else 'PM'}"
    label = f"{clock(lo)}–{clock((hi + 1) % 24)}" if sorted(chosen) == list(range(lo, hi + 1)) else "those hours of the day"
    sun_rows = [r for r in rows if _sun_of(r)]
    when = [day_of(int(ts) // 3600) for ts in outage_times]
    sun = None
    if len(sun_rows) >= 3:
        sun = _sun_factor(sun_rows, [_sun_of(by_hour.get(int(ts) // 3600)) if hod(ts) in chosen else None for ts in outage_times],
                          "Sun, same hours of day", when)
    return {"sun": sun, "label": label, "share": round(100 * got / len(outage_times)),
            "factor": _factor("Temperature, same hours of day", "°F", c_to_f, [r["t"] for r in rows], placed,
                              ("Coldest third", "Middle third", "Warmest third"), when)}


def _rain_factor(hourly_rain, outage_rain, outage_days=None):
    wet_h = sum(1 for r in hourly_rain if r)
    dry_h = len(hourly_rain) - wet_h
    placed = [r for r in outage_rain if r is not None]
    when = None if outage_days is None else [d for d, r in zip(outage_days, outage_rain) if r is not None]
    n, wet_n = len(placed), sum(1 for r in placed if r)
    bands = []
    for label, h, c in (("Rainy hours", wet_h, wet_n), ("Dry hours", dry_h, n - wet_n)):
        if h == 0:
            continue
        bands.append(_band_row(label, h, len(hourly_rain), c, n, when, [bool(r) for r in placed], label == "Rainy hours"))
    return {"name": "Rain", "bands": bands, "outages_placed": n}


def by_temperature(outage_times, by_hour):
    """For the chart: hours of weather and outages in each TEMP_BIN_F step, coldest first, with no gaps. Only outages whose start
    hour has logged weather are counted, so both sides of the rate cover the same hours."""
    step = lambda r: int(c_to_f(r["t"]) // TEMP_BIN_F)
    hours, counts = {}, {}
    for r in by_hour.values():
        hours[step(r)] = hours.get(step(r), 0) + 1
    for ts in outage_times:
        r = by_hour.get(int(ts) // 3600)
        if r is not None:
            counts[step(r)] = counts.get(step(r), 0) + 1
    if not hours:
        return []
    return [{"from_f": i * TEMP_BIN_F, "hours": hours.get(i, 0), "outages": counts.get(i, 0),
             "per_hour": round(counts.get(i, 0) / hours[i], 2) if i in hours else None,
             "thin": hours.get(i, 0) < MIN_BAND_HOURS} for i in range(min(hours), max(hours) + 1)]


def by_day(outage_times, by_hour, now):
    """For the chart: each local day that has weather, hour by hour: mean temperature and sunlight (None where none was logged)
    and the outages that began in that hour (None for hours that have not happened yet). Oldest day first."""
    def slot(ts):
        d = datetime.fromtimestamp(ts)
        return d.date().isoformat(), d.hour

    out = {}
    for h, r in by_hour.items():
        date_, hour = slot(h * 3600)
        d = out.setdefault(date_, {"date": date_, "temp_f": [None] * 24, "sun_wm2": [None] * 24, "outages": [0] * 24})
        d["temp_f"][hour] = round(c_to_f(r["t"]), 1)
        d["sun_wm2"][hour] = None if r.get("s") is None else round(r["s"])
    for ts in outage_times:
        date_, hour = slot(ts)
        if date_ in out:
            out[date_]["outages"][hour] += 1
    today, this_hour = slot(now)
    if today in out:
        out[today]["outages"][this_hour + 1:] = [None] * (23 - this_hour)
    return [out[k] for k in sorted(out)]


SUN_LEVELS = (("Weak (under 150 W/m²)", 0, 150), ("Medium (150 to 350)", 150, 350), ("Strong (350 and up)", 350, float("inf")))
TEMP_LEVELS = (("Under 40°F", float("-inf"), 40), ("40 to 50°F", 40, 50), ("50°F and up", 50, float("inf")))


def sun_by_temperature(outage_times, by_hour, now):
    """For the table: outages per hour for each strength of sunlight at each temperature, over finished daylight hours only."""
    counts = {}
    for ts in outage_times:
        counts[int(ts) // 3600] = counts.get(int(ts) // 3600, 0) + 1
    day = [(h, r["s"], c_to_f(r["t"])) for h, r in by_hour.items()
           if r.get("s") is not None and (r.get("day") or 0) >= 0.5 and h < int(now) // 3600]
    rows = []
    for sun, lo, hi in SUN_LEVELS:
        cells = []
        for _, cold, warm in TEMP_LEVELS:
            hs = [h for h, s, t in day if lo <= s < hi and cold <= t < warm]
            n = sum(counts.get(h, 0) for h in hs)
            cells.append({"hours": len(hs), "outages": n, "per_hour": round(n / len(hs), 2) if hs else None, "thin": len(hs) < MIN_BAND_HOURS})
        rows.append({"sun": sun, "cells": cells})
    return {"temps": [t[0] for t in TEMP_LEVELS], "rows": rows, "hours": len(day)}


def analyse(outage_times, hourly, days, fallback=None):
    """outage_times: start timestamps. hourly: [{"time": hour_start_ts, "t": mean temp C, "h": mean humidity %, "r": max rain mm}].
    fallback: optional {outage_ts: {"temp_c","humidity_pct","precip_mm"}} (the reading stored with the outage) for hours
    with no hourly row."""
    hourly = [r for r in hourly if r.get("t") is not None and r.get("h") is not None]
    by_hour = {int(r["time"]) // 3600: r for r in hourly}
    temp_o, hum_o, rain_o = [], [], []
    for ts in outage_times:
        r = by_hour.get(int(ts) // 3600)
        if r is not None:
            temp_o.append(r["t"]); hum_o.append(r["h"]); rain_o.append((r.get("r") or 0) > 0)
            continue
        fb = (fallback or {}).get(ts)
        if fb:
            temp_o.append(fb["temp_c"]); hum_o.append(fb["humidity_pct"]); rain_o.append((fb.get("precip_mm") or 0) > 0)
        else:
            temp_o.append(None); hum_o.append(None); rain_o.append(None)
    n_out, matched = len(outage_times), sum(1 for v in temp_o if v is not None)
    out = {"days": days, "hours": len(hourly), "outages": n_out, "matched": matched, "factors": [], "findings": [],
           "enough": matched >= MIN_OUTAGES and len(hourly) >= MIN_HOURS}
    if len(hourly) < 3:
        out["findings"].append("No weather has been logged yet, so there is nothing to compare. It is recorded every 15 minutes.")
        return out
    out["by_temp"] = by_temperature(outage_times, by_hour)
    when = [day_of(int(ts) // 3600) for ts in outage_times]
    out["factors"] = [
        _factor("Temperature", "°F", c_to_f, [r["t"] for r in hourly], temp_o, ("Coldest third", "Middle third", "Warmest third"), when),
        _factor("Humidity", "%", lambda x: x, [r["h"] for r in hourly], hum_o, ("Driest third", "Middle third", "Most humid third"), when),
        _rain_factor([(r.get("r") or 0) > 0 for r in hourly], rain_o, when),
    ]
    # How fast the temperature was changing in the 3 hours up to each hour: cables and connectors react to swings, not just to heat.
    swing = {h: abs(r["t"] - by_hour[h - 3]["t"]) for h, r in by_hour.items() if (h - 3) in by_hour and r.get("t") is not None}
    swing_o = [swing.get(int(ts) // 3600) for ts in outage_times]
    if len(swing) >= 3:
        out["factors"].append(_factor("Temperature swing", "°F", lambda x: x * 9 / 5, list(swing.values()), swing_o,
                                      ("Steadiest third", "Middle third", "Fastest-changing third"), when))
    out["factors"] += _sun_factors(outage_times, by_hour)
    if not out["enough"]:
        need = []
        if matched < MIN_OUTAGES:
            need.append(f"at least {MIN_OUTAGES} outages with weather (there {'is' if matched == 1 else 'are'} {matched})")
        if len(hourly) < MIN_HOURS:
            need.append(f"at least a week of weather (there is {len(hourly) / 24:.1f} days)")
        out["findings"].append("Too early to say anything: this needs " + " and ".join(need) + ". With only a few outages any pattern is "
                               "more likely coincidence than weather.")
        return out
    out["same_hours"] = _same_hours_of_day(outage_times, by_hour, temp_o)
    tested = [b for f in out["factors"] for b in f["bands"] if b["hours"] >= MIN_BAND_HOURS]
    out["comparisons"] = len(tested)
    out["alpha"] = ALPHA / max(len(tested), 1)          # with ~8 comparisons, 1 in 20 would otherwise be flagged by luck alone
    flagged = []
    for f in out["factors"]:
        for b in f["bands"]:
            if b["p"] < out["alpha"] and b["hours"] >= MIN_BAND_HOURS:
                b["notable"] = True                                 # the page tags exactly the bands described below
                more = b["outages"] > b["expected"]
                flagged.append((b["p"], f["name"], b, more, f["outages_placed"]))
    for p, name, b, more, n in sorted(flagged, key=lambda x: x[0]):
        rate_ratio = (b["outages"] / max(b["expected"], 1e-9)) if b["expected"] else 0
        how = f"{b['outages']} of {n} outages" if more else f"only {b['outages']} of {n} outages"
        strength = f"unlikely to be chance, even counting whole days and after allowing for the {len(tested)} comparisons made"
        out["findings"].append(
            f"{name}: {how} began during {b['label'][0].lower() + b['label'][1:]}, which made up {b['hours_pct']}% of the time "
            f"({b['expected']:.1f} expected) – {'about %.1fx the normal rate' % rate_ratio if more and rate_ratio else 'much fewer than normal'}. "
            f"That is {strength} ({p_text(p)}).")
    # Patterns that only look strong when every outage counts separately: bursts on a few days can do that.
    bursty = [b for b in tested if b["p_events"] < out["alpha"] <= b["p"]]
    if bursty:
        out["findings"].append(
            f"Held back: {len(bursty)} comparison{'' if len(bursty) == 1 else 's'} would look significant if every outage were independent, "
            f"but {'is' if len(bursty) == 1 else 'are'} not consistent enough from day to day to rule out chance.")
    ctl = out["same_hours"]
    if ctl:
        temp_flag = [b for b in ctl["factor"]["bands"] if b["p"] < out["alpha"] and b["hours"] >= MIN_BAND_HOURS]
        was_flagged = any(name == "Temperature" for _, name, _, _, _ in flagged)
        if temp_flag:
            out["findings"].append(f"Even comparing only {ctl['label']} (the hours when {ctl['share']}% of outages happen), temperature still lines up with outages: "
                                   f"{temp_flag[0]['label'][0].lower() + temp_flag[0]['label'][1:]} had {temp_flag[0]['outages']} of {ctl['factor']['outages_placed']} outages "
                                   f"against {temp_flag[0]['expected']:.1f} expected.")
        elif was_flagged and not any(b["p_events"] < out["alpha"] for b in ctl["factor"]["bands"] if b["hours"] >= MIN_BAND_HOURS):
            out["findings"].append(f"The temperature pattern disappears when only {ctl['label']} are compared (the hours when {ctl['share']}% of outages happen). "
                                   f"So it is most likely the time of day, not the temperature: afternoons are both warmer and busier.")
    if ctl and ctl["sun"]:
        hit = [b for b in ctl["sun"]["bands"] if b["label"] == "Sun out" and b["p"] < out["alpha"] and b["hours"] >= MIN_BAND_HOURS]
        if hit:
            out["findings"].append(f"Comparing only {ctl['label']}, sunshine still lines up with outages: {hit[0]['outages']} of "
                                   f"{ctl['sun']['outages_placed']} began with the sun out, against {hit[0]['expected']:.1f} expected.")
        elif any(name == "Sun" for _, name, _, _, _ in flagged) and not any(
                b["label"] == "Sun out" and b["p_events"] < out["alpha"] for b in ctl["sun"]["bands"]):
            out["findings"].append(f"Comparing only {ctl['label']}, having the sun out no longer makes a clear difference, so the sun "
                                   f"pattern may just be the time of day.")
    if flagged:
        out["findings"].append("This shows an association, not a cause: it is the weather for your area rather than at the cable itself, "
                               "and afternoon heat is also evening busy-time.")
    else:
        out["findings"].append(f"No clear link between temperature, humidity, rain or sun and outages in {matched} outages over {len(hourly) / 24:.0f} days "
                               f"of weather. Small effects need many more outages to show; keep logging.")
    out["same_temp"] = sun_at_same_temperature(outage_times, by_hour)
    if out["same_temp"]:
        out["findings"].append(out["same_temp"]["finding"])
    out["sun_days"] = sunny_vs_cloudy(outage_times, by_hour)
    if out["sun_days"]:
        out["findings"].append(out["sun_days"]["finding"])
    return out


# ------------------------------------------------------------------ data (used by the API and the CLI)
def short_drops(blips, hourly, days):
    """The same checks for confirmed short drops (blipmon), kept apart from outages. Drops that started at the router are a
    home-network matter and are left out. Only weather from the first confirmed drop onward counts, so hours before drops
    were being confirmed do not look like quiet weather. None when there are none."""
    confirmed = [b for b in blips if b.get("target") == "internet" and b.get("confirmed") is True]
    if not confirmed:
        return None
    first = min(b["t"] for b in confirmed)
    times = [b["t"] for b in confirmed if b.get("where") != "gateway"]
    out = analyse(times, [r for r in hourly if r["time"] >= int(first) // 3600 * 3600], days)
    out["findings"] = [f.replace("outages", "short drops").replace("outage", "short drop") for f in out["findings"]]
    for key in ("sun_days", "same_temp"):
        if out.get(key):
            out[key]["finding"] = out[key]["finding"].replace("outages", "short drops")
    out["since"] = first
    return out


def drop_summary(drops):
    """The few short-drop findings worth showing beside the outage ones: those that allow for time of day or compare whole days."""
    if not drops:
        return []
    keys = ("Even comparing", "Comparing only", "The temperature pattern", "Same temperature", "Sunny vs cloudy", "Held back", "Too early", "No clear link")
    picked = [f for f in drops["findings"] if f.startswith(keys)] or drops["findings"][:1]
    since = datetime.fromtimestamp(drops["since"]).strftime("%b %-d")
    return [f"Short drops ({drops['outages']} confirmed since {since}): {f}"
            for f in picked]


def _load(since, net_id, query=None, outage_log=None):
    """Hourly weather rows, outage start times and the weather stored with outages, for one location since a timestamp."""
    import evidence
    import outage_diag
    from datetime import timezone
    query = query or evidence._query
    rows = query(f"SELECT mean(temp_c) AS t, mean(humidity_pct) AS h, max(precip_mm) AS r, mean(solar_wm2) AS s, "
                 f"mean(direct_wm2) AS d, mean(is_day) AS day FROM weather WHERE time > {int(since)}s "
                 f"AND (network_id = '{net_id}' OR network_id = '') GROUP BY time(1h) fill(none)")
    times, fallback = [], {}
    for e in (outage_log if outage_log is not None else outage_diag.load_log(net_id)):
        try:
            start = datetime.strptime(e["start"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
        except (KeyError, ValueError):
            continue
        if start >= since:
            times.append(start)
            if e.get("weather"):
                fallback[start] = e["weather"]
    return rows, times, fallback


def charts(days=90, net_id=None, query=None, outage_log=None, now=None):
    """Only what the weather charts draw, without the statistics of the full report."""
    from network_id import get_network_id
    now = now or time.time()
    rows, times, _ = _load(now - days * 86400, net_id or get_network_id(), query, outage_log)
    by_hour = {int(r["time"]) // 3600: r for r in rows if r.get("t") is not None}
    return {"days": days, "by_temp": by_temperature(times, by_hour), "daily": by_day(times, by_hour, now),
            "sun_temp": sun_by_temperature(times, by_hour, now)}


def report(days=90, net_id=None, query=None, outage_log=None, now=None, blips=None):
    from network_id import get_network_id
    net_id = net_id or get_network_id()
    now = now or time.time()
    since = now - days * 86400
    rows, times, fallback = _load(since, net_id, query, outage_log)
    out = analyse(times, rows, days, fallback)
    if blips is None:
        import blipmon
        blips = blipmon.load_blips(net_id, since)
    out["drops"] = short_drops(blips, rows, days)
    out["findings"] += drop_summary(out["drops"])
    return out


def render(rep):
    lines = [f"Weather and outages, last {rep['days']} days: {rep['outages']} outages, {rep['hours']} hours of weather logged"]
    for f in rep["factors"]:
        lines.append(f"\n{f['name']}  ({f['outages_placed']} outages placed)")
        lines.append(f"  {'band':<34}{'hours':>7}{'share':>7}{'outages':>9}{'expected':>10}{'per 100h':>10}")
        for b in f["bands"]:
            lines.append(f"  {b['label']:<34}{b['hours']:>7}{str(b['hours_pct']) + '%':>7}{b['outages']:>9}{b['expected']:>10}{b['per_100h']:>10}")
    if rep.get("sun_days"):
        lines.append("\nDay by day (daylight hours only)")
        lines.append(f"  {'date':<12}{'sky':<8}{'sun':>6}{'temp':>7}{'hours':>7}{'outages':>9}{'per 10h':>9}")
        for d in rep["sun_days"]["days"]:
            lines.append(f"  {d['date']:<12}{d['kind']:<8}{str(d['sun_pct']) + '%':>6}{str(d['temp_f']) + 'F':>7}{d['hours']:>7}{d['outages']:>9}{d['per_10h']:>9}")
    if rep.get("drops"):
        lines.append(f"\nShort drops: {rep['drops']['outages']} confirmed, {rep['drops']['hours']} hours of weather")
        for f in rep["drops"]["factors"]:
            lines.append(f"  {f['name']}")
            for b in f["bands"]:
                lines.append(f"    {b['label']:<34}{b['hours']:>6}h{b['outages']:>7} drops{b['expected']:>9} expected")
        for d in (rep["drops"].get("sun_days") or {}).get("days", []):
            lines.append(f"  {d['date']}  {d['kind']:<7}{d['per_10h']:>7} drops per 10 daylight hours")
    lines.append("")
    lines += [f"* {x}" for x in rep["findings"]]
    return "\n".join(lines)


if __name__ == "__main__":
    print(render(report(int(sys.argv[1]) if len(sys.argv) > 1 else 90)))
