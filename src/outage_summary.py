#!/usr/bin/env python3
"""Daily outage summary: how many outages each day, how long, the evidence around
each one, and the most likely causes.

Three layers, each usable without the next:

  1. build()    - facts: per-day counts and durations, and for every outage the
                  evidence gathered from the data the monitor already keeps
                  (diagnosis, quality just before, the Pi's own cable/power,
                  alerts and events nearby, weather).
  2. analyze()  - rule-based "likely causes": patterns across the outages (burst
                  periods, regular spacing, time of day, provider vs. local),
                  each with a confidence and what to try. No network needed.
  3. ask_ai()   - optional: sends a compact, anonymous digest (no addresses,
                  device names or location) to the Claude API and returns a
                  plain-English second opinion. Needs ANTHROPIC_API_KEY in
                  netmon.conf; only runs when the button on the page is pressed.

    outage_summary.py [days]     print the summary as JSON
"""
import hashlib
import json
import os
import statistics
import sys
import time
from collections import Counter
from datetime import datetime, timezone

import requests

import config
import netsetup
import events as events_mod
import gateway_check
import outage_charts
import outage_diag
import outage_insights
import weather
from network_id import get_network_id

SHORT_MIN_SECONDS = 5            # a drop this long that has no outage entry is listed as a "short drop"
SHORT_SINCE = config.get("SHORT_DROPS_SINCE", "2026-12-08")         # drops recorded before this local day are not listed
PAST_GATEWAY = ("isp", "beyond", "upstream")                        # blipmon's "where" values that mean the gateway kept answering
EPISODE_GAP = 30 * 60            # outages closer together than this belong to one unstable period
PRE_WINDOW = 10 * 60             # quality is compared over the 10 minutes before an outage
EVENT_BEFORE, EVENT_AFTER = 15 * 60, 5 * 60
NEARBY_KINDS = {"alert", "link", "power", "reboot", "wifi_change", "route_change", "ip_change", "network_change", "backup"}
AI_URL = "https://api.anthropic.com/v1/messages"
AI_CACHE = config.state_file("outage_ai.json")
AI_CACHE_MAX = 20
MAX_DAYS = 90
LABELS = outage_diag.LABELS


