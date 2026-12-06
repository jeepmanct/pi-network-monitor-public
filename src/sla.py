#!/usr/bin/env python3
"""Service-credit calculator. Many business plans (and some residential ones)
promise a monthly uptime and owe a credit when it isn't met. Given the price,
the promised uptime and the credit tiers from your contract, this turns the
monitor's outage record into a month-by-month availability figure and the
credit you can ask for.

Per location, in netsettings:  sla = {"price": 79.99, "target_pct": 99.9,
                                       "tiers": [{"below_pct": 99.9, "credit_pct": 5}, ...]}
The tier text form is "99.9=5, 99=10, 95=25": below 99.9% uptime credit 5% of the
monthly price, below 99% credit 10%, and so on (the largest applicable credit wins).

Honest limits: availability is measured by the Pi pinging a public server, so it
can include faults in your own equipment; the figure is only as complete as the
monitor's coverage of the month, which is reported alongside.
"""
import calendar
import time
from datetime import datetime

import blipmon
import evidence
import netsettings
from network_id import get_network_id


def parse_tiers(value):
    """'99.9=5, 99=10' (or a list of dicts) -> sorted list of {"below_pct", "credit_pct"}."""
    tiers = []
    if isinstance(value, str):
        for part in value.replace(";", ",").split(","):
            part = part.strip()
            if not part:
                continue
            if "=" not in part:
                raise ValueError(f"tier '{part}': use below_percent=credit_percent, like 99.9=5")
            a, b = part.split("=", 1)
            tiers.append({"below_pct": float(a), "credit_pct": float(b)})
    else:
        tiers = [{"below_pct": float(t["below_pct"]), "credit_pct": float(t["credit_pct"])} for t in (value or [])]
    for t in tiers:
        if not (0 < t["below_pct"] <= 100) or not (0 < t["credit_pct"] <= 100):
            raise ValueError("tier percentages must be between 0 and 100")
    return sorted(tiers, key=lambda t: -t["below_pct"])


def tiers_text(tiers):
    return ", ".join(f"{t['below_pct']:g}={t['credit_pct']:g}" for t in tiers)


def month_bounds(year, month, now=None):
    """(start_ts, end_ts, partial) for a local calendar month; end is capped at `now` for the current month."""
    now = now or time.time()
    start = datetime(year, month, 1).astimezone().timestamp()
    ny, nm = (year + 1, 1) if month == 12 else (year, month + 1)
    end = datetime(ny, nm, 1).astimezone().timestamp()
    return start, min(end, now), end > now


def credit_for(availability, tiers, price):
    """(credit_pct, amount) from the tiers; (0, 0) if availability meets every tier."""
    best = max((t["credit_pct"] for t in tiers if availability < t["below_pct"]), default=0)
    return best, round(price * best / 100, 2)


def _influx_rows(sql):
    r = evidence._query(sql)
    return r


def compute(year, month, net_id=None, now=None, query=None, blips=None, interval=None):
    nid = net_id or get_network_id()
    now = now or time.time()
    query = query or _influx_rows
    cfg = netsettings.get(nid).get("sla") or {}
    price, target = float(cfg.get("price") or 0), float(cfg.get("target_pct") or 99.9)
    tiers = parse_tiers(cfg.get("tiers"))
    start, end, partial = month_bounds(year, month, now)
    span = max(end - start, 1)
    interval = interval or evidence.timer_seconds("netcheck", 60)
    scope = f"time >= {int(start)}s AND time < {int(end)}s AND (network_id = '{nid}' OR network_id = '')"
    samples = (query(f"SELECT count(value) AS v FROM network_up WHERE {scope}") or [{}])[0].get("v") or 0
    covered = min(span, samples * interval)
    outages = [(r["time"] - r["value"], r["time"], r["value"]) for r in query(f"SELECT value FROM network_outage_duration WHERE {scope}")]
    down_out = sum(o[2] for o in outages)
    drops = blips if blips is not None else [b for b in blipmon.load_blips(nid, start) if b["target"] == "internet" and blipmon.trusted(b) and b["t"] < end]
    down_drops = sum(b["seconds"] for b in drops
                     if not any(s - 5 <= b["t"] <= e + 5 for s, e, _ in outages))          # a drop inside an outage is already counted
    basis = covered if covered else span
    avail = 100 * (1 - down_out / basis) if samples else None
    avail_all = 100 * (1 - (down_out + down_drops) / basis) if samples else None
    pct, amount = credit_for(avail, tiers, price) if avail is not None else (0, 0)
    return {"year": year, "month": month, "label": f"{calendar.month_name[month]} {year}", "partial": partial, "network_id": nid,
            "coverage_pct": round(100 * covered / span, 1), "outages": len(outages), "downtime_seconds": round(down_out),
            "short_drop_seconds": round(down_drops), "availability_pct": None if avail is None else round(avail, 3),
            "availability_incl_drops_pct": None if avail_all is None else round(avail_all, 3), "target_pct": target,
            "breach": bool(avail is not None and avail < target), "price": price, "tiers": tiers,
            "credit_pct": pct, "credit_amount": amount,
            "pro_rata_amount": round(price * down_out / span, 2) if price else 0}


def recent(months=3, net_id=None, now=None, **kw):
    now = now or time.time()
    d = datetime.fromtimestamp(now).astimezone()
    out, y, m = [], d.year, d.month
    for _ in range(months):
        out.append(compute(y, m, net_id, now=now, **kw))
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return out


def describe(r):
    """One plain sentence about a month's result."""
    if r["availability_pct"] is None:
        return f"{r['label']}: no measurements."
    s = (f"{r['label']}: {r['availability_pct']:.3f}% available ({r['outages']} outage{'s' if r['outages'] != 1 else ''}, "
         f"{r['downtime_seconds'] / 60:.0f} min down; monitoring covered {r['coverage_pct']:.0f}% of the period)")
    if r["breach"]:
        s += f", below the promised {r['target_pct']:g}%"
        if r["price"]:
            s += (f". Credit under your tiers: {r['credit_pct']:g}% = ${r['credit_amount']:.2f}" if r["credit_pct"]
                  else f". No tier applies. Pro-rata for the downtime: ${r['pro_rata_amount']:.2f}")
    else:
        s += f", meeting the promised {r['target_pct']:g}%"
    return s + "."
