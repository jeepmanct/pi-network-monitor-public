#!/usr/bin/env python3
"""The case file's rain and wind pages. Figures come from rain_page.py, so they match the Rain and Wind page: time with the sun out is
kept apart and long unbroken runs of outages are left out of the comparisons. Readings from this address's earlier connections get
rows of their own, as in the sunlight pages (sun_case.py)."""
from xml.sax.saxutils import escape

import netsetup
import rain_page
import sun_page
from network_id import same_location_ids
from sun_case import EARLIER_DAYS, LOOKBACK_DAYS, NAMES, _firm, show, stamp

KINDS = (("both", "Rain and wind"), ("rain", "Rain, no strong wind"), ("wind", "Strong wind, no rain"), ("neither", "Dry and calm"), ("sun", "Sun out, for comparison"))
TITLES = ("Rain, wind and faults", "How firm the link with rain and wind is", "Wet and windy days")
inches = lambda mm: f"{mm / 25.4:.2f} in"
mph = lambda kmh: "-" if kmh is None else f"{kmh / rain_page.MPH:.0f} mph"


def _facts(data):
    """rain_page.build without the quarter hours; None when rain and wind were never recorded with the sun not out."""
    d = rain_page.build(*data)
    if not any(d["conditions"][k]["hours"] for k in rain_page.KINDS):
        return None
    return {"from": stamp(d["slots"]["t"][0]), **{k: d[k] for k in ("conditions", "by_rain", "by_wind", "by_gust", "after_rain", "days")},
            "same_hours_times_as_high_as_dry_and_calm": d["same_hours"], "rain_and_wind_with_long_runs_included": d["with_long_runs"],
            "long_runs_of_outages": [{"from": stamp(r["start"]), "to": stamp(r["end"])} for r in d["long_runs"]]}


def gather(net_id, since, end, query):
    """This connection over the case's period or the LOOKBACK_DAYS before its end, if longer; "earlier" is the address's connections
    before it and "together" all of them. None without readings."""
    since = min(since, end - LOOKBACK_DAYS * 86400)
    now = _facts(sun_page.fetch(net_id, f"network_id = '{net_id}'", since, end, query))
    if not now:
        return None
    ids, start = [n for n in same_location_ids(net_id) if n != net_id], end - EARLIER_DAYS * 86400
    began = sun_page.began(net_id, query) if ids else None
    earlier = _facts(sun_page.fetch(ids, sun_page.any_of(ids), start, min(began, end), query)) if began and began > start else None
    both = [net_id, *ids]
    together = _facts(sun_page.fetch(both, sun_page.any_of(both), start, end, query)) if earlier else None
    if earlier:
        earlier["to"] = stamp(began)
        earlier["through_the_customers_router"] = bool(netsetup.move_for(net_id))
    out = {"to": stamp(end), "now": now, "earlier": earlier, "together": together}
    return {**out, "requests": requests(out)}


def requests(rain):
    """What to ask for, when short drops or outages were clearly more frequent in rain with wind (the whole likely range above 1)."""
    all_ = rain["together"] or rain["now"]
    same = all_["same_hours_times_as_high_as_dry_and_calm"]["both"]
    if not any((same[k]["low"] or 0) > 1 for k in ("drops", "outages")):
        return []
    dates = [d["date"] for d in all_["days"] if d["rain_and_wind_hours"] >= 1 and (d["drops"] or d["outages"])][:6]
    return ["Check the outdoor cable, connectors, splices and tap serving this address for water getting in and for movement in the wind: a loose fitting, a cracked "
            f"jacket, or a cable rubbing or swinging. Faults were also more frequent in rain with strong wind, when there was no sun ({', '.join(dates)})."]


