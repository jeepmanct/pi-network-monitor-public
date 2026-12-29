#!/usr/bin/env python3
"""Data for the Sun and Drops page (web/sun.html): short drops, outages and packet loss set against sunlight and cloud.

Same rules as the Graphs page and the case file (sun_drops.py): quarter hours with a weather reading, rates per hour of each
condition, periods with a known cause left out. Packet loss is the average of the 5-minute checks and includes those made
during an outage (100%). Rain (mm in the quarter hour, snow as melted) and wind (km/h) are only passed on, for the day chart.
"""
import logging
import random
import time
from collections import defaultdict
from datetime import datetime

import blipmon
import known_causes
import netsetup
import sun_drops

SLOT = sun_drops.SLOT
MEASURES = ("drops", "outages", "loss")
CLOUD = ((20, "Clear (20% or less)"), (50, "Partly cloudy (to 50%)"), (80, "Mostly cloudy (to 80%)"), (float("inf"), "Overcast (over 80%)"))
DOUBT_CLOUD = 80                  # "sun out" under more cloud than this, unless it is only thin high cloud: the estimates disagree, so it is flagged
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


def split(rows, key, bands):
    """[(label, rows)] for each band of `key`."""
    out, low = [], float("-inf")
    for high, label in bands:
        # sunlight bands start at their lower figure, cloud bands end at their upper one, as their labels say
        inside = (lambda v: low <= v < high) if key == "solar" else (lambda v: low < v <= high)
        out.append((label, [r for r in rows if r[key] is not None and inside(r[key])]))
        low = high
    return out


def _bands(rows, key, bands):
    return [{"label": label, **_figures(some)} for label, some in split(rows, key, bands)]


def compare(rows, key, inside=lambda r: r["state"] == "sun out", among=lambda r: r["state"] != "night"):
    """How many times as high `key` was with the sun out as without (or in the rows `inside` picks as in the rest of those `among`
    keeps), at the same hours of the day, and the range that 95% of redraws of the days fall in (whole days are redrawn, since
    faults come in runs). None for what cannot be worked out."""
    days = defaultdict(lambda: defaultdict(lambda: [0, 0, 0, 0]))        # day -> hour -> sun total, sun n, other total, other n
    for r in rows:
        if r[key] is not None and among(r):
            t = datetime.fromtimestamp(r["t"])
            cell, i = days[t.date()][t.hour], 0 if inside(r) else 2
            cell[i] += r[key]
            cell[i + 1] += 1

    def ratio(chosen):
        hours = [[0, 0, 0, 0] for _ in range(24)]
        for d in chosen:
            for h, (a, n, b, m) in d.items():
                cell = hours[h]
                cell[0] += a
                cell[1] += n
                cell[2] += b
                cell[3] += m
        sun = sum(a * m / (n + m) for a, n, _, m in hours if n and m)
        other = sum(b * n / (n + m) for _, n, b, m in hours if n and m)
        return sun / other if other else None

    whole, every = ratio(days.values()), list(days.values())
    out = {"times": round(whole, 1) if whole is not None else None, "low": None, "high": None}
    if whole is not None and len(every) >= MIN_DAYS:
        rng = random.Random(1)                                           # same data, same answer
        found = sorted(x for x in (ratio(rng.choices(every, k=len(every))) for _ in range(RESAMPLES)) if x is not None)
        if len(found) >= RESAMPLES * 0.9:
            out["low"], out["high"] = round(found[int(len(found) * 0.025)], 1), round(found[int(len(found) * 0.975) - 1], 1)
    return out


def through_cloud(state, cloud, layers):
    """How the sun came through when more than half the sky was covered: "thin" (high cloud only, which lets sun through), "broken"
    (some low or middle cloud), "solid" (over DOUBT_CLOUD % low or middle cloud, so thin or broken there, or the estimates disagree),
    "unknown" without layers. None when there was no sun or little cloud."""
    if state != "sun out" or cloud is None or cloud <= 50:
        return None
    if not layers:
        return "unknown"
    low, mid, high = layers
    lower = max(low, mid)
    return "thin" if lower <= 50 < high else "solid" if lower > DOUBT_CLOUD else "broken"


def without_doubt(rows):
    """The figures again without the flagged quarter hours, beside how many hours those are; None when there are none."""
    kept = [r for r in rows if not r["doubt"]]
    if len(kept) == len(rows):
        return None
    of = lambda state: [r for r in kept if r["state"] == state]
    return {"hours": round((len(rows) - len(kept)) * SLOT / 3600, 1), "cloud_over": DOUBT_CLOUD,
            "conditions": {"sun": _figures(of("sun out")), "other": _figures(of("no direct sun")), "night": _figures(of("night"))},
            "same_hours": {m: compare(kept, m) for m in MEASURES}}


