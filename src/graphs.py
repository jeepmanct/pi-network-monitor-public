#!/usr/bin/env python3
"""Data for the built-in Graphs page (web/graphs.html).

One call returns every chart: each is summarised into time steps wide enough for about POINTS points, and never narrower
than the gap between two readings of that measurement, so a normal wait between tests is not drawn as a hole. A step with no
reading is null, which the page draws as a break in the line.
"""
import time
from datetime import datetime, timezone

import requests

import config
import known_causes
import netsetup
import sun_drops

POINTS = 500
FIVE_MINUTE = 360      # floor for 5-minute readings: they arrive a little over 300 s apart, which would leave 300 s steps empty
PER_CHART = 8          # one colour each; more series than this are split over further charts
BRIDGE_MAX_STEP = 600  # seconds; a wider step with no reading is a real hole in the record, not a late run


def one(label, measurement, expression='mean("value")', tag=None, everywhere=False, bridge=False):
    """One line, or with `tag` one line per value of that tag. everywhere: not tied to a location (the Pi's own hardware).
    bridge: an up/down check run so loosely that one step can miss it (see bridged)."""
    return {"label": label, "measurement": measurement, "expression": expression, "tag": tag, "everywhere": everywhere,
            "bridge": bridge}


def panel(section, pid, title, unit, floor, series, note="", kind="line", how="averages", per_chart=PER_CHART, steps=(), night=False):
    """floor: narrowest step in seconds. kind: line, step, bars or state (up/down strips). how: what one step's value is.
    steps: if given, the step is rounded up to one of these (counts per hour or per day read better than per 1.4 h).
    night: shade the hours between sunset and sunrise."""
    return {"section": section, "id": pid, "title": title, "unit": unit, "floor": floor, "series": series, "note": note,
            "kind": kind, "how": how, "per_chart": per_chart, "steps": steps, "night": night}


ALL_BUT_PI = None      # every panel except the Pi's own, which is on Monitor Health

# What each page asks for: (panel ids in display order, {tile group: labels, or None for the whole group})
VIEWS = {
    "graphs": (ALL_BUT_PI, {}),
    "main": (("status", "latency", "loss", "jitter", "speed", "outages"),
             {"Last 30 days": ("Uptime", "Outages", "Downtime", "Longest outage")}),
    "tiles": ((), {"Now": None, "Last 30 days": None, "Network": None, "This Pi": None}),
    "strip": ((), {"Now": ("Download speed", "Call quality")}),
    "pi": (("sdwrites",), {"This Pi": None}),
    "network": ((), {"Network": None}),
    "recovery": ((), {"Last 30 days": ("Average recovery", "Power cuts")}),
}


def wanted_panels(view):
    ids = VIEWS[view][0]
    if ids is ALL_BUT_PI:
        return [p for p in PANELS if p["section"] != "This Pi"]
    by_id = {p["id"]: p for p in PANELS}
    return [by_id[i] for i in ids]