def sections(rain, section, kit):
    """Adds the pages through casechecks' `section`, as sun_case.sections does."""
    from reportlab.platypus import KeepTogether, Paragraph, Spacer
    now, earlier, together = rain["now"], rain["earlier"], rain["together"]
    cells = lambda f: [f["hours"], f["days"], show(f["outages"]), show(f["drops"]), show(f["loss"], "%")]
    runs = "; ".join(f"{r['from']} to {r['to']}" for r in (together or now)["long_runs_of_outages"])
    section("Rain, wind and faults", f"From {now['from']} to {rain['to']}, this connection only. The sunlight pages show more faults in the sun; this looks at the time without it, so that sunny "
            "hours do not hide or imitate an effect of rain and wind. Rain means some fell in the hour before; strong wind is a steady 15 mph or more. Periods with a known cause are left out"
            + (f", and so are long unbroken runs of outages, which are one lasting fault rather than many ({runs})" if runs else "")
            + ". Rates are per hour spent in each condition. Rain, wind and gusts are weather-model estimates for the area. This shows when the faults happen, not what causes them.",
            ["CONDITION", "HOURS", "DAYS", "OUTAGES\nPER HOUR", "DROPS\nPER HOUR", "PACKET\nLOSS"],
            [[label, *cells(now["conditions"][k])] for k, label in KINDS if now["conditions"][k]["hours"]]
            + [[f"{name}: {f['label'][0].lower()}{f['label'][1:]}", *cells(f)] for name, k in (("Rain", "by_rain"), ("Wind", "by_wind"), ("Gusts", "by_gust"), ("After rain", "after_rain"))
               for f in now[k] if f["hours"]], [3.0, 0.7, 0.6, 0.85, 0.85, 0.8])
    same = "same_hours_times_as_high_as_dry_and_calm"
    named = [("this connection", now)] + ([("earlier", earlier), ("together", together)] if earlier else [])
    words = lambda x: [c.replace("Higher in the sun", "Higher in this weather").replace("Lower in the sun", "Lower in this weather")
                       .replace("Under 7 days: too few", "Too few such days") for c in _firm(x)]
    rows = [[f"{NAMES[m]}, {which}", label, *words(f[same][k][m])] for m in NAMES for k, label in KINDS[:3] for which, f in named[-1:] if f] \
        + [[f"{NAMES[m]}, {which}", KINDS[0][1], *words(f[same]["both"][m])] for which, f in named[:-1] for m in NAMES]
    last = named[-1][1]
    kept = last["rain_and_wind_with_long_runs_included"]
    rows += [[f"{NAMES[m]}, {named[-1][0]}, long runs included", KINDS[0][1], *words(kept[m])] for m in NAMES] if kept else []
    section("How firm the link with rain and wind is", "How many times as high each figure was as in dry, calm weather without sun, at the same hours of the day. The likely range is where 95% of results "
            f"fall when whole days are redrawn at random ({sun_page.RESAMPLES} times). Rain with strong wind was recorded on only {last['conditions']['both']['days']} days, so these ranges are less certain than those for sunlight."
            + (f" EARLIER is {earlier['from']} to {earlier['to']}, " + ("measured through the customer's own router, before the monitor was moved onto the gateway. " if earlier["through_the_customers_router"]
               else "measured over an earlier connection at this address. ") + "TOGETHER is both." if earlier else ""),
            ["MEASURE", "WEATHER", "TIMES AS HIGH", "LIKELY RANGE", "WHAT IT SAYS"], rows, [1.75, 1.15, 0.9, 1.1, 1.9])
    since = now["from"][:10]
    days = (together or now)["days"]
    made = section("Wet and windy days", "Days with at least 0.1 inch of rain, or a steady wind of 20 mph at some time. Outages and short drops that began with the sun out are given apart, after the plus sign."
                   + (" * Partly in a long unbroken run of outages." if any(d["in_long_run"] for d in days) else "")
                   + (f" Days before {since} were measured over an earlier connection." if earlier else ""),
                   ["DATE", "RAIN", "TOP WIND", "TOP GUST", "SUN OUT", "OUTAGES", "SHORT DROPS"],
                   [[d["date"] + (" *" if d["in_long_run"] else ""), inches(d["rain_mm"]), mph(d["wind_kmh"]), mph(d["gust_kmh"]), f"{d['sun_out_hours']} h",
                     *(f"{d[k]}" + (f" + {d[k + '_in_sun']} in sun" if d["sun_out_hours"] else "") for k in ("outages", "drops"))] for d in days], [1.1, 0.7, 0.85, 0.85, 0.75, 1.2, 1.35])
    if made and rain["requests"]:
        made.append(KeepTogether([Spacer(1, 5), Paragraph("What to check:", kit.B)] + [Paragraph("&bull; " + escape(x), kit.B) for x in rain["requests"]]))
