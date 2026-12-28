#!/usr/bin/env python3
"""The case file's cross-checks: that no single server was the problem, what else failed at the same moments, and what is
known about the customer's own equipment. Everything is read from stored data; nothing is measured here."""
import bisect
import logging
import statistics
from datetime import datetime

import config
import evidence
import hop_loss
import known_causes
import insights
import sun_drops
import weather as wx
import web_check
import netsetup
from network_id import influx_scope, same_location_ids
from spans import within

SLACK_S = 30                 # a check this close to an outage or drop counts as taken during it
LINK_NEAR_S = 300            # a cable-link change this close to an outage is called out beside it
WEATHER_NEAR_S = 1200        # weather is logged every 15 minutes
CLUSTERS_SHOWN = 5
OTHER_CHECKS = (("dns_resolver_up", "DNS lookups"), ("http_check_up", "Website loads"), ("service_up", "Service connections"))
LINK_NOTE = ("A link change means the Ethernet connection between the monitor and the device it is plugged into went down or "
             "came back. A modem restarting would do that, but so would a cable being moved: the data cannot tell which.")


def method_text(w=netsetup.UNSET):
    second = config.get("PING_TARGET_2", "1.1.1.1")
    traffic = (config.get("TRAFFIC_PROBES", "on") or "").strip().lower() != "off"
    return (f"No single server decides a result. Outages are detected by pinging {config.PING_TARGET} and {second} every minute; while one is "
            f"in progress the {w.gw} and several public addresses are pinged too. Once a second the monitor pings the {w.gw}, the provider's "
            f"router nearest to it that answers pings, a router deeper in the provider's network, the provider's own DNS server, "
            f"{config.PING_TARGET} and {second}"
            + (f", and opens an ordinary TCP connection to {config.PING_TARGET} port 443 and makes an ordinary DNS lookup at {second}" if traffic else "")
            + f". A short drop is two or more pings in a row to {config.PING_TARGET} without a reply within one second, and counts only when "
            f"{second} also lost packets for at least half of it. Every 5 minutes the {w.gw}, the provider's first routers and the servers "
            f"{', '.join(hop_loss.destinations())} are pinged 20 times each at the same moment, and every 10 minutes the route is traced with "
            f"10 probes per hop. A burst taken as a drop begins pings the same addresses 8 times in 2 seconds, makes TCP connections to "
            f"{', '.join(web_check.TCP_TARGETS)} and requests web pages from {', '.join(h for h, _ in web_check.HTTPS_TARGETS)}. "
            f"Packet headers from the minutes around each drop are captured and kept.")


def per_server(probes):
    """Average loss to each destination over the bursts taken during drops."""
    by = {}
    for p in probes:
        for x in p.get("dests", []):
            by.setdefault(x["ip"], []).append(x["loss"])
    return [{"server": ip, "bursts": len(v), "bursts_with_loss": sum(1 for x in v if x > 0), "average_loss_percent": round(sum(v) / len(v), 1)}
            for ip, v in by.items()]


def web_results(probes):
    by = {}
    for p in probes:
        for w in p.get("web") or []:
            r = by.setdefault((w["kind"], w["target"]), [0, 0])
            r[0] += not w["ok"]
            r[1] += 1
    return [{"check": f"{'TCP connection' if kind == 'tcp' else 'Web page'}: {target}", "failed": f, "tried": n} for (kind, target), (f, n) in by.items()]


def during(samples, windows):
    """How often a check failed during outages and drops, and at other times. `samples` is [(epoch, ok_value)]."""
    out = {"during_failed": 0, "during_tried": 0, "other_failed": 0, "other_tried": 0}
    hit = within(windows, SLACK_S)
    for t, ok in samples:
        k = "during" if hit(t) else "other"
        out[f"{k}_tried"] += 1
        out[f"{k}_failed"] += ok < 1
    for k in ("during", "other"):
        out[f"{k}_failed_percent"] = round(100 * out[f"{k}_failed"] / out[f"{k}_tried"], 1) if out[f"{k}_tried"] else None
    return out