PANELS = [
    panel("Connection quality", "status", "Connectivity status", "", 300, [
        one("Internet (ping)", "network_up", 'min("value")'), one("Router (ping)", "gateway_reachable", 'min("value")', bridge=True),
        one("Modem (ping)", "modem_reachable", 'min("value")'), one("Internet (web)", "http_check_up", 'min("value")', bridge=True)],
        "A step is shown as down if any check in it failed. If the modem stays up through a drop, the fault is beyond "
        "it (the line or provider); if it goes down too, the fault is between here and the modem. The router and web "
        "checks can miss a step: one missed step between two up steps is coloured green.",
        kind="state", how="worst result"),
    panel("Connection quality", "latency", "Latency by target", "ms", FIVE_MINUTE, [
        one("Internet", "ping_latency_ms"), one("Router", "ping_gateway_ms"), one("Modem", "modem_ping_ms"),
        one("Cloudflare", "ping_cloudflare_ms"), one("Google", "ping_google_ms")]),
    panel("Connection quality", "response", "Other response times", "ms", 1800, [
        one("Speedtest server", "speedtest_ping_ms"), one("DNS lookup", "dns_resolution_ms"),
        one("Web request", "http_check_ms")]),
    panel("Connection quality", "percentiles", "Latency percentiles", "ms", 600, [
        one("Median", "ping_latency_ms", 'median("value")'), one("95th", "ping_latency_ms", 'percentile("value", 95)'),
        one("99th", "ping_latency_ms", 'percentile("value", 99)')],
        "The median is the typical ping; 95th and 99th are the slow tail.", how="values"),
    panel("Connection quality", "mos", "Call quality (MOS)", "score", 600, [one("MOS", "call_quality_mos")],
          "Estimated from latency, jitter and loss. Below 3.6 sounds poor."),
    panel("Connection quality", "loss", "Packet loss", "%", FIVE_MINUTE, [one("Loss", "packet_loss_percent")]),
    panel("Connection quality", "outagecount", "Outage frequency", "outages", 3600,
          [one("Outages", "network_outage_duration", 'count("value")')], "How many outages ended in each hour, or each day on longer ranges.",
          kind="bars", how="totals", steps=(3600, 86400)),
    panel("Connection quality", "jitter", "Ping jitter", "ms", FIVE_MINUTE, [one("Jitter", "ping_jitter_ms")]),
    panel("Connection quality", "pathloss", "Path loss", "%", 1200, [one("Final hop", "path_final_loss_percent")],
          "Loss on the last hop of the route to the internet."),
    panel("Speed and bandwidth", "speed", "Speedtest throughput", "Mbps", 1800, [
        one("Download", "speedtest_download_mbps"), one("Upload", "speedtest_upload_mbps")]),
    panel("Speed and bandwidth", "bloat", "Bufferbloat", "ms", 1800, [
        one("Idle", "bufferbloat_idle_ms"), one("Under load", "bufferbloat_loaded_ms")]),
    panel("Speed and bandwidth", "bandwidth", "Router bandwidth", "Mbps", 120, [
        one("Download", "net_rx_mbps"), one("Upload", "net_tx_mbps")], "Real traffic, not a speed test."),
    panel("Speed and bandwidth", "lan", "LAN speed", "Mbps", 3600, [
        one("LAN down", "lan_down_mbps", everywhere=True), one("LAN up", "lan_up_mbps", everywhere=True),
        one("Internet down", "speedtest_download_mbps")], "Throughput to another machine on your network."),
    panel("Speed and bandwidth", "linkspeed", "Ethernet link speed", "Mbps", 300,
          [one("Link speed", "link_speed_mbps", everywhere=True)], "A drop from 1000 to 100 points at a cable or port.", kind="step"),
    panel("Speed and bandwidth", "linkerrors", "Ethernet errors", "errors", 300,
          [one("Errors", "link_errors_delta", 'sum("value")', everywhere=True)], kind="bars", how="totals"),
    panel("Speed and bandwidth", "tcpresent", "Data sent again", "%", 300,
          [one("Resent", "tcp_retransmit_percent")], "This Pi's own traffic only. A rise suggests data is being lost on the way."),
    panel("Route, DNS and services", "hops", "Route hop latency", "ms", 1200, [one("Hop", "path_hop_ms", tag="hop")],
          "A step up at one hop shows where delay is added.", per_chart=5),
    panel("Route, DNS and services", "hopcount", "Traceroute hops", "hops", 600, [one("Hops", "traceroute_hops")], kind="step"),
    panel("Route, DNS and services", "outages", "Outage duration", "s", 60,
          [one("Duration", "network_outage_duration", 'max("value")')], kind="bars", how="longest"),
    panel("Route, DNS and services", "services", "Service response time", "ms", 600,
          [one("Service", "service_total_ms", tag="service")]),
    panel("Route, DNS and services", "dns", "DNS lookup time by server", "ms", 600,
          [one("Server", "dns_resolver_uncached_ms", tag="resolver")], "Time to look up a name the server has never seen."),
    panel("Network and devices", "devices", "Devices over time", "devices", 600, [
        one("Online", "devices_online"), one("Unknown", "devices_unknown")], kind="step"),
    panel("Network and devices", "wifi", "Wi-Fi channel crowding", "networks", 1200,
          [one("GHz", "wifi_overlapping_aps", tag="band")], "Other networks competing with your router's channel.", kind="step"),
    panel("Weather and sun", "temp", "Outdoor temperature", "°F", 1800, [one("Temperature", "weather", 'mean("temp_c") * 9 / 5 + 32')],
          "Shaded: night (sunset to sunrise).", night=True),
    panel("Weather and sun", "humidity", "Outdoor humidity", "%", 1800, [one("Humidity", "weather", 'mean("humidity_pct")')], night=True),
    panel("Weather and sun", "solar", "Solar irradiance", "W/m²", 1800, [
        one("Global (flat ground)", "weather", 'mean("solar_wm2")'), one("Direct beam", "weather", 'mean("direct_wm2")')],
        "Weather-model estimate for the area. A direct beam of 120 W/m² or more counts as sunshine.", night=True),
    panel("Weather and sun", "cloud", "Cloud cover", "%", 1800, [one("Cloud", "weather", 'mean("cloud_pct")')], night=True),
    panel("Weather and sun", "sundrops", "Sunlight and short drops", "", 900, [],
          "Top: sunlight on flat ground. Bottom: short drops, coloured by the sun at that moment. Shaded: night.",
          kind="sundrops", how="totals", steps=(900, 3600, 10800, 86400), night=True),
    panel("Weather and sun", "sunrate", "Short drops: sun out or not", "drops per hour", 86400, [],
          "Daylight only. Bars: each day. Lines: the average so far. Always at least the last 30 days.", kind="sunrate", how="averages"),
    panel("Weather and sun", "sunbands", "Short drops by strength of the sun", "drops per hour", 86400, [],
          "Drops for each hour spent in that light, so long and short conditions compare fairly. Always at least the last 30 days. "
          "It shows when drops happen, not why.", kind="sunbands"),
    panel("Weather and sun", "daylight", "Daylight", "hours", 86400, [one("Sunrise to sunset", "sun_times", 'mean("daylight_h")')],
          kind="step"),
    panel("This Pi", "sdwrites", "SD card writes", "MB/hour", 600, [one("Written", "sd_written_mb_per_hour")], kind="bars"),
]


