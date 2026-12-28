#!/usr/bin/env python3
"""The case file's sunlight pages: faults against sun and cloud (day and night apart), the same hours with and without sun, how firm
the link is, every day, and the hours when an inspection is most likely to find the fault. Figures come from sun_page.py, so they
match the Sun and Drops page."""
import csv
from collections import defaultdict
from datetime import datetime
from xml.sax.saxutils import escape

import blipmon
import netsetup
import sun_drops
import sun_page
from network_id import same_location_ids

LOOKBACK_DAYS = sun_drops.LOOKBACK_DAYS
EARLIER_DAYS = 90                             # how far back the readings of this address's earlier connections go
SLOT = sun_drops.SLOT
RUN_GAP_S, RUN_MIN_S = 900, 6 * 3600          # a long run: outages each beginning within 15 minutes of the one before, for 6 hours or more
WINDOW_H = 3                                  # hours in the inspection window
NAMES = {"drops": "Short drops", "outages": "Outages", "loss": "Packet loss"}
STATES = (("sun", "Sun out"), ("other", "No direct sun"), ("night", "Night"))
stamp = lambda t: f"{datetime.fromtimestamp(t):%Y-%m-%d %H:%M}"
clock = lambda h: f"{h % 24:02d}:00"


def long_runs(starts):
    """[(first, last)] of unbroken runs of outages, which are one lasting fault rather than many separate ones."""
    runs = []
    for t in sorted(starts):
        if runs and t - runs[-1][1] <= RUN_GAP_S:
            runs[-1][1] = t
        else:
            runs.append([t, t])
    return [(a, b) for a, b in runs if b - a >= RUN_MIN_S]


def _figures(rows):
    return {**sun_page._figures(rows), "days": len({datetime.fromtimestamp(r["t"]).date() for r in rows}),
            "drops_count": sum(r["drops"] for r in rows), "outages_count": sum(r["outages"] for r in rows)}