def quarter_hours(weather, outage_starts, drop_starts, loss, known=()):
    """sun_drops.slots with the cloud, loss, rain (mm), wind and gusts (km/h) of each quarter hour, and how the sun came through."""
    rows = sun_drops.slots(sun_drops.readings(weather), outage_starts, drop_starts, known)
    cloud, layers, outside, lost = {}, {}, {}, defaultdict(list)
    for r in sorted(weather, key=lambda r: r["time"]):
        outside.setdefault(int(r["time"] // SLOT) * SLOT, (r.get("precip_mm"), r.get("wind_kmh"), r.get("gust_kmh")))
        if r.get("cloud_pct") is not None:
            cloud.setdefault(int(r["time"] // SLOT) * SLOT, r["cloud_pct"])
            layers.setdefault(int(r["time"] // SLOT) * SLOT, r.get("layers"))
    for t, v in loss:
        lost[int(t // SLOT) * SLOT].append(v)
    for r in rows:
        got = lost.get(r["t"])
        r["cloud"], r["loss"] = cloud.get(r["t"]), round(sum(got) / len(got), 1) if got else None
        r["rain"], r["wind"], r["gust"] = outside.get(r["t"], (None, None, None))
        r["through"] = through_cloud(r["state"], r["cloud"], layers.get(r["t"]))
        r["doubt"] = bool(r["through"]) and r["through"] != "thin" and r["cloud"] > DOUBT_CLOUD
    return rows


def build(weather, outage_starts, drop_starts, loss, known=(), doubt=True):
    """weather: rows with "time" and the logged fields; loss: [(time, percent)]. doubt: also work the figures out without the
    flagged quarter hours."""
    rows = quarter_hours(weather, outage_starts, drop_starts, loss, known)
    day, night = ([r for r in rows if (r["state"] == "night") == dark] for dark in (False, True))
    of = lambda state, some=rows: [r for r in some if r["state"] == state]
    hours = defaultdict(list)
    for r in day:
        hours[datetime.fromtimestamp(r["t"]).hour].append(r)
    return {"conditions": {"sun": _figures(of("sun out")), "other": _figures(of("no direct sun")), "night": _figures(night)},
            "same_hours": {m: compare(rows, m) for m in MEASURES},
            "without_doubtful_sun": without_doubt(rows) if doubt else None,
            "by_sun": _bands(day, "solar", sun_drops.BANDS),
            "by_cloud": {"day": _bands(day, "cloud", CLOUD), "night": _bands(night, "cloud", CLOUD)},
            "by_hour": [{"hour": h, "sun": _figures(of("sun out", g)), "other": _figures(of("no direct sun", g))} for h, g in sorted(hours.items())],
            "slots": {k: [r[k] for r in rows] for k in ("t", "solar", "cloud", "drops", "outages", "loss", "doubt", "through", "rain", "wind")}
            | {"state": [{"sun out": "sun", "no direct sun": "other"}.get(r["state"], "night") for r in rows]}}


def fetch(net_id, network_filter, since, end, query):
    """(weather, outage starts, drop starts, loss, known causes), as `build` takes them. query: runs InfluxQL and returns rows
    with "time" in epoch seconds."""
    where = f"time > {int(since)}s AND time <= {int(end)}s AND {network_filter}"
    weather = query(f"SELECT {sun_drops.FIELDS}, cloud_pct, precip_mm, wind_kmh, gust_kmh FROM weather WHERE {where}")
    try:
        hours = {int(r["time"] // 3600): (r["low_pct"], r["mid_pct"], r["high_pct"])
                 for r in query(f"SELECT low_pct, mid_pct, high_pct FROM cloud_layers WHERE {where}") if r.get("low_pct") is not None}
    except Exception as e:
        logging.warning("sun figures: cloud layers unavailable: %s", e)
        hours = {}
    weather = [{**r, "layers": hours.get(int(r["time"] // 3600))} for r in weather]
    outages = [r["time"] - r["value"] for r in query(f"SELECT value FROM network_outage_duration WHERE {where}") if r.get("value") is not None]
    loss = [(r["time"], r["value"]) for r in query(f"SELECT value FROM packet_loss_percent WHERE {where}") if r.get("value") is not None]
    drops = [b["t"] for b in sun_drops.internet_drops(blipmon.load_blips(net_id, since), end)]
    return weather, outages, drops, loss, known_causes.load(since, end)


def began(net_id, query):
    """When this connection was first measured (epoch seconds), or None."""
    found = query(f"SELECT first(value) AS v FROM packet_loss_percent WHERE network_id = '{net_id}'")
    return int(found[0]["time"]) if found else None


def any_of(ids):
    return "(" + " OR ".join(f"network_id = '{n}'" for n in ids) + ")"


def report(net_id, network_filter, days, query, now=None, earlier=(), include_earlier=True):
    """earlier: network ids this same address had before (a changed router, or before the monitor was moved onto the modem). Their
    readings are added unless include_earlier is False; "earlier_until" says up to when the readings are theirs."""
    now = int(now or time.time())
    since = now - int(days * 86400)
    start = began(net_id, query) if earlier else None
    until = start if start and start > since else None
    ids = net_id
    if until and include_earlier:
        ids, network_filter = [net_id, *earlier], f"({network_filter} OR {any_of(earlier)})"
    weather, outages, drops, loss, known = fetch(ids, network_filter, since, now, query)
    return {"from": since, "to": now, "earlier_until": until, "earlier_included": bool(until and include_earlier),
            "behind_router": bool(until and netsetup.move_for(net_id)), "known": [{"start": int(p["start"]), "end": int(p["end"])} for p in known],
            **build(weather, outages, drops, loss, known)}