def influx_series(sql):
    """Every series of a query, as [(tags, [{"time": epoch seconds, "v": value}])]."""
    r = requests.get(config.INFLUX_QUERY_URL, params={"db": config.INFLUX_DB, "q": sql, "epoch": "s"}, timeout=15)
    r.raise_for_status()
    found = r.json()["results"][0].get("series", [])
    return [(s.get("tags") or {}, [dict(zip(s["columns"], row)) for row in s["values"]]) for s in found]


def _epoch(text):
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def outage_spans(log, since, now):
    """[start, end] of every logged outage that reaches into the window; an outage with no end yet runs to now."""
    spans = []
    for entry in log:
        start = _epoch(entry.get("start"))
        end = _epoch(entry.get("end")) or now
        if start is not None and end >= since:
            spans.append([int(start), int(end)])
    return sorted(spans)


def _lines(spec, where, step, query):
    """[(name, {time: value})] for one series spec: one line, or one per tag value in name order."""
    group = f'time({step}s), "{spec["tag"]}"' if spec["tag"] else f"time({step}s)"
    found = query(f'SELECT {spec["expression"]} AS v FROM "{spec["measurement"]}" WHERE {where} GROUP BY {group} fill(null)')
    values = lambda rows: {r["time"]: None if r["v"] is None else round(r["v"], 2) for r in rows}
    if not spec["tag"]:
        return [(spec["label"], values(found[0][1] if found else []))]
    lines = []
    for tags, rows in sorted(found, key=lambda s: s[0].get(spec["tag"], "")):
        value = tags.get(spec["tag"], "")
        if spec["tag"] == "hop":
            name = f"Hop {value.lstrip('0')}"
        elif spec["tag"] == "band":
            name = f"{value} GHz"
        else:
            name = value.replace("_", " ")
        lines.append((name, values(rows)))
    return lines


