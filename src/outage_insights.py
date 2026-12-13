#!/usr/bin/env python3
"""Troubleshooting extras for the Outage Summary page.

  * weather        - do outages line up with temperature, swings, humidity or rain? (weather_report, plus a same-hours-of-day control)
  * compare_quiet  - the worst burst set side by side with the same hours on a quiet day
  * modem          - cable-modem signal levels around the outages, or a plain statement that they are not being collected
  * baseline       - is this week worse than this connection's own normal?
  * provider_pack  - a plain-text evidence summary to send to the provider

Each piece is independent: one failing (no weather, no modem, no history) leaves the others and the page intact.
The calculations are pure functions over plain data so they can be tested without a database.
"""
import logging
import time
from datetime import datetime, timedelta

import requests

import config
import netsetup

BASELINE_MIN_DAYS = 7          # days of history needed before "normal" means anything
BASELINE_HOLDOUT_DAYS = 3      # the most recent days are compared TO the baseline, never part of it
BASELINE_MAX_DAYS = 28
WORSE_FACTOR = 2.0
WORSE_MIN_EXTRA = 3            # outages/day above normal: a jump from 0.2 to 0.5 a day is not news
MODEM_METRICS = {"snr": ("modem_ds_snr_min", "min"), "ds_max": ("modem_ds_power_max", "max"), "ds_min": ("modem_ds_power_min", "min"),
                 "us_max": ("modem_us_power_max", "max"), "uncorr": ("modem_uncorrected_delta", "sum"), "bad": ("modem_levels_bad", "max")}
LIMITS = {"ds_power": (-8.0, 8.0), "snr": 30.0, "us_power": (35.0, 51.0)}   # same limits modem_stats.py judges against


def _scope(net_id):
    return f" AND (network_id = '{net_id}' OR network_id = '')" if net_id else ""


def _series(measurement, field, agg, a, b, bucket, net_id):
    """{bucket_start_ts: value}; {} when the measurement does not exist or the query fails (never raises)."""
    q = (f'SELECT {agg}("{field}") AS v FROM "{measurement}" WHERE time >= {int(a)}s AND time <= {int(b)}s'
         f"{_scope(net_id)} GROUP BY time({int(bucket)}s)")
    try:
        r = requests.get(config.INFLUX_QUERY_URL, params={"db": config.INFLUX_DB, "q": q, "epoch": "s"}, timeout=15)
        r.raise_for_status()
        rows = r.json()["results"][0]["series"][0]["values"]
    except Exception:
        return {}
    return {int(t): v for t, v in rows if v is not None}


def _mean(xs):
    xs = list(xs)
    return sum(xs) / len(xs) if xs else None