# ----------------------------------------------------------------- helpers
def _ts(iso):
    return datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _day(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")        # local day: "today" means the user's today


def _clock(ts):
    return datetime.fromtimestamp(ts).strftime("%-I:%M %p")


def _when(t, start, end):
    """A time inside the period start..end: the day is always named for the start, and for the end when it differs."""
    if t is end and start.date() == end.date():
        return t.strftime("%-I:%M %p")
    return t.strftime("%a %-d %b %-I:%M %p" if (end - start).days >= 6 else "%a %-I:%M %p")


def _span(seconds):
    seconds = int(round(seconds))
    if seconds < 90:
        return f"{seconds} sec"
    if seconds < 5400:
        return f"{round(seconds / 60)} min"
    return f"{seconds / 3600:.1f} hr"


def _scope(net_id):
    return f" AND (network_id = '{net_id}' OR network_id = '')" if net_id else ""


def _series(measurement, agg, a, b, bucket, net_id):
    """{bucket_start_ts: value} for one measurement, or {} if unavailable (a missing metric never breaks the page)."""
    q = (f"SELECT {agg}(value) AS v FROM {measurement} WHERE time >= {int(a)}s AND time <= {int(b)}s"
         f"{_scope(net_id)} GROUP BY time({bucket}s)")
    try:
        r = requests.get(config.INFLUX_QUERY_URL, params={"db": config.INFLUX_DB, "q": q, "epoch": "s"}, timeout=15)
        r.raise_for_status()
        rows = r.json()["results"][0]["series"][0]["values"]
    except Exception:
        return {}
    return {int(t): v for t, v in rows if v is not None}


def _window(series, a, b):
    return [v for t, v in series.items() if a <= t <= b]


def _mean(xs):
    return statistics.fmean(xs) if xs else None


# --------------------------------------------------------------- the facts
def load_outages(days, net_id, now=None):
    now = now or time.time()
    since = now - days * 86400
    out = []
    for e in outage_diag.load_log(net_id):
        try:
            start, end = _ts(e["start"]), _ts(e["end"])
        except (KeyError, ValueError):
            continue
        if end >= since:
            out.append({**e, "_start": start, "_end": end})
    out.sort(key=lambda e: e["_start"])
    return out


def _metrics(days, outages, net_id, now):
    """Pull the supporting time series once for the whole range rather than once per outage."""
    if not outages:
        return {}
    a = min(o["_start"] for o in outages) - PRE_WINDOW - 600
    b = min(now, max(o["_end"] for o in outages) + 600)
    bucket = 60 if days <= 7 else 300
    spec = {"latency": ("ping_latency_ms", "mean"), "loss": ("packet_loss_percent", "mean"), "jitter": ("ping_jitter_ms", "mean"),
            "carrier": ("link_carrier_changes_delta", "sum"), "undervolt": ("pi_undervoltage_now", "max"),
            "throttled": ("pi_throttled_now", "max"), "temp": ("cpu_temp_c", "max")}
    data = {k: _series(m, agg, a, b, bucket, net_id) for k, (m, agg) in spec.items()}
    data["_bucket"] = bucket
    return data


def _short_floor():
    """The time from which short drops can be listed. The outage log keeps only its newest entries, so once it is full a drop
    older than the oldest one cannot be told apart from part of a forgotten outage and is left out."""
    try:
        floor = datetime.strptime(SHORT_SINCE, "%Y-%m-%d").timestamp()
    except ValueError:
        floor = 0
    log = outage_diag.load_log()
    if len(log) >= outage_diag.LOG_MAX:
        try:
            floor = max(floor, _ts(log[0]["start"]))
        except (KeyError, ValueError):
            pass
    return floor


def _outage_spans(now):
    """(from, to) of every logged outage at any location, plus the one in progress. Each starts one check interval early,
    the same reach outage_diag.offline() gives an outage when it adds up its drops."""
    spans = []
    for e in outage_diag.load_log():
        try:
            spans.append((_ts(e["start"]) - outage_diag.CHECK_EVERY_S, _ts(e["end"])))
        except (KeyError, ValueError):
            continue
    cur = outage_diag.current_outage()
    if cur:
        spans.append((cur["since"] - outage_diag.CHECK_EVERY_S, now))
    return spans


def _where_text(where, t):
    """(short label, one sentence) for where a drop broke, naming the gateway as router or modem for that time."""
    gw = gateway_check.blip_wording("your router", t).removeprefix("your ")
    sentence = {"isp": f"Your provider's first hop stopped answering too, while your {gw} kept answering.",
                "beyond": f"Your {gw} and your provider's first hop kept answering; the loss was further upstream.",
                "upstream": f"Your {gw} kept answering; your provider's first hop could not be measured."}[where]
    return f"past the {gw}", sentence


def short_drops(blips, since, now):
    """Drops of SHORT_MIN_SECONDS or more, seen past the gateway, that no logged outage covers (newest first). They are
    a list of their own: nothing here is part of any outage count or total. "confirmed" or "felt" False (a second destination
    did not agree, or a real connection kept working) excludes a drop; absent or None means that was not tested."""
    since = max(since, _short_floor())
    spans = _outage_spans(now)
    out = []
    for b in blips:
        t, seconds, where = b.get("t"), b.get("seconds", 0), b.get("where")
        if (b.get("target") != "internet" or where not in PAST_GATEWAY or seconds < SHORT_MIN_SECONDS
                or b.get("confirmed") is False or b.get("felt") is False or t + seconds < since or t > now):
            continue
        if any(t < end and t + seconds > start for start, end in spans):
            continue
        label, text = _where_text(where, t)
        if b.get("confirmed"):
            text += " A second destination confirmed it."
        text += " A real connection failed too." if b.get("felt") else " Whether a real connection failed was not tested."
        out.append({"start": _iso(t), "start_ts": t, "date": _day(t), "seconds": seconds,
                    "estimated": bool(b.get("seconds_estimated")), "where": where, "where_label": label, "detail": text})
    return sorted(out, key=lambda d: -d["start_ts"])


def _evidence(o, m, all_events, day_blips):
    """What the monitor knew around one outage, as structured facts plus short readable lines."""
    s, e = o["_start"], o["_end"]
    bucket = m.get("_bucket", 60)
    lines, flags = [], {}
    if o.get("summary"):
        lines.append(("diagnosis", o["summary"]))

    # quality just before the drop vs. this period's normal
    base_lat = _median(list(m.get("latency", {}).values()))
    pre_lat = _mean(_window(m.get("latency", {}), s - PRE_WINDOW, s - bucket))
    pre_loss = _mean(_window(m.get("loss", {}), s - PRE_WINDOW, s - bucket))
    pre_jit = _mean(_window(m.get("jitter", {}), s - PRE_WINDOW, s - bucket))
    degraded = bool((pre_loss is not None and pre_loss >= 2) or
                    (pre_lat is not None and base_lat and pre_lat > max(base_lat * 2, base_lat + 20)))
    if pre_lat is None and pre_loss is None:
        flags["warning_before"] = None
    else:
        flags["warning_before"] = degraded
        bits = []
        if pre_lat is not None:
            bits.append(f"latency {pre_lat:.0f} ms" + (f" (normal {base_lat:.0f})" if base_lat else ""))
        if pre_loss is not None:
            bits.append(f"loss {pre_loss:.1f}%")
        if pre_jit is not None:
            bits.append(f"jitter {pre_jit:.0f} ms")
        lines.append(("before", ("Degraded in the 10 minutes before: " if degraded else "Normal in the 10 minutes before: ") + ", ".join(bits)
                      + ("." if degraded else ". The drop came without warning.")))

    # the Pi's own cable and power
    flap = sum(_window(m.get("carrier", {}), s - bucket, e + bucket))
    under = max(_window(m.get("undervolt", {}), s - bucket, e + bucket) or [0])
    thr = max(_window(m.get("throttled", {}), s - bucket, e + bucket) or [0])
    has_local = any(m.get(k) for k in ("carrier", "undervolt", "throttled"))
    flags["own_equipment_fault"] = bool(flap or under or thr) if has_local else None
    if flap:
        lines.append(("own", f"The Pi's Ethernet link changed state {int(flap)} time(s) around then - check the cable and switch port."))
    if under:
        lines.append(("own", "The Pi reported under-voltage - a weak power supply (this would not by itself drop the provider's line)."))
    if thr and not under:
        lines.append(("own", "The Pi was throttled (heat or power) at the time."))
    if has_local and not (flap or under or thr):
        lines.append(("own", "The NetMonitor Tool's own cable and power were fine, which points away from this equipment."))

    # alerts and events nearby
    near = [ev for ev in all_events if ev["kind"] in NEARBY_KINDS and s - EVENT_BEFORE <= ev["t"] <= e + EVENT_AFTER]
    seen = set()
    for ev in sorted(near, key=lambda x: x["t"]):
        key = (ev["kind"], ev["title"])
        if key in seen:
            continue
        seen.add(key)
        lines.append(("event", f"{_clock(ev['t'])} - {ev['title']}" + (f": {ev['detail']}" if ev.get("detail") and len(ev["detail"]) < 110 else "")))
    blips = [b for b in day_blips if s - 900 <= b.get("t", 0) <= s and b.get("target") == "internet"]
    if blips:
        lines.append(("event", f"{len(blips)} short drop(s) in the 15 minutes before - the line was already unstable."))
    flags["short_drops_before"] = len(blips)

    w = o.get("weather")
    if w:
        lines.append(("weather", "Weather at the time: " + weather.describe(w)))
    return lines, flags


def _median(xs):
    return statistics.median(xs) if xs else None


def _episodes(outages):
    eps, cur = [], []
    for o in outages:
        if cur and o["_start"] - cur[-1]["_end"] > EPISODE_GAP:
            eps.append(cur)
            cur = []
        cur.append(o)
    if cur:
        eps.append(cur)
    return eps


def path_findings(days, net_id, now):
    """Plain-English lines on where loss first appears along the path (from the per-hop and burst measurements), [] if none yet."""
    try:
        import drop_probe
        import hop_loss
        since = now - days * 86400
        return (hop_loss.where_loss_starts(drop_probe.load(net_id, since)) or hop_loss.where_loss_starts(hop_loss.load_log(net_id, since)))[:3]
    except Exception:                                  # supporting detail: never break the page
        return []


def build(days=7, net_id=None, now=None, hours=None):
    """The whole page's data: per-day summaries (newest first), totals, episodes, and the rule-based causes."""
    now = now or time.time()
    days = 1 if hours else max(1, min(int(days), MAX_DAYS))
    window = hours / 24 if hours else days                      # how far back the outages and charts go, in days
    outages = load_outages(window, net_id, now)
    metrics = _metrics(days, outages, net_id, now)
    try:
        evs = events_mod.list_events(days + 1, network_id=net_id, limit=5000)
    except Exception:
        evs = []
    try:
        import blipmon
        blips = [b for b in blipmon.load_blips(net_id, now - (days + 1) * 86400) if blipmon.trusted(b)]
    except Exception:
        blips = []

    by_day = {}
    for o in outages:
        lines, flags = _evidence(o, metrics, evs, blips)
        measured = outage_diag.offline(o, blips) or {}
        item = {"drop_lengths_estimated": bool(measured.get("estimated")), "offline_seconds": measured.get("offline_seconds"), "longest_drop_seconds": measured.get("longest_drop_seconds"),
                "start": _iso(o["_start"]), "end": _iso(o["_end"]), "start_ts": o["_start"], "seconds": o.get("seconds", round(o["_end"] - o["_start"])),
                "cause": o.get("cause", "unknown"), "cause_label": LABELS.get(o.get("cause", "unknown"), "Not diagnosed"),
                "evidence": [{"type": t, "text": x} for t, x in lines if x], "flags": flags,
                "temp_f": round(weather.c_to_f(o["weather"]["temp_c"])) if o.get("weather") else None}
        by_day.setdefault(_day(o["_start"]), []).append(item)

    day_list = []
    for d in sorted(by_day, reverse=True):
        items = by_day[d]
        secs = [i["seconds"] for i in items]
        per_hour = [0] * 24
        for i in items:
            per_hour[datetime.fromtimestamp(i["start_ts"]).hour] += 1
        day_list.append({"date": d, "count": len(items), "total_seconds": sum(secs), "longest_seconds": max(secs),
                         "causes": dict(Counter(i["cause"] for i in items)), "by_hour": per_hour, "outages": items})

    eps = [{"start": _iso(g[0]["_start"]), "end": _iso(g[-1]["_end"]), "count": len(g), "total_seconds": round(sum(o.get("seconds", 0) for o in g))}
           for g in _episodes(outages) if len(g) >= 3]
    secs_all = [o.get("seconds", 0) for o in outages]
    data_since = outage_insights.data_start(net_id)
    # days before the monitor was running are not "quiet days": nothing was being measured
    monitored_days = days if not data_since else min(days, (datetime.fromtimestamp(now).date() - datetime.fromtimestamp(data_since).date()).days + 1)
    result = {"days": days, "generated": _iso(now), "count": len(outages), "total_seconds": round(sum(secs_all)),
              "longest_seconds": max(secs_all) if secs_all else 0, "episodes": eps, "day_list": day_list,
              "quiet_days": max(monitored_days - len(day_list), 0)}
    if hours:
        result.update(hours=hours, quiet_days=0)
    words = netsetup.words(net_id, now, now - window * 86400)
    if words.setup:
        result["setup"] = words.setup
    result["causes"] = analyze(outages, day_list, eps, words)
    result["path_findings"] = path_findings(window, net_id, now)
    result["troubleshoot"] = outage_insights.collect(result, outages, net_id, now, data_since)
    try:
        result["charts"] = outage_charts.specs(window, outages, day_list, net_id, now)
    except Exception:                                  # a chart problem must never take the page down
        import logging
        logging.exception("outage charts failed")
        result["charts"] = []
    try:
        found = short_drops(blips, now - window * 86400, now)
        result["short_drops"] = {"count": len(found), "total_seconds": sum(d["seconds"] for d in found), "drops": found}
    except Exception:                                  # an extra list: never break the page
        import logging
        logging.exception("short drops failed")
    return result


# ------------------------------------------------------- rule-based causes
def _confidence(score):
    return "high" if score >= 0.75 else "medium" if score >= 0.4 else "low"


def analyze(outages, day_list, episodes, w=netsetup.UNSET):
    """Patterns across the outages -> ranked, plain-English probable causes. Association, never proof."""
    n = len(outages)
    if n < 3:
        return [{"id": "too_few", "title": "Too few outages to find a pattern", "confidence": "low",
                 "why": [f"Only {n} outage(s) in this range. Patterns need at least 3."], "try": ["Check back after more data has been collected."]}]
    out = []
    causes = Counter(o.get("cause", "unknown") for o in outages)
    flat = [i for d in day_list for i in d["outages"]]
    share = lambda k: causes.get(k, 0) / n
    local_hits = sum(1 for i in flat if i["flags"].get("own_equipment_fault"))
    local_known = sum(1 for i in flat if i["flags"].get("own_equipment_fault") is not None)
    local_clean = local_known and local_hits / local_known < 0.1

    # 1. provider line / modem vs. local equipment
    if share("provider") >= 0.4:
        why = [f"{causes['provider']} of {n} outages ({share('provider'):.0%}) happened with your {w.hop1} still answering but nothing beyond it - the break is between your {w.hop1} and the wider internet ({'the modem, ' if w.setup == 'router' else ''}the cable/fibre line, or the provider)."]
        if local_clean:
            why.append("The NetMonitor Tool's own cable and power were clean during these, so this is not the NetMonitor Tool's equipment.")
        score = share("provider") * (1.0 if local_clean else 0.7)
        out.append({"id": "provider", "title": "Provider's line or the modem", "confidence": _confidence(score), "score": score, "why": why,
                    "try": ["Power-cycle the modem" + ("" if w.at_modem else " (not just the router)") + " and note whether outages stop for a day or more.",
                            "Open your modem's status page: check downstream/upstream power and signal-to-noise, and the uncorrected-error counts.",
                            "Check the coax/fibre connectors at the modem and wall for looseness, kinks or corrosion.",
                            "Use the Incidents page to log a ticket and attach the case file - this is the evidence a provider technician needs."]})
    local = share("router") + share("no_link")
    if local >= 0.2 or (local_known and local_hits / local_known >= 0.2):
        why = []
        if local >= 0.2:
            why.append(f"{causes.get('router', 0) + causes.get('no_link', 0)} outage(s) were diagnosed as your {w.gw} or the Pi's own link failing.")
        if local_known and local_hits:
            why.append(f"{local_hits} outage(s) coincided with the Pi's Ethernet link changing, under-voltage or throttling.")
        score = max(local, local_hits / local_known if local_known else 0)
        title = "The modem, the Pi's cable or its power" if w.at_modem else "Your own equipment (router, cable or power)"
        out.append({"id": "local", "title": title, "confidence": _confidence(score), "score": score, "why": why,
                    "try": [f"Replace the Ethernet cable between the Pi and the {w.gw}; try a different {w.gw} port.",
                            "Use the official Pi power supply; under-voltage can make the network chip misbehave.",
                            "Check the modem's lights and temperature and any pending restart; if your provider supplied it, ask them to test or replace it."
                            if w.at_modem else "Check the router for overheating or a pending restart/firmware schedule."]})

    # 2. one target only
    if share("route") >= 0.3:
        out.append({"id": "single_target", "title": "Some 'outages' are just one server not answering", "confidence": "medium", "score": share("route"),
                    "why": [f"{causes['route']} of {n} outages ({share('route'):.0%}) were diagnosed 'one route only': other internet addresses still answered while the main ping target did not.",
                            "That is usually the target rate-limiting pings, or a congested path to it, not a lost connection."],
                    "try": ["In netmon.conf, set PING_TARGET to another reliable address (e.g. 1.1.1.1) and compare.",
                            "Treat these as minor; focus on the 'provider' outages."]})

    # 3. unstable episodes
    if episodes:
        big = max(episodes, key=lambda e: e["count"])
        in_ep = sum(e["count"] for e in episodes)
        start = datetime.fromisoformat(big["start"].replace("Z", "+00:00")).astimezone()
        end = datetime.fromisoformat(big["end"].replace("Z", "+00:00")).astimezone()
        why = [f"{in_ep} of {n} outages ({in_ep / n:.0%}) fell inside {len(episodes)} burst period(s) of 3+ outages less than 30 minutes apart.",
               f"The worst: {big['count']} outages between {_when(start, start, end)} and {_when(end, start, end)}, {_span(big['total_seconds'])} down in total."]
        prior = [d for d in day_list if d["date"] < start.strftime("%Y-%m-%d")]
        if len(prior) and big["count"] >= 8:
            avg = statistics.fmean(d["count"] for d in prior)
            if big["count"] > 3 * max(avg, 1):
                why.append(f"Earlier days averaged {avg:.0f} outages a day, so this is a sudden change, not a long-running habit.")
        out.append({"id": "bursts", "title": "Intermittent line instability (bursts rather than a steady fault)", "confidence": "medium" if in_ep / n > 0.6 else "low",
                    "score": in_ep / n,
                    "why": why + ["Bursts like this are typical of a failing connector or amplifier, a damaged line, water in the line, interference, or a neighbourhood node having trouble - things that come and go."],
                    "try": ["Ask the provider to check signal levels on your line during the burst and the node/neighbourhood status.",
                            "Look for anything that changed when the bursts began: new cable work, storms, a new device on the coax splitter."]})

    # 4. regular spacing (a scheduled cause)
    gaps = [(b["_start"] - a["_start"]) / 60 for a, b in zip(outages, outages[1:]) if b["_start"] - a["_start"] < 6 * 3600]
    if len(gaps) >= 6:
        med = _median(gaps)
        mad = _median([abs(g - med) for g in gaps])
        if med >= 3 and mad / med < 0.2:
            out.append({"id": "periodic", "title": "Something happening on a timer", "confidence": "medium", "score": 0.6,
                        "why": [f"Outages recur about every {med:.0f} minutes, much more regularly than chance would give."],
                        "try": [f"Look for a scheduled task: {'modem' if w.at_modem else 'router/modem'} auto-reboot or firmware check, DHCP lease renewal, a backup or sync job, a cron job on any device."]})

    # 5. time of day
    hours = Counter(datetime.fromtimestamp(o["_start"]).hour for o in outages)
    best = max(range(24), key=lambda h: hours.get(h, 0) + hours.get((h + 1) % 24, 0))
    in_window = hours.get(best, 0) + hours.get((best + 1) % 24, 0)
    if n >= 6 and in_window / n >= 0.5 and not episodes:
        label = f"{datetime(2000, 1, 1, best).strftime('%-I %p')} to {datetime(2000, 1, 1, (best + 2) % 24).strftime('%-I %p')}"
        out.append({"id": "time_of_day", "title": f"Mostly {label}", "confidence": "low", "score": in_window / n,
                    "why": [f"{in_window} of {n} outages ({in_window / n:.0%}) began in that two-hour window."],
                    "try": ["Late night/early morning suggests provider maintenance; evenings suggest neighbourhood congestion; midday suggests heat or a household device."]})

    # 6. warning before or sudden
    known = [i for i in flat if i["flags"].get("warning_before") is not None]
    if len(known) >= 5:
        warned = sum(1 for i in known if i["flags"]["warning_before"])
        sudden = len(known) - warned
        if sudden / len(known) >= 0.7:
            out.append({"id": "sudden", "title": "Drops arrive without warning", "confidence": "medium", "score": sudden / len(known),
                        "why": [f"In {sudden} of {len(known)} outages latency and loss were normal right up to the moment of the drop.",
                                "A sudden cut with no slow build-up fits a modem resync/reset, a connector fault or a provider-side reroute rather than congestion."],
                        "try": ["Check the modem's event log for 'resync', 'T3/T4 timeout' or 'ranging' entries at the same times."]})
        elif warned / len(known) >= 0.4:
            out.append({"id": "degrading", "title": "The line gets worse before it drops", "confidence": "medium", "score": warned / len(known),
                        "why": [f"In {warned} of {len(known)} outages latency or loss was already elevated in the 10 minutes before."],
                        "try": ["That points at deteriorating signal quality or congestion rather than a clean cut; ask the provider to monitor signal levels over time."]})

    if not out:
        out.append({"id": "unclear", "title": "No clear pattern yet", "confidence": "low", "score": 0,
                    "why": ["The outages don't concentrate in one cause, time or pattern."], "try": ["Keep collecting data; check back after more days."]})
    out.sort(key=lambda c: -c.get("score", 0))
    return out


# --------------------------------------------------------------------- AI
class AIError(Exception):
    pass


def ai_configured():
    return bool(config.get("ANTHROPIC_API_KEY"))


def _troubleshoot_digest(t):
    """Short plain-text results of the extra checks, so the AI sees what the rules already ruled in or out."""
    out = {}
    w = t.get("weather") or {}
    if w.get("findings"):
        out["weather_check"] = w["findings"][:3]
    c = t.get("compare") or {}
    if c.get("available"):
        out["worst_burst_vs_quiet_day"] = {"rows": [{"metric": r["label"], "during": r["during"], "quiet_day": r["quiet"], "clearly_worse": r["worse"]} for r in c["rows"]],
                                           "verdict": c["verdict"]}
    m = t.get("modem") or {}
    if m.get("state"):
        out["modem_signal"] = m["findings"] if m["state"] == "collecting" else "not being recorded"
    b = t.get("baseline") or {}
    if b.get("message"):
        out["versus_normal"] = b["message"]
    return out


def digest(summary):
    """The anonymous digest sent to the AI: times, durations, causes, flags. No addresses, names, location or network id."""
    outages = []
    for d in summary["day_list"]:
        for i in d["outages"]:
            outages.append({"day": d["date"], "at": datetime.fromtimestamp(i["start_ts"]).strftime("%H:%M"), "seconds": i["seconds"],
                            "diagnosis": i["cause"], "warning_before": i["flags"].get("warning_before"),
                            "own_equipment_fault": i["flags"].get("own_equipment_fault"),
                            "short_drops_before": i["flags"].get("short_drops_before"), "temp_f": i["temp_f"]})
    outages = outages[:150]
    layout = netsetup.describe(netsetup.for_setup(summary.get("setup")))
    return {**({"network_layout": layout} if layout else {}), "days_covered": summary["days"], "total_outages": summary["count"], "total_down_seconds": summary["total_seconds"],
            "quiet_days": summary["quiet_days"],
            "per_day": [{"date": d["date"], "count": d["count"], "down_seconds": d["total_seconds"], "longest_seconds": d["longest_seconds"],
                         "diagnoses": d["causes"]} for d in summary["day_list"]],
            "burst_periods": [{"count": e["count"], "down_seconds": e["total_seconds"],
                               "from": datetime.fromisoformat(e["start"].replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M"),
                               "to": datetime.fromisoformat(e["end"].replace("Z", "+00:00")).astimezone().strftime("%H:%M")} for e in summary["episodes"]],
            "troubleshooting": _troubleshoot_digest(summary.get("troubleshoot") or {}),
            "rule_based_findings": [{"title": c["title"], "confidence": c["confidence"], "why": c["why"]} for c in summary["causes"]],
            "outages": outages}


PROMPT = """You analyse home internet outage data for a non-expert homeowner. The data comes from a Raspberry Pi that pings the internet every minute and, when a check fails, probes its own link, the router and several public addresses.

Diagnosis meanings: "provider" = the modem still answered but nothing beyond it (line or provider); "route" = other internet addresses answered, only the main ping target failed (minor, often not a real outage); "brief" = it was back before the cause could be checked; "router" = the modem (the monitor's gateway) stopped answering; "no_link" = the monitor's own cable/link failed. Outages are measured at one-minute resolution, so most last about 1-4 minutes by construction.

Write a short report with these sections, in plain English, no jargon without explanation:
1. What happened - the story in 2-4 sentences, including any change over time.
2. Most likely causes - ranked, each with your confidence (high/medium/low), and the specific evidence in the data that supports it and anything that argues against it.
3. What to check next - concrete, ordered steps the homeowner can do, cheapest first.
4. What to tell the provider - 2-3 factual sentences they could read to support.

Be honest about uncertainty: this is correlation from limited data, not proof. Do not invent measurements that are not in the data. If the data is too thin for a conclusion, say so."""


def prompt(d):
    """PROMPT, plus how this network is wired when that is known."""
    layout = d.get("network_layout")
    if not layout:
        return PROMPT
    return PROMPT + "\n\n" + layout + ' Where the text above says "router" or "modem" for the monitor\'s gateway, use the names given in this layout.'


def _cache():
    try:
        with open(AI_CACHE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def cached_analysis(summary):
    key = hashlib.sha256(json.dumps(digest(summary), sort_keys=True).encode()).hexdigest()[:24]
    return _cache().get(key)


def ask_ai(summary, refresh=False):
    """Second opinion from Claude. Cached per digest so reopening the page costs nothing."""
    key_api = config.get("ANTHROPIC_API_KEY")
    if not key_api:
        raise AIError("No ANTHROPIC_API_KEY is set in netmon.conf.")
    d = digest(summary)
    key = hashlib.sha256(json.dumps(d, sort_keys=True).encode()).hexdigest()[:24]
    cache = _cache()
    if not refresh and key in cache:
        return {**cache[key], "cached": True}
    model = config.get("AI_MODEL", "claude-sonnet-5-5")
    try:
        r = requests.post(AI_URL, timeout=90, headers={"x-api-key": key_api, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                          json={"model": model, "max_tokens": 8000, "system": prompt(d),
                                "messages": [{"role": "user", "content": "Outage data (JSON):\n" + json.dumps(d, indent=1)}]})
    except requests.RequestException as e:
        raise AIError(f"Could not reach the AI service ({type(e).__name__}).")
    if r.status_code == 401:
        raise AIError("The AI service rejected the API key. Check ANTHROPIC_API_KEY in netmon.conf.")
    if r.status_code >= 400:
        raise AIError(f"The AI service returned an error (HTTP {r.status_code}).")
    try:
        text = "".join(b.get("text", "") for b in r.json()["content"] if b.get("type") == "text").strip()
    except (KeyError, ValueError, TypeError):
        raise AIError("The AI service returned an unexpected reply.")
    if not text:
        raise AIError("The AI service returned an empty reply.")
    result = {"text": text, "model": model, "generated": _iso(time.time())}
    cache[key] = result
    for old in sorted(cache, key=lambda k: cache[k].get("generated", ""))[:-AI_CACHE_MAX]:
        del cache[old]
    try:
        tmp = str(AI_CACHE) + ".tmp"
        with open(tmp, "w") as f:
            json.dump(cache, f)
        os.replace(tmp, AI_CACHE)
    except OSError:
        pass
    return {**result, "cached": False}


if __name__ == "__main__":
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 7
    json.dump(build(days, get_network_id()), sys.stdout, indent=1, default=str)
    print()