def bridged(values):
    """Positions of single missing steps with an up step on both sides: the chart colours these green. A gap beside a
    down step stays blank (nothing says when it started or ended), as do longer gaps and a gap at either edge. The
    readings themselves are left as they are, so tables and counts only ever show what was measured."""
    return [j for j in range(1, len(values) - 1) if values[j] is None and values[j - 1] == 1 and values[j + 1] == 1]


def localized(spec, w):
    """A copy of a panel with the gateway's lines and notes named for the network's setup (see netsetup.py)."""
    if not w.setup or w.setup == "router":
        return spec
    gateway = f"Gateway: {w.gw}" if w.at_modem else "Gateway"
    names = {"Router (ping)": f"{gateway} (ping)", "Router": gateway, "Router bandwidth": f"{w.Gw} bandwidth",
             "Modem (ping)": "Modem address (ping)", "Modem": "Modem address"} if w.at_modem else {"Router (ping)": "Gateway (ping)", "Router": gateway}
    series = [dict(s, label=names.get(s["label"], s["label"])) for s in spec["series"]]
    note = spec["note"].replace("The router and web", "The gateway and web")
    return dict(spec, title=names.get(spec["title"], spec["title"]), series=series, note=note)


def data(days, network_filter, query, outage_log, now=None, view="graphs", drops=None):
    """network_filter: an InfluxQL condition picking the location, or None for every location.
    query: runs InfluxQL and returns [(tags, rows)] with "time" in epoch seconds (influx_series).
    drops: gives the logged short drops since a time, for one location; without it the sun and drops charts stay empty."""
    now = int(now or time.time())
    since = now - int(days * 86400)
    window = f"time > {since}s AND time <= {now}s"
    here = f"{window} AND {network_filter}" if network_filter else window
    panels, sun = [], None
    w = netsetup.words(None, now, since)
    for p in wanted_panels(view):
        p = localized(p, w)
        step = max(p["floor"], int(days * 86400 / POINTS))
        step = next((s for s in p["steps"] if s >= step), step)
        if p["kind"] in SUN_KINDS:
            sun = sun if sun is not None else sun_data(since, now, network_filter, query, drops)
            panels.append(sun_panel(p, sun, since, step))
            continue
        lines = [line for spec in p["series"] for line in _lines(spec, window if spec["everywhere"] else here, step, query)]
        loose = {spec["label"] for spec in p["series"] if spec["bridge"] and step <= BRIDGE_MAX_STEP}
        size = p["per_chart"]
        groups = [lines[i:i + size] for i in range(0, len(lines), size)] or [[]]
        for n, group in enumerate(groups):
            times = sorted(set().union(*[values for _, values in group]))
            title = p["title"] if len(groups) == 1 else f"{p['title']}, {group[0][0]} to {group[-1][0]}"
            panels.append({**{k: p[k] for k in ("section", "unit", "note", "kind", "how", "night")}, "id": f"{p['id']}{n or ''}",
                           "title": title, "step": step, "t": times,
                           "series": [{"name": name, "v": [values.get(t) for t in times]} for name, values in group]})
            for line in panels[-1]["series"]:
                if line["name"] in loose:
                    line["bridged"] = bridged(line["v"])
    nights = night_spans(since, now, network_filter, query) if any(p["night"] for p in panels) else []
    return {"from": since, "to": now, "panels": panels, "outages": outage_spans(outage_log, since, now), "maintenance": maintenance_times(since, now),
            "night": nights}