def _days(rows):
    days = defaultdict(list)
    for r in rows:
        days[f"{datetime.fromtimestamp(r['t']):%Y-%m-%d}"].append(r)
    out = []
    for day, g in sorted(days.items()):
        light = [r for r in g if r["state"] != "night"]
        cloud = sorted(r["cloud"] for r in light if r["cloud"] is not None)
        count = lambda key, state: sum(r[key] for r in g if r["state"] == state)
        out.append({"date": day, "daylight_hours": round(len(light) / 4, 1), "sun_out_hours": round(sum(r["state"] == "sun" for r in g) / 4, 1),
                    "sun_through_cloud_hours": round(sum(bool(r["through"]) for r in g) / 4, 1),
                    "median_daylight_cloud_percent": cloud[len(cloud) // 2] if cloud else None,
                    **{f"{key}_{state}": count(key, state) for key in ("drops", "outages") for state, _ in STATES}})
    return out


def inspection(rows, same_hours, provider=""):
    """The three daylight hours with the most short drops while the sun was out, and what to ask for. None unless short drops or
    outages were clearly more frequent in the sun at the same hours of the day (the whole likely range above 1)."""
    if not any((same_hours[k]["low"] or 0) > 1 for k in ("drops", "outages")):
        return None
    hour = lambda r: datetime.fromtimestamp(r["t"]).hour
    best = None
    for h in range(24 - WINDOW_H + 1):
        inside = [r for r in rows if h <= hour(r) < h + WINDOW_H]
        sun, other = ([r for r in inside if r["state"] == s] for s in ("sun", "other"))
        if len(sun) * SLOT / 3600 >= sun_drops.MIN_HOURS:
            f = _figures(sun)
            if best is None or (f["drops"], f["outages"]) > (best[1]["drops"], best[1]["outages"]):
                best = (h, f, _figures(other) if other else None, sun)
    if best is None or not best[1]["drops_count"]:
        return None
    h, sun, other, rows_sun = best
    days = defaultdict(list)
    for r in rows_sun:
        days[datetime.fromtimestamp(r["t"]).date()].append(r)
    days = [g for g in days.values() if len(g) >= sun_drops.MIN_DAY_SLOTS]
    a, b = clock(h), clock(h + WINDOW_H)
    seen = sum(any(r["drops"] or r["outages"] for r in g) for g in days)
    versus = f", against {other['drops']} without direct sun at the same hours" if other and not other["little_data"] else ""
    requests = [
        f"Inspect the outdoor plant serving this address (the drop cable, tap, connectors, splices, amplifiers and node) on a clear day between {a} "
        f"and {b}, while the fault is likely to be happening. In those hours the monitor recorded {sun['drops']} short drops an hour with the sun "
        f"out{versus}. This is a request to check outdoor equipment, not the signal inside the home. A visit in the evening or on an overcast day "
        "may find nothing wrong.",
        "Measure downstream and upstream signal levels, noise and error counts at the tap and node during that visit, and compare them with "
        "readings taken after dark. If they change with the sun, trace and replace the part responsible.",
        f"Review {provider or 'the provider'}'s own recorded signal, noise and error history for this node against the times in this file, and say "
        f"whether other addresses on it also get worse between {a} and {b} on clear days."]
    return {"from": a, "to": b, "with_sun": sun, "without_sun": other, "days_with_sun_in_those_hours": len(days), "of_which_had_faults": seen,
            "requests": requests}


def _firmness(data):
    """The conditions and same-hours comparison of some readings, and the comparison again without long runs of outages."""
    weather, outages, drops, loss, known = data
    d = sun_page.build(weather, outages, drops, loss, known, doubt=False)
    runs = long_runs(outages)
    without = sun_page.build(weather, outages, drops, loss, [*known, *({"start": a, "end": b + 1} for a, b in runs)], doubt=False) if runs else d
    return {"conditions": d["conditions"], "same_hours_times_as_high_in_sun": d["same_hours"], "leaving_out_long_runs": without["same_hours"],
            "long_runs_of_outages": [{"from": stamp(a), "to": stamp(b)} for a, b in runs]}


def before(net_id, since, end, query):
    """The same comparison over the readings this address's earlier connections left (a changed router, or before the monitor was
    moved onto the gateway), and over those and the present ones together. None when there are none in daylight."""
    ids = [n for n in same_location_ids(net_id) if n != net_id]
    start = end - EARLIER_DAYS * 86400
    if not ids or start >= since:
        return None
    old = sun_page.fetch(ids, sun_page.any_of(ids), start, since, query)
    read = sun_drops.readings(old[0])
    if not any(r["state"] != "night" for r in read):
        return None
    first = max(start, read[0]["time"] // SLOT * SLOT)
    blips = [b for b in blipmon.load_blips(ids, start) if b.get("target") == "internet" and b["t"] < since]
    confirmed = min((b["t"] for b in blips if b.get("confirmed") is True), default=None)
    unconfirmed = [b["t"] for b in blips if "confirmed" not in b]
    return {"from": stamp(first), "to": stamp(since), "through_the_customers_router": bool(netsetup.move_for(net_id)),
            "short_drops_confirmed_by_a_second_server_since": stamp(confirmed) if confirmed and unconfirmed else None,
            "earlier": _firmness(old),
            "together": _firmness(sun_page.fetch([net_id, *ids], sun_page.any_of([net_id, *ids]), start, end, query))}


def gather(net_id, since, end, query, provider=""):
    """This connection over the case's period, or the LOOKBACK_DAYS before its end if that is longer (it starts later if sunlight or
    the connection was not recorded that far back). None without readings in daylight."""
    since = min(since, end - LOOKBACK_DAYS * 86400)
    weather, outages, drops, loss, known = sun_page.fetch(net_id, f"network_id = '{net_id}'", since, end, query)
    read = sun_drops.readings(weather)
    if not any(r["state"] != "night" for r in read):
        return None
    since = max(since, read[0]["time"] // SLOT * SLOT)
    d = sun_page.build(weather, outages, drops, loss, known)
    if not d["slots"]["t"]:
        return None
    rows = [dict(zip(d["slots"], v)) for v in zip(*d["slots"].values())]
    of = lambda state: [r for r in rows if r["state"] == state]
    day, night = [r for r in rows if r["state"] != "night"], of("night")
    named = lambda groups: [{"label": label, **_figures(g)} for label, g in groups if g]
    band = lambda some, key, bands: named(sun_page.split(some, key, bands))
    hours = defaultdict(list)
    for r in day:
        hours[datetime.fromtimestamp(r["t"]).hour].append(r)
    runs = [(a, b) for a, b in long_runs(outages) if b >= since]
    without = sun_page.build(weather, outages, drops, loss, [*known, *({"start": a, "end": b + 1} for a, b in runs)], doubt=False) if runs else None
    return {"from": stamp(since), "to": stamp(end),
            "by_condition": named([(label, of(s)) for s, label in STATES]), "by_strength": band(day, "solar", sun_drops.BANDS),
            "cloud_by_day": band(day, "cloud", sun_page.CLOUD), "cloud_at_night": band(night, "cloud", sun_page.CLOUD),
            "by_hour": [{"hour": clock(h), **{name: _figures([r for r in g if r["state"] == s]) for s, name in (("sun", "sun_out"), ("other", "no_direct_sun"))}}
                        for h, g in sorted(hours.items())],
            "same_hours_times_as_high_in_sun": d["same_hours"],
            "long_runs_of_outages": [{"from": stamp(a), "to": stamp(b)} for a, b in runs],
            "same_hours_leaving_out_long_runs": without["same_hours"] if without else None,
            "leaving_out_doubtful_sun": d["without_doubtful_sun"],
            "conditions_leaving_out_long_runs": without["conditions"] if without else None,
            "by_day": _days(rows), "inspection": inspection(rows, d["same_hours"], provider), "before": before(net_id, since, end, query), "quarter_hours": rows}


def facts(sun):
    """What the AI is given: everything but the quarter hours."""
    return {k: v for k, v in sun.items() if k != "quarter_hours"} if sun else sun


def write_csv(stem, sun):
    """<stem>-sunlight.csv, every quarter hour behind the figures; returns its path."""
    path = f"{stem}-sunlight.csv"
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["quarter_hour_local", "condition", "sunlight_w_m2", "cloud_percent", "short_drops_begun", "outages_begun", "packet_loss_percent", "sun_out_but_over_80_percent_cloud", "sun_through_cloud"])
        names = dict(STATES)
        w.writerows([stamp(r["t"]), names[r["state"]], r["solar"], r["cloud"], r["drops"], r["outages"], r["loss"], "yes" if r["doubt"] else "", r["through"] or ""] for r in sun["quarter_hours"])
    return path


# --------------------------------------------------------------------- the PDF
MAPS = (("Sunlight", "solar", "#d28e05", ((1, 0.18, "under 50"), (50, 0.4, "50-150"), (150, 0.68, "150-300"), (300, 1, "300+ W/m²"))),
        ("Cloud cover", "cloud", "#5d6b7a", ((0, 0.1, "to 20%"), (20.01, 0.35, "to 50%"), (50.01, 0.62, "to 80%"), (80.01, 1, "over 80%"))),
        ("Short drops", "drops", "#2a78d6", ((1, 0.25, "1-9"), (10, 0.45, "10-29"), (30, 0.7, "30-79"), (80, 1, "80+"))),
        ("Outages", "outages", "#2a78d6", ((1, 0.25, "1"), (2, 0.45, "2-3"), (4, 0.7, "4-6"), (7, 1, "7+"))))


def maps(rows, width=490):
    """Day-by-hour maps on one grid, two across: sunlight and cloud above, short drops and outages below."""
    from reportlab.graphics.shapes import Drawing, Rect, String
    from reportlab.lib import colors
    cells, days = defaultdict(list), []
    for r in rows:
        t = datetime.fromtimestamp(r["t"])
        if not days or days[-1] != t.date():
            days.append(t.date())
        cells[t.date(), t.hour].append(r)
    grey, none = colors.HexColor("#6b6a66"), colors.HexColor("#efeee9")
    rh, left, gap, top, foot = 7.5, 34, 14, 24, 18
    block, wide = top + rh * len(days) + foot, (width - gap) / 2
    cw = (wide - left) / 24
    dr = Drawing(width, 2 * block)

    def tint(colour, a):
        c = colors.HexColor(colour)
        return colors.Color(*(1 - a * (1 - x) for x in (c.red, c.green, c.blue)))

    for i, (title, key, colour, steps) in enumerate(MAPS):
        x0, y0 = (i % 2) * (wide + gap), (2 - i // 2) * block
        dr.add(String(x0, y0 - 9, title, fontName="Helvetica-Bold", fontSize=8.5))
        for h in range(0, 24, 6):
            dr.add(String(x0 + left + h * cw, y0 - 19, clock(h), fontSize=6, fillColor=grey))
        for n, day in enumerate(reversed(days)):
            y = y0 - top - (n + 1) * rh
            dr.add(String(x0, y + 1.6, f"{day:%b} {day.day}", fontSize=6, fillColor=grey))
            for h in range(24):
                v = [r[key] for r in cells.get((day, h), []) if r[key] is not None]
                if not v:
                    continue
                v = sum(v) if key in ("drops", "outages") else sum(v) / len(v)
                a = next((a for low, a, _ in reversed(steps) if v >= low), None)
                dr.add(Rect(x0 + left + h * cw, y, cw - 0.7, rh - 0.7, strokeColor=None, fillColor=tint(colour, a) if a else none))
                if key == "solar" and any(r["doubt"] for r in cells[day, h]):
                    dr.add(Rect(x0 + left + h * cw + cw / 2 - 1.4, y + rh / 2 - 1.4, 2, 2, strokeColor=None, fillColor=colors.black))
        x, y = x0 + left, y0 - top - rh * len(days) - 10
        for a, name in ([] if key == "cloud" else [(None, "none")]) + [(a, name) for _, a, name in steps]:
            dr.add(Rect(x, y, 6, 6, strokeColor=None, fillColor=tint(colour, a) if a else none))
            dr.add(String(x + 8, y + 0.7, name, fontSize=6, fillColor=grey))
            x += 14 + 3.3 * len(name)
    return dr


HEAD = ["CONDITION", "HOURS", "DAYS", "OUTAGES", "OUTAGES\nPER HOUR", "SHORT\nDROPS", "DROPS\nPER HOUR", "PACKET\nLOSS"]
WIDTHS = [2.1, 0.6, 0.55, 0.75, 0.75, 0.65, 0.75, 0.65]
show = lambda v, unit="": "-" if v is None else f"{v}{unit}"


def _cells(f):
    return [f["hours"], f["days"], f["outages_count"], show(f["outages"]), f["drops_count"], show(f["drops"]), show(f["loss"], "%")]


def _firm(x):
    if x["times"] is None:
        return ["-", "-", "Not enough to compare"]
    if x["low"] is None:
        return [f"{x['times']} times", "-", "Under 7 days: too few to say how firm it is"]
    says = "Higher in the sun" if x["low"] > 1 else "Lower in the sun" if x["high"] < 1 else "Not settled: the range includes no difference"
    return [f"{x['times']} times", f"{x['low']} to {x['high']} times", says]


def sections(sun, section, kit):
    """Adds the pages through casechecks' `section(title, note, head, rows, widths)`, which returns the flowables it stored."""
    from reportlab.platypus import KeepTogether, Paragraph, Spacer
    same = sun["same_hours_times_as_high_in_sun"]
    doubt = sun["leaving_out_doubtful_sun"]
    section("Sunlight and drops", f"From {sun['from']} to {sun['to']}, which can be longer than this report's period so that enough days are "
            "compared; periods with a known cause are left out. Rates are per hour spent in each condition, so a condition that lasted longer "
            "does not look worse. Sun out means a direct beam of 120 W/m² or more. Packet loss is the average of the 5-minute checks and counts those "
            "made during an outage as 100%."
            + (f" Comparing daylight at the same hours of the day, short drops were {same['drops']['times']} times as frequent with the sun out." if same["drops"]["times"] else "")
            + " Sunlight and cloud are weather-model estimates for the area. This shows when the faults happen, not what causes them; equipment that "
            "is affected by heating in the sun is one possible explanation worth checking.", HEAD,
            [[r["label"], *_cells(r)] for r in sun["by_condition"]] + [[f"Daylight, {r['label'][0].lower()}{r['label'][1:]}", *_cells(r)] for r in sun["by_strength"]], WIDTHS)
    made = section("Sunlight, cloud and faults, hour by hour", "Each row is a day, newest first; each column is an hour, in local time. The maps line up, so the "
                   "same square is the same hour on each. Blank squares were not recorded or are left out."
                   + (" A black dot marks an hour that counts as sun out although cloud cover was over 80% and not just thin high cloud: the two estimates disagree there." if doubt else ""), [""], [[""]], [6.8])
    made[:] = [KeepTogether([*made[:2], Spacer(1, 4), maps(sun["quarter_hours"])])]
    section("Cloud cover by day and at night", "The same cloud cover, with and without daylight. If a clear sky by itself went with the faults, clear nights would "
            "look like clear days.", HEAD, [[f"{when}, {r['label'][0].lower()}{r['label'][1:]}", *_cells(r)] for when, key in (("Day", "cloud_by_day"), ("Night", "cloud_at_night")) for r in sun[key]], WIDTHS)
    pair = lambda h, k, unit="": [show(h["sun_out"][k], unit), show(h["no_direct_sun"][k], unit)]
    section("The same hour with and without sun", "Daylight only. Each hour of the day is compared only with itself, so that a busy time of day cannot pass for an effect of "
            "the sun. SUN is with the sun out, NONE is without direct sun. * rests on under 5 hours.",
            ["HOUR", "HOURS\nSUN", "HOURS\nNONE", "DROPS/H\nSUN", "DROPS/H\nNONE", "OUTAGES/H\nSUN", "OUTAGES/H\nNONE", "LOSS\nSUN", "LOSS\nNONE"],
            [[h["hour"], *(f"{h[k]['hours']}{'*' if h[k]['little_data'] else ''}" for k in ("sun_out", "no_direct_sun")), *pair(h, "drops"), *pair(h, "outages"), *pair(h, "loss", "%")]
             for h in sun["by_hour"]], [0.6, 0.7, 0.7, 0.75, 0.75, 0.85, 0.85, 0.8, 0.8])
    left_out = sun["same_hours_leaving_out_long_runs"]
    runs = "; ".join(f"{r['from']} to {r['to']}" for r in sun["long_runs_of_outages"])
    section("How firm the link with sunlight is", "How many times as high each figure was with the sun out as without, at the same hours of the day. The likely range is where 95% of "
            f"results fall when whole days are redrawn at random ({sun_page.RESAMPLES} times). A range that stays above 1 is unlikely to be chance."
            + (f" The second set leaves out long unbroken runs of outages, which are one lasting fault rather than many: outages each beginning within 15 minutes of the one "
               f"before, for 6 hours or more ({runs}). Both sets are given so that neither is hidden." if left_out else "")
            + (f" The set without doubtful sun leaves out {doubt['hours']} hours that count as sun out although cloud cover was over {doubt['cloud_over']}% and not just thin high cloud. Sunlight and cloud "
               "are separate estimates and disagree there. All other tables count those hours as sun out." if doubt else ""),
            ["MEASURE", "IN THE SUN", "LIKELY RANGE", "WHAT IT SAYS"],
            [[name, *_firm(same[k])] for k, name in NAMES.items()] + ([[f"{name}, without long runs", *_firm(left_out[k])] for k, name in NAMES.items()] if left_out else [])
            + ([[f"{name}, without doubtful sun", *_firm(doubt["same_hours"][k])] for k, name in NAMES.items()] if doubt else []),
            [2.1, 1.0, 1.4, 2.3])
    b = sun["before"]
    if b:
        now = {"conditions": {"sun": None}, "same_hours_times_as_high_in_sun": same, "leaving_out_long_runs": left_out or same}
        by = {r["label"]: r for r in sun["by_condition"]}
        now["conditions"] = {s: by.get(label, {}) for s, label in STATES}
        times = lambda x: "-" if x["times"] is None else f"{x['times']}" + (f" ({x['low']} to {x['high']})" if x["low"] is not None else "")
        rows = [[f"{name}, {which}", *(show(f["conditions"][s].get(k), "%" if k == "loss" else "") for s, _ in STATES),
                 times(f["same_hours_times_as_high_in_sun"][k]), times(f["leaving_out_long_runs"][k])]
                for k, name in NAMES.items() for which, f in (("earlier", b["earlier"]), ("now", now), ("together", b["together"]))]
        runs = "; ".join(f"{r['from']} to {r['to']}" for r in b["together"]["long_runs_of_outages"])
        section("Earlier readings at this address", f"EARLIER is {b['from']} to {b['to']}, "
                + ("measured through the customer's own router, before the monitor was moved onto the gateway, so equipment of the customer's was in the path then. "
                   if b["through_the_customers_router"] else "measured over an earlier connection at this address. ")
                + "NOW is the period of the tables above, which use none of these readings. Outages and short drops are per hour; packet loss is the average. "
                "SAME HOURS is how many times as high the figure was with the sun out as without, at the same hours of the day, with the likely range."
                + (f" The last column leaves out long unbroken runs of outages ({runs})." if runs else "")
                + (f" Short drops before {b['short_drops_confirmed_by_a_second_server_since']} were not yet checked against a second server."
                   if b["short_drops_confirmed_by_a_second_server_since"] else ""),
                ["MEASURE", "SUN OUT", "NO DIRECT\nSUN", "NIGHT", "SAME HOURS:\nTIMES AS HIGH", "WITHOUT\nLONG RUNS"], rows, [1.9, 0.75, 0.85, 0.7, 1.3, 1.3])
    section("Sunlight day by day", "Faults begun with the sun out / in daylight without direct sun / at night. SUN THROUGH CLOUD is time with the sun out while more than half the sky was covered, "
            "by thin or broken cloud.",
            ["DATE", "DAYLIGHT", "SUN OUT", "SUN THROUGH\nCLOUD", "MEDIAN\nCLOUD", "OUTAGES", "SHORT DROPS"],
            [[r["date"], f"{r['daylight_hours']} h", f"{r['sun_out_hours']} h", f"{r['sun_through_cloud_hours']} h", show(r["median_daylight_cloud_percent"], "%"),
              *(" / ".join(str(r[f"{k}_{s}"]) for s, _ in STATES) for k in ("outages", "drops"))] for r in sun["by_day"]], [1.05, 0.85, 0.8, 1.05, 0.8, 1.05, 1.2])
    i = sun["inspection"]
    if i:
        made = section("When an inspection is most likely to find the fault", f"The three daylight hours with the most short drops while the sun was out are {i['from']} to {i['to']}. "
                       f"On {i['of_which_had_faults']} of the {i['days_with_sun_in_those_hours']} days with at least an hour of sun in them, a short drop or an outage began in that sun.", HEAD,
                       [[f"{i['from']} to {i['to']}, {label}", *_cells(i[k])] for k, label in (("with_sun", "sun out"), ("without_sun", "no direct sun")) if i[k]], WIDTHS)
        made.append(KeepTogether([Spacer(1, 5), Paragraph("What to check in those hours:", kit.B)] + [Paragraph("&bull; " + escape(x), kit.B) for x in i["requests"]]))


TITLES = ("Sunlight and drops", "Sunlight, cloud and faults, hour by hour", "Cloud cover by day and at night", "The same hour with and without sun",
          "How firm the link with sunlight is", "Earlier readings at this address", "Sunlight day by day", "When an inspection is most likely to find the fault")
