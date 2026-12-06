#!/usr/bin/env python3
"""Day-by-day figures for the Outage Patterns page: outages by hour of each day, downtime, and each day's sunlight."""
import time
from datetime import datetime, timedelta, timezone

import weather_report

MIN_SUN_HOURS = 20      # hours with a sunlight figure before a day's total is comparable with other days


def _entries(log):
    for e in log:
        try:
            start = datetime.strptime(e["start"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
        except (KeyError, ValueError):
            continue
        yield start, e.get("seconds") or 0


def report(days=30, net_id=None, query=None, outage_log=None, now=None):
    """The last `days` local days, oldest first, starting no earlier than the first logged outage (before that, an empty day
    would look like a quiet one). A day is "complete" unless it is today or the day logging began. Downtime is the logged
    outage length, counted on the day the outage began."""
    import outage_diag
    from network_id import get_network_id
    net_id = net_id or get_network_id()
    now = now or time.time()
    found = list(_entries(outage_diag.load_log(net_id) if outage_log is None else outage_log))
    if not found:
        return {"days": []}
    today = datetime.fromtimestamp(now).date()
    began = datetime.fromtimestamp(min(t for t, _ in found)).date()
    first = max(began, today - timedelta(days=max(1, int(days)) - 1))
    rows = {}
    for i in range((today - first).days + 1):
        d = first + timedelta(days=i)
        rows[d] = {"date": d.isoformat(), "outages": [0] * 24, "total": 0, "downtime_s": 0, "complete": d not in (today, began),
                   "sun_kwh": None, "temp_f": None}
    if today in rows:
        hour = datetime.fromtimestamp(now).hour
        rows[today]["outages"][hour + 1:] = [None] * (23 - hour)
    for t, seconds in found:
        at = datetime.fromtimestamp(t)
        row = rows.get(at.date())
        if row and row["outages"][at.hour] is not None:
            row["outages"][at.hour] += 1
            row["total"] += 1
            row["downtime_s"] += round(seconds)
    since = datetime.combine(first, datetime.min.time()).timestamp()
    weather_rows, _, _ = weather_report._load(since - 1, net_id, query, [])
    sun, temp = {}, {}
    for r in weather_rows:
        d = datetime.fromtimestamp(r["time"]).date()
        if r.get("s") is not None:
            sun.setdefault(d, []).append(r["s"])
        if r.get("t") is not None:
            temp.setdefault(d, []).append(r["t"])
    for d, row in rows.items():
        if row["complete"] and len(sun.get(d, ())) >= MIN_SUN_HOURS:
            row["sun_kwh"] = round(sum(sun[d]) / 1000, 2)          # hourly mean W/m2 added up is Wh/m2
        if d in temp:
            row["temp_f"] = round(weather_report.c_to_f(sum(temp[d]) / len(temp[d])))
    return {"days": list(rows.values())}