SUN_KINDS = ("sundrops", "sunrate", "sunbands")


def sun_data(since, now, network_filter, query, drops):
    """What the sun and drops charts share: sunlight readings, drop and outage starts, over at least sun_drops.LOOKBACK_DAYS.
    Empty for "all locations": one place's sun says nothing about another's drops."""
    if not (network_filter and drops):
        return {"rows": [], "drops": [], "known": [], "slots": [], "from": since}
    start = min(since, now - sun_drops.LOOKBACK_DAYS * 86400)
    where = f"time > {start}s AND time <= {now}s AND {network_filter}"
    rows = sun_drops.readings([r for _, found in query(f"SELECT {sun_drops.FIELDS} FROM weather WHERE {where}") for r in found])
    outages = [r["time"] - r["value"] for _, found in query(f"SELECT value FROM network_outage_duration WHERE {where}") for r in found
               if r.get("value") is not None]
    starts = [b["t"] for b in sun_drops.internet_drops(drops(start), now)]
    known = known_causes.load(start, now)
    return {"rows": rows, "drops": starts, "known": known, "slots": sun_drops.slots(rows, outages, starts, known),
            "from": int(max(start, rows[0]["time"])) if rows else since}


def sun_panel(p, sun, since, step):
    out = {**{k: p[k] for k in ("section", "id", "title", "unit", "note", "kind", "how", "night")}, "step": step, "t": [], "series": []}
    if not sun["rows"]:
        return out
    if p["kind"] == "sundrops":
        inside = [r for r in sun["rows"] if r["time"] > since]
        d = sun_drops.over_time(inside, [t for t in sun["drops"] if t > since], step, sun["known"])
        out["t"] = d["t"]
        out["series"] = [{"name": "Sunlight", "unit": "W/m²", "v": d["solar"]}] + [{"name": label, "unit": "drops", "v": d[k]} for k, label in sun_drops.STATES.items()]
    elif p["kind"] == "sunrate":
        d = sun_drops.daily(sun["slots"])
        out["t"] = d["t"]
        out["series"] = [{"name": n, "v": d[k]} for k, n in (("sun", "Sun out"), ("other", "No direct sun"),
                                                              ("sun_avg", "Sun out, average so far"), ("other_avg", "No direct sun, average so far"))]
        out["from"] = sun["from"]
    else:
        out["rows"] = sun_drops.table(sun["slots"])
        out["from"] = sun["from"]
    return out


def night_spans(since, now, network_filter, query):
    """[start, end] of the dark hours in the window, from the daily sunrise and sunset (measurement sun_times, one point
    per day at local midnight): midnight to sunrise and sunset to the next midnight. [] when none were logged."""
    where = f"time > {since}s - 1d AND time <= {now}s" +(f" AND {network_filter}" if network_filter else "")
    try:
        found = query(f'SELECT "sunrise_ts", "sunset_ts" FROM "sun_times" WHERE {where}')
    except Exception:
        return []
    days = {r["time"]: r for _, rows in found for r in rows if r.get("sunrise_ts") and r.get("sunset_ts")}
    spans = []
    for day in sorted(days):
        r = days[day]
        for a, b in ((day, r["sunrise_ts"]), (r["sunset_ts"], day + 86400)):
            if b > since and a < now:
                spans.append([int(max(a, since)), int(min(b, now))])
    return spans


def maintenance_times(since, now):
    """When the monitor itself was updated and restarted (any location): drawn on the graphs so that moment is not mistaken for a drop."""
    try:
        import events
        return sorted(int(e["t"]) for e in events.list_events(max(1, (now - since) / 86400 + 1), kinds={"maintenance"}, limit=500) if since <= e["t"] <= now)
    except Exception:
        return []