def _local(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone()


def _span(seconds):
    seconds = round(seconds)
    return f"{seconds} sec" if seconds < 90 else f"{round(seconds / 60)} min" if seconds < 5400 else f"{seconds / 3600:.1f} hr"


# ------------------------------------------------------------------ weather
def weather(days, net_id):
    """weather_report over at least 30 days (it needs a week of weather to say anything), as plain data for the page."""
    import weather_report
    rep = weather_report.report(max(days, 30), net_id)
    factors = []
    for f in rep.get("factors", []):
        factors.append({"name": f["name"], "bands": f["bands"]})
    ctl = rep.get("same_hours")
    return {"enough": rep.get("enough", False), "findings": rep.get("findings", []), "hours_logged": rep.get("hours", 0),
            "outages_matched": rep.get("matched", 0), "factors": factors,
            "same_hours": {"label": ctl["label"], "share": ctl["share"], "bands": ctl["factor"]["bands"]} if ctl else None}


# ------------------------------------------------------------------ worst burst vs a quiet day
COMPARE_METRICS = [("Average latency", "ping_latency_ms", "mean", " ms", 1.5, 15), ("Packet loss", "packet_loss_percent", "mean", " %", None, 1.0),
                   ("Jitter", "ping_jitter_ms", "mean", " ms", 2.0, 5), ("Router response", "ping_gateway_ms", "mean", " ms", 2.0, 5)]


def worst_window(outages, episodes):
    """(start_ts, end_ts, label) of the worst burst period, or of the longest single outage when there are no bursts."""
    if episodes:
        e = max(episodes, key=lambda e: (e["count"], e["total_seconds"]))
        s, t = _local(e["start"]), _local(e["end"])
        return s.timestamp(), t.timestamp(), f"{s.strftime('%a %b %-d')}, {s.strftime('%-I:%M %p')} to {t.strftime('%-I:%M %p')} ({e['count']} outages)"
    if outages:
        o = max(outages, key=lambda o: o.get("seconds", 0))
        s = datetime.fromtimestamp(o["_start"])
        return o["_start"], o["_end"], f"{s.strftime('%a %b %-d, %-I:%M %p')} (the longest outage)"
    return None


def compare_quiet(outages, episodes, outage_days, days, net_id, now=None, series=None):
    """Same clock hours, worst burst vs the most recent day with no outage at all. Rows flag 'worse' only for a clear difference."""
    series = series or _series
    now = now or time.time()
    w = worst_window(outages, episodes)
    if not w:
        return {"available": False, "reason": "No outages to compare."}
    a, b, label = w
    pad = 600
    start_dt = datetime.fromtimestamp(a - pad)
    span_s = (b + pad) - (a - pad)
    quiet = None
    for back in range(1, days + 1):
        d = (datetime.fromtimestamp(now) - timedelta(days=back)).strftime("%Y-%m-%d")
        if d in outage_days:
            continue
        qa = start_dt.replace(year=int(d[:4]), month=int(d[5:7]), day=int(d[8:])).timestamp()
        if series("ping_latency_ms", "value", "mean", qa, qa + span_s, 60, net_id):
            quiet = (d, qa)
            break
    if not quiet:
        return {"available": False, "window": label, "reason": "No outage-free day with data to compare against yet: every day in this range had an outage, or the monitor wasn't running."}
    qd, qa = quiet
    rows = []
    w = netsetup.words(net_id)
    for name, m, agg, unit, ratio, extra in COMPARE_METRICS:
        if m == "ping_gateway_ms":
            name = f"{w.Gw} response"
        during = _mean(series(m, "value", agg, a - pad, b + pad, 60, net_id).values())
        calm = _mean(series(m, "value", agg, qa, qa + span_s, 60, net_id).values())
        if during is None and calm is None:
            continue
        worse = False
        if during is not None and calm is not None:
            worse = during - calm >= extra and (ratio is None or during >= ratio * max(calm, 0.1))
        rows.append({"label": name, "during": None if during is None else round(during, 1), "quiet": None if calm is None else round(calm, 1),
                     "unit": unit, "worse": worse})
    wx = {}
    for key, field in (("temp_c", "temp_c"), ("humidity", "humidity_pct")):
        for tag, (x, y) in (("during", (a - pad - 1800, b + pad + 1800)), ("quiet", (qa - 1800, qa + span_s + 1800))):
            wx[(key, tag)] = _mean(series("weather", field, "mean", x, y, 900, net_id).values())
    weather_row = None
    if wx[("temp_c", "during")] is not None and wx[("temp_c", "quiet")] is not None:
        f = lambda c: round(c * 9 / 5 + 32)
        weather_row = {"during": f"{f(wx[('temp_c', 'during')])}°F, {round(wx[('humidity', 'during')] or 0)}% humidity",
                       "quiet": f"{f(wx[('temp_c', 'quiet')])}°F, {round(wx[('humidity', 'quiet')] or 0)}% humidity"}
    worse_names = [r["label"].lower() for r in rows if r["worse"]]
    if worse_names:
        verdict = f"During the burst {', '.join(worse_names)} was clearly worse than on the quiet day, so the line was already struggling, not just dropping out."
    elif rows:
        verdict = "Latency, loss and jitter looked about the same as on the quiet day: the connection was fine until it suddenly dropped."
    else:
        verdict = ""
    return {"available": True, "window": label, "quiet_day": qd, "rows": rows, "weather": weather_row, "verdict": verdict}


# ------------------------------------------------------------------ modem signal levels
def modem_assess(data, burst_windows):
    """data: {key: {ts: value}} for MODEM_METRICS keys. Returns plain-English findings and whether any level is out of range."""
    findings, bad = [], False
    snr = [v for v in data.get("snr", {}).values()]
    if snr and min(snr) < LIMITS["snr"]:
        bad = True
        findings.append(f"Downstream signal-to-noise dropped to {min(snr):.1f} dB (should stay above {LIMITS['snr']:.0f}). A noisy line causes drops like these.")
    ds = list(data.get("ds_max", {}).values()) + list(data.get("ds_min", {}).values())
    if ds and (max(ds) > LIMITS["ds_power"][1] or min(ds) < LIMITS["ds_power"][0]):
        bad = True
        findings.append(f"Downstream power ranged {min(ds):.1f} to {max(ds):.1f} dBmV (healthy is {LIMITS['ds_power'][0]:.0f} to +{LIMITS['ds_power'][1]:.0f}).")
    us = list(data.get("us_max", {}).values())
    if us and not (LIMITS["us_power"][0] <= max(us) <= LIMITS["us_power"][1]):
        bad = True
        findings.append(f"Upstream power reached {max(us):.1f} dBmV (healthy is {LIMITS['us_power'][0]:.0f} to {LIMITS['us_power'][1]:.0f}). The modem is straining to be heard.")
    un = data.get("uncorr", {})
    if un and burst_windows:
        inside = [v for t, v in un.items() if any(a <= t <= b for a, b in burst_windows)]
        outside = [v for t, v in un.items() if not any(a <= t <= b for a, b in burst_windows)]
        if inside and sum(inside) > 0 and (not outside or sum(inside) / len(inside) > 5 * max(sum(outside) / max(len(outside), 1), 0.01)):
            bad = True
            findings.append(f"Uncorrectable errors (data the modem could not repair) were concentrated in the burst periods: {int(sum(inside)):,} then, against {int(sum(outside)):,} the rest of the time.")
    if not findings:
        findings.append("Signal levels stayed within the healthy range, including during the outages. That points away from the line's signal quality and towards the provider's network or the modem itself.")
    return findings, bad


def modem(days, net_id, burst_windows, now=None, series=None, settings=None):
    series = series or _series
    now = now or time.time()
    a = now - days * 86400
    data = {k: series(m, "value", agg, a, now, 3600, net_id) for k, (m, agg) in MODEM_METRICS.items()}
    have = any(data.values())
    if not have:
        configured = False
        try:
            import netsettings
            from network_id import get_network_id
            cfg = (settings if settings is not None else netsettings.get(net_id or get_network_id())).get("modem") or {}
            configured = bool(cfg.get("url"))
        except Exception:
            pass
        if configured:
            msg = ("A modem address is set but no readings have been recorded, so the Pi probably cannot reach the modem's status page "
                   "(a modem in router/gateway mode often hides it). Run `netmon modem-test` to see what it can read.")
        else:
            msg = ("Modem signal levels are not being recorded. They are the one measurement that can tell a failing line, the modem and the provider apart. "
                   "Enter the modem's status page address (often http://192.168.100.1/) for this location on the Locations page, then run `netmon modem-test` "
                   "to check the Pi can read it. If the Pi cannot reach it, open the modem's status page in a browser during a bad spell and screenshot the signal table.")
        return {"state": "not_collecting", "configured": configured, "message": msg}
    findings, bad = modem_assess(data, burst_windows)
    return {"state": "collecting", "levels_bad": bad, "findings": findings}


# ------------------------------------------------------------------ is this worse than normal?
def baseline(outages, data_since, now=None):
    """outages: dicts with _start. data_since: when monitoring began. Normal = outages/day before the most recent few days."""
    now = now or time.time()
    cut = now - BASELINE_HOLDOUT_DAYS * 86400
    start = max(data_since or now, now - BASELINE_MAX_DAYS * 86400)
    have = max((cut - start) / 86400, 0)
    if have < BASELINE_MIN_DAYS:
        return {"state": "learning", "have_days": round(have, 1), "need_days": BASELINE_MIN_DAYS,
                "message": (f"Still learning what's normal for this connection: {have:.1f} of the {BASELINE_MIN_DAYS} days of history needed before the most recent "
                            f"{BASELINE_HOLDOUT_DAYS} days. After that, this page will say whether a spell is worse than usual.")}
    before = [o for o in outages if start <= o["_start"] < cut]
    recent = [o for o in outages if o["_start"] >= cut]
    base_rate = len(before) / have
    recent_rate = len(recent) / BASELINE_HOLDOUT_DAYS
    base_min = sum(o.get("seconds", 0) for o in before) / have / 60
    recent_min = sum(o.get("seconds", 0) for o in recent) / BASELINE_HOLDOUT_DAYS / 60
    if recent_rate >= max(WORSE_FACTOR * base_rate, base_rate + WORSE_MIN_EXTRA):
        state, text = "worse", f"Worse than normal: {recent_rate:.1f} outages a day lately against {base_rate:.1f} usually."
    elif base_rate >= 1 and recent_rate <= 0.5 * base_rate:
        state, text = "better", f"Better than normal: {recent_rate:.1f} outages a day lately against {base_rate:.1f} usually."
    else:
        state, text = "normal", f"About normal: {recent_rate:.1f} outages a day lately against {base_rate:.1f} usually."
    return {"state": state, "message": text, "baseline_per_day": round(base_rate, 2), "recent_per_day": round(recent_rate, 2),
            "baseline_minutes_per_day": round(base_min, 1), "recent_minutes_per_day": round(recent_min, 1), "baseline_days": round(have, 1)}


def data_start(net_id, series=None):
    """Timestamp of the first stored ping, or None."""
    q = f"SELECT first(value) FROM ping_latency_ms WHERE time > 0s{_scope(net_id)}"
    try:
        r = requests.get(config.INFLUX_QUERY_URL, params={"db": config.INFLUX_DB, "q": q, "epoch": "s"}, timeout=15)
        r.raise_for_status()
        return int(r.json()["results"][0]["series"][0]["values"][0][0])
    except Exception:
        return None


# ------------------------------------------------------------------ the provider evidence pack
def provider_pack(summary, ts):
    """Plain text to paste into a support chat or email. Times and counts only: no addresses, names or location."""
    L = []
    n, days = summary["count"], summary["days"]
    L.append(f"INTERNET OUTAGE REPORT (last {days} days, generated {_local(summary['generated']).strftime('%a %b %-d %Y, %-I:%M %p')})")
    L.append("")
    L.append("HOW THIS WAS MEASURED")
    w = netsetup.for_setup(summary.get("setup"))
    L.append(f"A small device on my home network tests the connection every minute. When a test fails it checks its own cable, my {w.gw} and several "
             "separate public addresses, to work out where the break is.")
    L.append("")
    L.append("SUMMARY")
    L.append(f"- {n} outages on {len(summary['day_list'])} of the last {days} days, {_span(summary['total_seconds'])} of downtime in total, longest {_span(summary['longest_seconds'])}.")
    causes = {}
    own_faults = 0
    for d in summary["day_list"]:
        for o in d["outages"]:
            causes[o["cause"]] = causes.get(o["cause"], 0) + 1
            own_faults += bool(o["flags"].get("own_equipment_fault"))
    if causes.get("provider"):
        L.append(f"- In {causes['provider']} of {n} outages my {w.gw} was still working but nothing beyond it answered: the break was between my {w.gw} and the internet.")
    if causes.get("router"):
        L.append(f"- In {causes['router']} outages my {w.gw} itself did not answer.")
    L.append(f"- My own equipment was checked at each outage: {own_faults} fault(s) found with my cable or power.")
    if summary.get("path_findings"):
        L.append("")
        L.append("WHERE THE LOSS STARTS")
        L += [f"- {f}" for f in summary["path_findings"]]
    if summary["episodes"]:
        L.append("")
        L.append("BURST PERIODS (repeated drops within 30 minutes of each other)")
        for e in sorted(summary["episodes"], key=lambda e: e["start"]):
            s, t = _local(e["start"]), _local(e["end"])
            L.append(f"- {s.strftime('%a %b %-d, %-I:%M %p')} to {t.strftime('%-I:%M %p')}: {e['count']} outages, {_span(e['total_seconds'])} down")
    L.append("")
    L.append("DAY BY DAY")
    for d in sorted(summary["day_list"], key=lambda d: d["date"]):
        L.append(f"- {d['date']}: {d['count']} outages, {_span(d['total_seconds'])} down, longest {_span(d['longest_seconds'])}")
    if summary["quiet_days"]:
        L.append(f"- {summary['quiet_days']} other day(s) had no outage.")
    cmp_ = ts.get("compare") or {}
    if cmp_.get("available") and cmp_.get("verdict"):
        L.append("")
        L.append("WORST PERIOD VS A QUIET DAY")
        L.append(f"- {cmp_['window']} compared with {cmp_['quiet_day']} at the same hours. {cmp_['verdict']}")
    m = ts.get("modem") or {}
    if m.get("state") == "collecting":
        L.append("")
        L.append("MODEM SIGNAL LEVELS")
        L += [f"- {f}" for f in m["findings"]]
    w = ts.get("weather") or {}
    if w.get("enough") and w.get("findings"):
        L.append("")
        L.append("WEATHER")
        L += [f"- {f}" for f in w["findings"][:2]]
    b = ts.get("baseline") or {}
    if b.get("state") in ("worse", "better", "normal"):
        L.append("")
        L.append("COMPARED WITH NORMAL")
        L.append(f"- {b['message']}")
    L.append("")
    L.append("WHAT I AM ASKING FOR")
    L.append("1. A line test and a signal-level check on my connection, covering the times above.")
    L.append("2. A check of the local network node/neighbourhood equipment for faults at those times.")
    L.append("3. A technician visit if the cause is not found remotely.")
    L.append("4. A ticket or reference number for this report.")
    return "\n".join(L)


# ------------------------------------------------------------------ everything for the page
def collect(summary, outages, net_id, now=None, data_since=None):
    """The 'troubleshoot' section of the summary. Each part is isolated: a failure becomes {"error": ...} for that part only."""
    now = now or time.time()
    days, hours = summary["days"], summary.get("hours")
    windows = [(a - 1800, b + 1800) for a, b in ((_local(e["start"]).timestamp(), _local(e["end"]).timestamp()) for e in summary["episodes"])]
    outage_days = {d["date"] for d in summary["day_list"]}

    def safe(name, fn):
        try:
            return fn()
        except Exception as e:                       # one broken piece must never take the whole page down
            logging.exception("outage troubleshooting: %s failed", name)
            return {"error": f"{name} unavailable: {e}"}

    out = {
        "weather": safe("weather", lambda: weather(days, net_id)),
        "compare": safe("compare", lambda: compare_quiet(outages, summary["episodes"], outage_days, days, net_id, now)),
        "modem": safe("modem", lambda: modem(hours / 24 if hours else days, net_id, windows, now)),
    }
    if hours:                                        # a quiet-day comparison and a day-by-day report mean nothing over hours
        del out["compare"]
    import outage_summary
    base_outages = outage_summary.load_outages(BASELINE_MAX_DAYS, net_id, now)
    out["baseline"] = safe("baseline", lambda: baseline(base_outages, data_since or (base_outages[0]["_start"] if base_outages else now), now))
    if not hours:
        out["provider_pack"] = safe("provider pack", lambda: provider_pack(summary, out))
    return out