LENGTHS = ((10, "under 10 seconds"), (30, "10 to 29 seconds"), (60, "30 to 59 seconds"), (300, "1 to 5 minutes"),
           (float("inf"), "5 minutes or more"))
WEEKDAY_MIN_DAYS = 14        # over less than this, one bad day would look like a weekly pattern


def _tally(outages, drops, key):
    """Outages and short drops grouped by key(epoch), in key order."""
    out = {}
    row = lambda k: out.setdefault(k, {"outages": 0, "outage_seconds": 0, "drops": 0, "drop_seconds": 0})
    for o in outages:
        r = row(key(o["start"].timestamp()))
        r["outages"] += 1
        r["outage_seconds"] += o["seconds"]
    for b in drops:
        r = row(key(b["t"]))
        r["drops"] += 1
        r["drop_seconds"] += b["seconds"]
    return [(k, {**v, "outage_seconds": round(v["outage_seconds"]), "drop_seconds": round(v["drop_seconds"])}) for k, v in sorted(out.items())]


def timing(d):
    """When it happens and how long it lasts: by hour, by day, by length, in bursts, and by weekday over a long enough period."""
    outages, drops = d["outages"], d.get("drop_list") or []
    at = datetime.fromtimestamp
    lengths = []
    low = 0
    for high, label in LENGTHS:
        o = sum(1 for x in outages if low <= x["seconds"] < high)
        s = sum(1 for x in drops if low <= x["seconds"] < high)
        if o or s:
            lengths.append({"length": label, "outages": o, "short_drops": s})
        low = high
    weekdays = _tally(outages, drops, lambda t: at(t).weekday()) if d["end_ts"] - d["since_ts"] >= WEEKDAY_MIN_DAYS * 86400 else []
    return {"by_hour": [{"hour": f"{h:02d}:00", **v} for h, v in _tally(outages, drops, lambda t: at(t).hour)],
            "by_day": [{"date": k, **v} for k, v in _tally(outages, drops, lambda t: f"{at(t):%Y-%m-%d}")],
            "by_weekday": [{"day": ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")[k], **v} for k, v in weekdays],
            "by_length": lengths,
            "bursts": [{"start": f"{at(b['t']):%Y-%m-%d %H:%M}", "lasted_seconds": b["seconds"], "drops": b["drops"],
                        "seconds_dropped": round(b["lost_seconds"])} for b in insights.drop_bursts(drops)]}


def _conditions(rows):
    if not rows:
        return None
    mid = lambda xs: round(statistics.median(xs)) if xs else None
    return {"temp_f": mid([r["temp_c"] * 9 / 5 + 32 for r in rows]), "humidity_pct": mid([r["humidity_pct"] for r in rows]),
            "wind_mph": mid([(r.get("wind_kmh") or 0) * 0.621 for r in rows]),
            "rain_share_pct": round(100 * sum((r.get("precip_mm") or 0) > 0 for r in rows) / len(rows)), "readings": len(rows),
            **_sunshine(rows)}


def _sunshine(rows):
    """Cloud cover, and how much of the time was night or (in daylight) sun out. None where sunshine was not logged."""
    share = lambda part, whole: round(100 * len(part) / len(whole)) if whole else None
    states = [s for s in (wx.sun_state(r.get("direct_wm2"), r.get("is_day")) for r in rows) if s]
    day = [s for s in states if s != "night"]
    clouds = [r["cloud_pct"] for r in rows if r.get("cloud_pct") is not None]
    return {"cloud_pct": round(statistics.median(clouds)) if clouds else None,
            "night_share_pct": share([s for s in states if s == "night"], states),
            "sun_out_share_pct": share([s for s in day if s == "sun out"], day)}


def weather(readings, outages, drops):
    """The weather at the start of each outage and short drop beside the whole period's, and each day's range.
    `readings` are logged weather rows with an epoch "time"."""
    readings = sorted((r for r in readings if r.get("temp_c") is not None and r.get("humidity_pct") is not None), key=lambda r: r["time"])
    if not readings:
        return None
    times = [r["time"] for r in readings]
    starts = [o["start"].timestamp() for o in outages] + [b["t"] for b in drops]
    at_events = []
    for t in starts:
        i = bisect.bisect_left(times, t)
        near = min(readings[max(0, i - 1):i + 1], key=lambda r: abs(r["time"] - t))
        if abs(near["time"] - t) <= WEATHER_NEAR_S:
            at_events.append(near)
    count = _tally(outages, drops, lambda t: f"{datetime.fromtimestamp(t):%Y-%m-%d}")
    count = dict(count)
    days = {}
    for r in readings:
        days.setdefault(f"{datetime.fromtimestamp(r['time']):%Y-%m-%d}", []).append(r)
    daily = [{"date": day, "low_f": round(min(r["temp_c"] for r in rows) * 9 / 5 + 32),
              "high_f": round(max(r["temp_c"] for r in rows) * 9 / 5 + 32),
              "max_wind_mph": round(max(r.get("wind_kmh") or 0 for r in rows) * 0.621),
              "readings_with_rain": sum((r.get("precip_mm") or 0) > 0 for r in rows),
              "outages": count.get(day, {}).get("outages", 0), "drops": count.get(day, {}).get("drops", 0)} for day, rows in sorted(days.items())]
    return {"at_events": _conditions(at_events), "whole_period": _conditions(readings), "events_with_weather": len(at_events),
            "events": len(starts), "by_day": daily}


def gather(d, query=None):
    query = query or evidence._query
    nid = d["network_id"]
    where = f"time > {int(d['since_ts'])}s AND time <= {int(d['end_ts']) + 1}s AND {influx_scope(same_location_ids(nid))}"

    def samples(measurement):
        try:
            return [(r["time"], r["value"]) for r in query(f"SELECT value FROM {measurement} WHERE {where}") if r.get("value") is not None]
        except Exception as e:                      # one missing check must not stop the document
            logging.warning("case file: %s unavailable: %s", measurement, e)
            return []

    outages = [(o["start"].timestamp(), o["end"].timestamp()) for o in d["outages"]]
    windows = outages + [(b["t"], b["t"] + b["seconds"]) for b in d.get("drop_list") or []]
    probes = (d.get("pack") or {}).get("probes", [])

    others = []
    for measurement, label in OTHER_CHECKS:
        s = samples(measurement)
        if s:
            others.append({"check": label, **during(s, windows)})

    equipment = []
    for measurement, label, kind in (("link_errors_delta", "Ethernet errors", "sum"), ("link_downgraded", "Checks with the link running slow", "sum"),
                                     ("pi_undervoltage_now", "Checks with the monitor's power too low", "sum"),
                                     ("pi_throttled_now", "Checks with the monitor slowed by heat or power", "sum"),
                                     ("link_drops_delta", "Frames the monitor discarded (not errors: usually traffic it has no use for)", "sum"),
                                     ("modem_reachable", "Checks where the modem answered", "share")):
        s = samples(measurement)
        if s:
            total = sum(v for _, v in s)
            equipment.append({"item": label, "result": f"{100 * total / len(s):.1f}%" if kind == "share" else f"{total:.0f}", "readings": len(s)})

    links = []
    for t, v in samples("link_carrier_changes_delta"):
        if v > 0:
            near = within(outages, LINK_NEAR_S)(t)
            known = known_causes.match(d.get("known_periods") or [], t - LINK_NEAR_S, t)
            links.append({"time": f"{datetime.fromtimestamp(t):%Y-%m-%d %H:%M}", "changes": int(v),
                          "near_an_outage": f"in a period left out: {known['reason']}" if known else "yes" if near else "no"})

    try:
        readings = query(f"SELECT temp_c, humidity_pct, precip_mm, wind_kmh, cloud_pct, direct_wm2, is_day FROM weather WHERE {where}")
    except Exception as e:
        logging.warning("case file: weather unavailable: %s", e)
        readings = []

    try:
        sun = sun_drops.case_table(nid, d["since_ts"], d["end_ts"], query)
    except Exception as e:
        logging.warning("case file: sunlight table unavailable: %s", e)
        sun = None

    return {"weather": weather(readings, d["outages"], d.get("drop_list") or []), "sunlight": sun, "timing": timing(d), "per_server": per_server(probes), "web": web_results(probes), "other_checks": others, "equipment": equipment,
            "link_changes": links}


def story(kit, c):
    return [f for part in sections(kit, c).values() for f in part]


def sections(kit, c):
    """{title: flowables} for each cross-check that has rows, in the usual order."""
    from reportlab.lib.units import inch
    from reportlab.platypus import Paragraph
    out = {}

    def section(title, note, head, rows, widths):
        if rows:
            out[title] = [Paragraph(title, kit.H2), Paragraph(note, kit.S),
                          kit.table([head] + [[Paragraph(str(x), kit.B) for x in r] for r in rows], [w * inch for w in widths])]

    t = c.get("timing") or {}
    cols = ["OUTAGES", "DOWNTIME", "SHORT DROPS", "TIME LOST IN DROPS"]
    cells = lambda r: [r["outages"], evidence.fmt_dur(r["outage_seconds"]), r["drops"], evidence.fmt_dur(r["drop_seconds"])]
    for title, note, head, key, rows in (("By hour of day", "Local time. Hours with nothing to report are left out.", "HOUR", "hour", t.get("by_hour")),
                                         ("Day by day", "Days with nothing to report are left out.", "DATE", "date", t.get("by_day")),
                                         ("By day of the week", "Shown for periods of two weeks or more.", "DAY", "day", t.get("by_weekday"))):
        section(title, note, [head] + cols, [[r[key]] + cells(r) for r in rows or []], [1.8, 1.0, 1.2, 1.2, 1.6])
    section("How long they last", "Number of outages and short drops of each length.", ["LENGTH", "OUTAGES", "SHORT DROPS"],
            [[r["length"], r["outages"], r["short_drops"]] for r in t.get("by_length") or []], [3.4, 1.7, 1.7])
    clusters = t.get("bursts") or []
    worst = sorted(clusters, key=lambda b: -b["drops"])[:CLUSTERS_SHOWN]
    section("Bursts of drops", f"Drops that each began within two minutes of the one before. {len(clusters)} such bursts, holding "
            f"{sum(b['drops'] for b in clusters)} drops; the {len(worst)} with the most drops are shown.", ["START", "LASTED", "DROPS", "TIME LOST"],
            [[b["start"], evidence.fmt_dur(b["lasted_seconds"]), b["drops"], evidence.fmt_dur(b["seconds_dropped"])] for b in worst],
            [2.6, 1.6, 1.2, 1.4])
    w = c.get("weather") or {}
    if w:
        note = (f"Weather for the area, logged every 15 minutes; {w['events_with_weather']} of {w['events']} outages and drops have a reading. "
                "It shows what the conditions were, not that they caused anything.")
        a, p = w.get("at_events"), w["whole_period"]
        section("Weather during outages and drops", note, ["MEASURE", "AT OUTAGES AND DROPS (MEDIAN)", "WHOLE PERIOD (MEDIAN)"],
                [[label, f"{a[key]}{unit}" if a and a.get(key) is not None else "-", f"{p[key]}{unit}"] for label, key, unit in
                 (("Temperature", "temp_f", " F"), ("Humidity", "humidity_pct", "%"), ("Wind", "wind_mph", " mph"),
                  ("Share of readings with rain", "rain_share_pct", "%"), ("Cloud cover", "cloud_pct", "%"),
                  ("Share of readings at night", "night_share_pct", "%"),
                  ("Sun out (share of daylight readings)", "sun_out_share_pct", "%")) if p.get(key) is not None], [2.6, 2.4, 1.8])
        section("Weather day by day", "Lows, highs and rain for each day, beside that day's outages and drops.",
                ["DATE", "LOW", "HIGH", "TOP WIND", "READINGS WITH RAIN", "OUTAGES", "SHORT DROPS"],
                [[r["date"], f"{r['low_f']} F", f"{r['high_f']} F", f"{r['max_wind_mph']} mph", r["readings_with_rain"], r["outages"], r["drops"]]
                 for r in w["by_day"]], [1.2, 0.7, 0.7, 0.9, 1.3, 0.9, 1.1])
    sun = c.get("sunlight")
    if sun:
        ratio = sun["same_hours_drops_times_as_frequent_in_sun"]
        rate = lambda r: [r["label"], r["hours"], r["outages"], r["outages_per_hour"], r["drops"], r["drops_per_hour"]]
        section("Sunlight and drops", f"From {sun['from']} to {sun['to']}, which can be longer than this report's period so that enough days are "
                "compared; periods with a known cause are left out. Rates are per hour spent in each condition, so a condition that lasted longer "
                "does not look worse. Sun out means a direct beam of 120 W/m² or more."
                + (f" Comparing daylight at the same hours of the day, short drops were {ratio} times as frequent with the sun out." if ratio else "")
                + " Sunlight is a weather-model estimate for the area. This shows when the faults happen, not what causes them; equipment that "
                "is affected by heating in the sun is one possible explanation worth checking.",
                ["CONDITION", "HOURS", "OUTAGES", "PER HOUR", "SHORT DROPS", "PER HOUR"],
                [rate(r) for r in sun["by_condition"]] + [rate({**r, "label": f"Daylight, {r['label'][0].lower()}{r['label'][1:]}"}) for r in sun["by_strength"]],
                [2.1, 0.7, 0.8, 1.1, 0.95, 1.15])
    section("Loss to each server during drops", "Independent servers run by different organisations. Similar loss to all of them points away from any one site.",
            ["SERVER", "BURSTS", "BURSTS WITH LOSS", "AVERAGE LOSS"],
            [[r["server"], r["bursts"], r["bursts_with_loss"], f"{r['average_loss_percent']}%"] for r in c["per_server"]], [2.6, 1.2, 1.6, 1.4])
    section("Web connections during drops", "Real connections tried as drops began, not pings.", ["CHECK", "FAILED", "TRIED"],
            [[r["check"], r["failed"], r["tried"]] for r in c["web"]], [4.2, 1.3, 1.3])
    pct = lambda r, k: f"{r[k + '_failed']} of {r[k + '_tried']} ({r[k + '_failed_percent']}%)" if r[k + "_tried"] else "no checks"
    section("Other checks at the same moments", f"Checks run on their own schedules, counted as during an outage or drop when taken within {SLACK_S} seconds of one.",
            ["CHECK", "FAILED DURING OUTAGES AND DROPS", "FAILED AT OTHER TIMES"],
            [[r["check"], pct(r, "during"), pct(r, "other")] for r in c["other_checks"]], [2.0, 2.6, 2.2])
    section("The customer's own equipment", "Readings from the monitor itself. They cover its cable, port and power, not every device in the home.",
            ["ITEM", "RESULT", "READINGS"], [[r["item"], r["result"], r["readings"]] for r in c["equipment"]], [4.6, 1.2, 1.0])
    section("Cable link changes", LINK_NOTE + " Please check the modem's own log at these times.", ["TIME", "CHANGES", "WITHIN 5 MINUTES OF AN OUTAGE"],
            [[r["time"], r["changes"], r["near_an_outage"]] for r in c["link_changes"]], [2.4, 1.2, 3.2])
    return out
