#!/usr/bin/env python3
"""ISP evidence report: a dated, plain PDF of what your connection actually did
- outages with timestamps, speed against the plan you pay for, latency and
packet loss, and exactly how it was measured - suitable for a support case or
a service-credit request.

    evidence.py [days]        writes data/evidence/isp-evidence-<date>-<days>d.pdf, plus -drops.csv (every drop window) and -hops.csv (hop readings taken during drops)
or imported by monitor_api.py for the download button on the Report & Export page.
"""
import json
import logging
import re
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape

import requests

import beyond_modem
import blipmon
import config
import drop_points
import evidence_pack
import insights
import known_causes
import modem_stats
import multi_speed
import netsettings
import outage_diag
import router_analysis
import netsetup
from network_id import get_label, get_network_id, influx_scope, same_location_ids

LETTER = (612, 792)


# ----------------------------------------------------------------- data access
# Printed in both case files, which are sent to the provider. Fixed wording: it is never left to the AI.
FCC_NOTICE = ("If this matter is not looked into further and resolved, a formal complaint will be filed with the "
              "Federal Communications Commission (FCC).")
# Also fixed wording. Checked 2026-12-12: the FCC sets no minimum speed or uptime for home internet and broadband is not a
# common-carrier service (6th Circuit, January 2025), so nothing here may claim that a performance rule was broken.
FCC_RULES_HEADING = "FCC rules on broadband service"
FCC_RULES = (
    "Transparency rule (47 C.F.R. \u00a7 8.1(a)): a broadband provider must publicly disclose accurate information about its "
    "network management practices, performance and commercial terms, enough for consumers to make informed choices.",
    "Broadband labels, required under the same section, state each plan's typical download speed, upload speed and latency.",
    "Please send the label for this plan and explain how the service measured here compares with what is disclosed.",
    "When the FCC forwards a consumer complaint to a provider, the provider has 30 days to answer in writing, to both the "
    "FCC and the consumer.",
)
CASE_EXAMPLES = 5          # example rows from each long list in a case file

def _query(sql):
    r = requests.get(config.INFLUX_QUERY_URL, params={"db": config.INFLUX_DB, "q": sql, "epoch": "s"}, timeout=15)
    r.raise_for_status()
    try:
        s = r.json()["results"][0]["series"][0]
    except (KeyError, IndexError):
        return []
    return [dict(zip(s["columns"], row)) for row in s["values"]]


def _iso_query(sql):
    """Same, but with ISO timestamps (what insights.py expects)."""
    r = requests.get(config.INFLUX_QUERY_URL, params={"db": config.INFLUX_DB, "q": sql}, timeout=15)
    r.raise_for_status()
    try:
        s = r.json()["results"][0]["series"][0]
    except (KeyError, IndexError):
        return []
    return [dict(zip(s["columns"], row)) for row in s["values"]]


def timer_seconds(unit, default):
    try:
        text = (config.SYSTEMD_USER_DIR / f"{unit}.timer").read_text()
        total = 0
        for amount, u in re.findall(r"(\d+)\s*(min|s)?", re.search(r"OnUnitActiveSec=(.*)", text).group(1)):
            total += int(amount) * (60 if u == "min" else 1)
        return total or default
    except Exception:
        return default


def modem_section(nid, where, one):
    """Latest cable-modem reading plus the period's error count, or None if no modem is monitored here."""
    try:
        with open(modem_stats.SNAPSHOT) as f:
            snap = json.load(f)
    except (OSError, ValueError):
        return None
    if snap.get("network_id") not in (None, nid):
        return None
    unc = one(f"SELECT sum(value) AS v FROM modem_uncorrected_delta {where}").get("v")
    bad_now = one(f"SELECT max(value) AS v FROM modem_levels_bad {where}").get("v")
    return {"summary": snap["summary"], "time": snap["time"], "uncorrected_period": unc, "levels_bad_period": bad_now}


def add_router_lines(outages, days, nid):
    """Sets o["router"]: the distinct internet-link lines the router logged from shortly before each outage until shortly after.
    Returns the time of the earliest such line stored for the period, or None."""
    try:
        wan = [e for e in router_analysis.key_events(days + 1, nid) if e["type"] == "wan"]
    except Exception as e:                       # supporting detail only: the report must still be built without it
        logging.warning("evidence: router lines unavailable: %s", e)
        wan = []
    for o in outages:
        a = o["start"].timestamp() - router_analysis.MATCH_BEFORE_S
        b = o["end"].timestamp() + router_analysis.MATCH_AFTER_S
        o["router"] = list(dict.fromkeys(e["text"] for e in wan if a <= e["t"] <= b))[:3]
    return min((e["t"] for e in wan), default=None)


def outage_totals(outages, nid=None):
    """[(cause, count, total seconds, median seconds)], most frequent cause first."""
    by = {}
    for o in outages:
        by.setdefault(cause_label(o, nid), []).append(o["seconds"])
    return [(cause, len(s), sum(s), statistics.median(s)) for cause, s in sorted(by.items(), key=lambda kv: -len(kv[1]))]


def cause_label(o, nid=None):
    """An outage's likely cause, naming the gateway as the network was wired when it happened."""
    return outage_diag.labels(netsetup.words(nid, o["start"].timestamp() if o.get("start") else None)).get(o.get("cause"), "Not diagnosed")


def gather(days, network_id=None, end=None):
    """Everything the report needs for ONE location (the current one unless `network_id` is given), covering the `days` up to
    `end` (epoch seconds; now when not given)."""
    nid = network_id or get_network_id()
    ids = same_location_ids(nid)          # a router or modem swap at one address: its history is one record
    now = time.time()
    end_ts = min(end or now, now)
    since_ts = end_ts - days * 86400
    where = f"WHERE time > {int(since_ts)}s AND time <= {int(end_ts) + 1}s AND {influx_scope(ids)}"

    def one(sql):
        rows = _iso_query(sql)
        return rows[0] if rows else {}

    up = one(f"SELECT mean(value) AS m, count(value) AS n FROM network_up {where}")
    lat = one(f"SELECT mean(value) AS m, max(value) AS mx, percentile(value, 95) AS p95 FROM ping_latency_ms {where}")
    jit = one(f"SELECT mean(value) AS m FROM ping_jitter_ms {where}")
    loss = one(f"SELECT mean(value) AS m FROM packet_loss_percent {where}")
    bloat = one(f"SELECT mean(value) AS m FROM bufferbloat_increase_ms {where}")
    first = one(f"SELECT first(value) AS v FROM network_up {where}")
    outages_raw = _iso_query(f"SELECT value FROM network_outage_duration {where} ORDER BY time ASC")
    down_rows = _iso_query(f"SELECT value FROM speedtest_download_mbps {where} ORDER BY time ASC")
    up_rows = _iso_query(f"SELECT value FROM speedtest_upload_mbps {where} ORDER BY time ASC")

    from datetime import timedelta
    outages = []
    for r in outages_raw:
        end = insights._local(r["time"])
        diag = outage_diag.lookup(r["time"], network_id=ids)
        outages.append({"start": end - timedelta(seconds=r["value"]), "end": end, "seconds": r["value"],
                        "cause": diag["cause"] if diag else None, "cause_summary": diag["summary"] if diag else None})

    router_since = add_router_lines(outages, (now - since_ts) / 86400, ids)

    drops = [b for b in blipmon.load_blips(ids, since_ts) if b["target"] == "internet" and blipmon.trusted(b) and b["t"] <= end_ts]
    # periods the owner marked with a known cause (moving equipment, a support restart): left out of every count, listed instead
    known = known_causes.load(since_ts, end_ts)
    outages, drops, left_out = known_causes.split(known, outages, drops)
    keep_row = known_causes.outage_row_filter(known)

    def counted_query(sql):
        rows = _iso_query(sql)
        return [r for r in rows if keep_row(r)] if known and "network_outage_duration" in sql else rows
    seg = {}
    for target in ("gateway", "isp", "internet"):
        r = one(f"SELECT mean(value) AS v FROM blip_loss_percent {where} AND target = '{target}'{blipmon.segment_clause(target)}")
        if r.get("v") is not None:
            seg[target] = r["v"]
    if not blipmon.credible_loss(seg.get("isp"), seg.get("internet")):
        del seg["isp"]
    plan = insights.load_plan(nid)
    settings = netsettings.get(nid)
    by_cause = {}
    for o in outages:
        by_cause[o["cause"] or "unknown"] = by_cause.get(o["cause"] or "unknown", 0) + 1
    report = insights.isp_report(counted_query, where, days, plan, causes=by_cause, words=netsetup.words(nid, end_ts, since_ts))
    downs = [r["value"] for r in down_rows if r.get("value") is not None]
    ups = [r["value"] for r in up_rows if r.get("value") is not None]

    def stats(xs):
        if not xs:
            return None
        xs = sorted(xs)
        q = lambda p: xs[min(len(xs) - 1, int(p * len(xs)))]
        return {"n": len(xs), "min": xs[0], "p10": q(0.10), "median": statistics.median(xs), "max": xs[-1]}

    worst = sorted(({"time": insights._local(r["time"]), "value": r["value"]} for r in down_rows if r.get("value") is not None),
                   key=lambda r: r["value"])[:10]
    data = {
        "days": days, "generated": datetime.now().astimezone(), "network_id": nid, "plan": plan, "since_ts": since_ts, "end_ts": end_ts,
        "location": get_label(nid), "provider": settings["provider"],
        "uptime_pct": round(100 * up["m"], 3) if up.get("m") is not None else None, "samples": up.get("n", 0),
        "latency": lat, "jitter": jit.get("m"), "loss": loss.get("m"), "bloat": bloat.get("m"),
        "outages": outages, "router_since": router_since, "isp": report["isp"], "report": report,
        "down": stats(downs), "up": stats(ups), "worst_tests": worst,
        "below80": report["speed"]["share_below_80"],
        "below50": round(100 * sum(1 for d in downs if plan["down"] and d < 0.5 * plan["down"]) / len(downs)) if plan["down"] and downs else None,
        "ping_every": timer_seconds("netcheck", 60), "speed_every": timer_seconds("speed_logger", 900),
        "first_sample": insights._local(_iso_query(f"SELECT first(value) FROM network_up {where}")[0]["time"]) if first else None,
        "iface": config.NET_IFACE, "ping_target": config.PING_TARGET,
        "drops": insights.blip_report(drops, days, seg, net_id=nid),
        "words": netsetup.words(nid, end_ts, since_ts),
        "modem": modem_section(nid, where, one),
        "beyond": beyond_modem.section(ids, [{"start": o["start"].timestamp(), "end": o["end"].timestamp()} for o in outages], drops, _query),
        "servers": multi_speed.compare(multi_speed.reclassify([r for r in multi_speed.load(ids, since_ts) if r["t"] <= end_ts],
                                                              multi_speed.keywords(settings["provider"]["name"] or "", report["isp"].get("org") or "")),
                                       settings["provider"]["name"] or "your provider"),
        "drop_list": drops, "left_out": left_out, "known_periods": known,
    }
    if data["beyond"]:
        try:
            data["beyond"]["modem_ip"] = modem_stats.modem_host(nid)
        except Exception:
            pass
    windows = [(o["start"].timestamp(), o["end"].timestamp()) for o in outages] + [(b["t"], b["t"] + b["seconds"]) for b in drops]
    try:
        evidence_pack.gather(data, _query, since_ts, end_ts, drops, windows)
    except Exception as e:                       # the extra pages are a bonus: the report must still be built without them
        logging.warning("evidence: summary pack unavailable: %s", e)
    return data


# --------------------------------------------------------------------- the PDF
def fmt_dur(s):
    s = int(round(s))
    return f"{s // 3600}h {s % 3600 // 60}m" if s >= 3600 else f"{s // 60}m {s % 60:02d}s" if s >= 60 else f"{s}s"


def every(s):
    s = int(round(s))
    if s % 3600 == 0:
        n = s // 3600
        return "hour" if n == 1 else f"{n} hours"
    if s % 60 == 0:
        n = s // 60
        return "minute" if n == 1 else f"{n} minutes"
    return f"{s} seconds"


def days_label(days):
    return "day" if days == 1 else "days"


def build_pdf(path, d):
    from reportlab.lib.units import inch
    from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer
    import pdfutil

    kit = pdfutil.Kit()
    blue, orange = kit.blue, kit.orange
    H1, H2, B, S = kit.H1, kit.H2, kit.B, kit.S
    table = kit.table
    bars = lambda values, labels, line=None, color=blue, w=470, h=130: kit.bars(values, labels, line, color, w, h)
    footer = kit.footer(d["generated"], d.get("report_id"))

    r, sp, isp, plan = d["report"], d["report"]["speed"], d["isp"], d["plan"]
    voice = d["case"]["voice"] if d.get("case") else str          # a case file is read by the provider, not by "you"
    w = d.get("words") or netsetup.UNSET                          # what to call the device the monitor is cabled to
    at = lambda t: netsetup.words(d.get("network_id"), t)
    end = d["generated"]
    prov = d.get("provider") or {}
    provider = prov.get("name") or isp["org"] or "not detected"
    if prov.get("name") and isp["org"] and prov["name"].lower() not in isp["org"].lower():
        provider += f" (network registered to {isp['org']})"
    where = d["location"] if d.get("location") and d["location"] != d["network_id"] else None
    case = d.get("case")
    title = "Internet Service Case File" if case else "Internet Service Report"
    period = f"Period: {case['period']}. " if case else f"Period: last {d['days']:g} {days_label(d['days'])}, ending {end:%B %d, %Y}. "
    story = [Paragraph(title, H1),
             Paragraph((f"Location: {where}. " if where and not case else "") +
                       period +
                       f"Provider: {provider}"
                       f"{', account ' + prov['account'] if prov.get('account') else ''}. Public IP: {isp['current_ip'] or 'n/a'}"
                       f"{' (changed %d times)' % isp['ip_changes'] if isp['ip_changes'] else ''}.", B), Spacer(1, 8)]

    chunks = {"header": story}

    def part(name):
        chunks[name] = []
        return chunks[name]

    if d.get("pack"):
        part("pack_summary").extend(evidence_pack.summary_story(kit, d, bullets=not case, page_break=not case))

    # --- summary
    story = part("summary")
    delivered = f"{sp['plan_pct_down']}% of {plan['down']} Mbps" if sp["plan_pct_down"] is not None else "plan speed not set"
    rows = [["MEASURE", "RESULT"],
            ["Availability (ping to " + d["ping_target"] + ")", f"{d['uptime_pct']}%" if d["uptime_pct"] is not None else "n/a"],
            ["Outages", f"{len(d['outages'])}" + (f", {fmt_dur(sum(o['seconds'] for o in d['outages']))} total, longest {fmt_dur(max(o['seconds'] for o in d['outages']))}" if d["outages"] else "")],
            ["Median download / upload", f"{d['down']['median']:.0f} / {d['up']['median']:.0f} Mbps" if d["down"] and d["up"] else "n/a"],
            ["Download delivered vs plan", delivered],
            ["Speedtests below 80% / 50% of plan", f"{d['below80']}% / {d['below50']}% of {d['down']['n']} tests" if d["below80"] is not None else "n/a"],
            ["Latency (avg / 95th pct / max)", f"{d['latency'].get('m', 0):.0f} / {d['latency'].get('p95', 0):.0f} / {d['latency'].get('mx', 0):.0f} ms" if d["latency"].get("m") is not None else "n/a"],
            ["Jitter / packet loss (avg)", f"{(d['jitter'] or 0):.1f} ms / {(d['loss'] or 0):.2f}%"],
            ["Added delay under load (bufferbloat)", f"{d['bloat']:.0f} ms" if d["bloat"] is not None else "n/a"]]
    story += [Paragraph("Connection quality" if case else "Summary", H2), table(rows, [2.9 * inch, 3.9 * inch]), Spacer(1, 6)]
    for f in ([] if case else r["findings"]):                    # a case file states its findings once, on the cover
        story.append(Paragraph("&bull; " + voice(f).replace("&", "&amp;"), B))

    # --- speed
    story = part("speed")
    story.append(Paragraph(voice("Speed against your plan"), H2))
    if d["down"]:
        story.append(Paragraph("Average download per hour of day, from scheduled speedtests (local time). The dashed line is the plan speed.", S))
        story.append(bars(sp["down_by_hour"], [str(h) for h in range(24)], line=plan["down"] or None))
        ds, us = d["down"], d["up"]
        story.append(table([["", "TESTS", "MIN", "10TH PCT", "MEDIAN", "MAX"],
                            ["Download (Mbps)", ds["n"], f"{ds['min']:.0f}", f"{ds['p10']:.0f}", f"{ds['median']:.0f}", f"{ds['max']:.0f}"],
                            ["Upload (Mbps)", us["n"], f"{us['min']:.0f}", f"{us['p10']:.0f}", f"{us['median']:.0f}", f"{us['max']:.0f}"]],
                           [1.6 * inch] + [1.04 * inch] * 5))
        if d["worst_tests"]:
            story += [Spacer(1, 6), Paragraph("Ten slowest download tests", S),
                      table([["WHEN", "DOWNLOAD (Mbps)", "% OF PLAN"]] +
                            [[f"{w['time']:%Y-%m-%d %H:%M}", f"{w['value']:.0f}",
                              f"{100 * w['value'] / plan['down']:.0f}%" if plan["down"] else "-"] for w in d["worst_tests"]],
                            [2.2 * inch, 2.2 * inch, 2.2 * inch])]
    else:
        story.append(Paragraph("No speedtests were recorded in this period.", B))

    # --- outages
    story = part("left_out")
    if d.get("left_out"):
        lo = d["left_out"]
        n_o, n_d = sum(len(x["outages"]) for x in lo), sum(len(x["drops"]) for x in lo)
        story.append(Paragraph("Left out: periods with a known cause", H2))
        story.append(Paragraph(f"{n_o} outage(s) and {n_d} short drop(s) fall in periods marked as having a known cause that is not a fault "
                               "on the line, so they are left out of every count, table and chart in this report. They are listed here so "
                               "nothing is hidden. The connection-wide averages (uptime, latency, loss) still include these minutes.", S))
        story.append(table([["FROM", "TO", "REASON", "LEFT OUT"]] +
                           [[f"{datetime.fromtimestamp(x['period']['start']).astimezone():%Y-%m-%d %H:%M}",
                             f"{datetime.fromtimestamp(x['period']['end']).astimezone():%H:%M}",
                             Paragraph(escape(x["period"]["reason"]), S),
                             Paragraph(f"{len(x['outages'])} outage(s), {fmt_dur(sum(o['seconds'] for o in x['outages']))}; "
                                       f"{len(x['drops'])} drop(s), {sum(b['seconds'] for b in x['drops'])} s", S)] for x in lo],
                           [1.3 * inch, 0.6 * inch, 3.0 * inch, 1.9 * inch]))

    story = part("outages")
    story.append(Paragraph("Outages" if case else "Outage log", H2))
    if d["outages"]:
        shown = sorted(d["outages"], key=lambda o: o["start"])
        cap = CASE_EXAMPLES if case else 60
        story.append(Paragraph(f"{len(shown)} outage(s). An outage is recorded when the monitor cannot reach {d['ping_target']} on consecutive checks, "
                               f"and its duration runs to the first successful check afterwards. Times are local."
                               + (f" The {cap} {'longest' if case else 'most recent'} are shown{'; the spreadsheets list every one' if case else ''}."
                                  if len(shown) > cap else ""), S))
        if case:
            story += [table([["LIKELY CAUSE", "OUTAGES", "DOWNTIME", "TYPICAL LENGTH"]] +
                            [[cause, n, fmt_dur(total), fmt_dur(typical)] for cause, n, total, typical in outage_totals(shown, d.get("network_id"))],
                            [2.9 * inch, 1.0 * inch, 1.5 * inch, 1.4 * inch]), Spacer(1, 8), Paragraph("The longest", S)]
        listed = sorted(sorted(shown, key=lambda o: -o["seconds"])[:cap], key=lambda o: o["start"]) if case else shown[-cap:]
        with_router = any(o.get("router") for o in listed)
        head = ["START", "END", "DURATION", "LIKELY CAUSE"] + (["ROUTER LOGGED"] if with_router else [])
        rows = [[f"{o['start']:%Y-%m-%d %H:%M:%S}", f"{o['end']:%Y-%m-%d %H:%M:%S}", fmt_dur(o["seconds"]),
                 cause_label(o, d.get("network_id"))] for o in listed]
        widths = [1.7 * inch, 1.7 * inch, 1.0 * inch, 2.4 * inch]
        if with_router:
            for row, o in zip(rows, listed):
                row[3] = Paragraph(escape(row[3]), S)
                row.append(Paragraph("<br/>".join(escape(t) for t in o["router"]) or "-", S))
            widths = [1.5 * inch, 1.5 * inch, 0.75 * inch, 1.45 * inch, 1.6 * inch]
        story.append(table([head] + rows, widths))
        if with_router:
            n = sum(1 for o in listed if o.get("router"))
            story += [Spacer(1, 4), Paragraph(f"Router logged: the router's own internet-link lines from {router_analysis.MATCH_BEFORE_S // 60} minute before an outage "
                      f"to {router_analysis.MATCH_AFTER_S // 60} minutes after it. {n} of the {len(listed)} outages listed have one. "
                      f"The earliest such line stored for this period is from {datetime.fromtimestamp(d['router_since']):%Y-%m-%d %H:%M}, "
                      "so outages well before then cannot have one. This is supporting evidence, not proof "
                      "of a cause: some lines can fall near an outage by chance, the router sends them over an unprotected log that a device on the home network "
                      "could imitate, and a dash only means no such line is stored."
                      + (voice(" Your router is on a separate modem port, not on the path the monitor measures, so these lines are only its own view.")
                         if w.setup == "modem" else ""), S)]
        explained = [o for o in shown if o["cause"] in ("provider", "router", "no_link", "route")]
        if explained:
            story += [Spacer(1, 4), Paragraph(voice(f"How the cause was determined: during each outage the monitor pinged the {w.gw} and several public "
                      f"addresses. <b>Provider connection</b> means the {w.gw} still answered but nothing beyond it did; "
                      f"<b>{outage_diag.labels(w)['router']}</b> means the {w.gw} itself stopped answering."), S)]
        if any(r["outages"]["by_hour"]):
            story += [Spacer(1, 6), KeepTogether([Paragraph("Outage starts by hour of day", S), bars(r["outages"]["by_hour"], [str(h) for h in range(24)], color=orange, h=110)])]
    else:
        story.append(Paragraph("No outages were recorded in this period.", B))

    # --- cable modem
    story = part("modem")
    mo = d.get("modem")
    if mo:
        s = mo["summary"]
        story.append(Paragraph("Cable modem signal", H2))
        story.append(Paragraph("Levels read from the customer's own cable modem. Healthy ranges: downstream power -7 to +7 dBmV, SNR 33 dB or better, "
                               "upstream power 35 to 51 dBmV, uncorrectable errors near zero.", S))
        rows = [["MEASURE", "LATEST READING", "HEALTHY RANGE"]]
        if "ds_power_min" in s:
            rows.append(["Downstream power", f"{s['ds_power_min']:+.1f} to {s['ds_power_max']:+.1f} dBmV", "-7 to +7 dBmV"])
        if "ds_snr_min" in s:
            rows.append(["Downstream SNR (lowest channel)", f"{s['ds_snr_min']:.1f} dB", "33 dB or better"])
        if "us_power_min" in s:
            rows.append(["Upstream power", f"{s['us_power_min']:.1f} to {s['us_power_max']:.1f} dBmV", "35 to 51 dBmV"])
        rows.append(["Downstream channels locked", f"{s['ds_locked']} of {s['ds_channels']}", "all"])
        if mo.get("uncorrected_period") is not None:
            rows.append(["New uncorrectable errors in this period", f"{mo['uncorrected_period']:.0f}", "near zero"])
        story.append(table(rows, [2.6 * inch, 2.2 * inch, 2.0 * inch]))
        for p in s["problems"]:
            story.append(Paragraph("&bull; Out of range: " + p.replace("&", "&amp;"), B))

    # --- speed by server
    story = part("servers")
    sv = d.get("servers") or {}
    if sv.get("servers"):
        story.append(Paragraph("Speed by test server", H2))
        story.append(Paragraph("Speedtests to the provider's own server and to servers on other networks.", S))
        if sv.get("finding"):
            story.append(Paragraph("&bull; " + sv["finding"].replace("&", "&amp;"), B))
        story.append(table([["SERVER", "NETWORK", "DOWNLOAD", "UPLOAD", "PING", "TESTS"]] +
                           [[f"{s['name']} ({s['location']})", "provider's own" if s["kind"] == "isp" else "other", f"{s['down']:.0f} Mbps", f"{s['up']:.0f} Mbps",
                             f"{s['ping']:.0f} ms", s["tests"]] for s in sv["servers"]], [2.5 * inch, 1.1 * inch, 0.9 * inch, 0.8 * inch, 0.7 * inch, 0.6 * inch]))

    # --- short drops
    story = part("drops")
    dr = d.get("drops") or {}
    if dr.get("count") or dr.get("segment_loss"):
        story.append(Paragraph("Short drops (under a minute)", H2))
        hop_name = drop_points.where_label(d.get("drop_list") or [], prov.get("name") or "")
        story.append(Paragraph(voice(f"The monitor also pings your {w.gw}, your provider's first hop and the internet once per second. "
                                     "A drop is two or more lost packets in a row.")
                               + (f" The provider router watched: {escape(hop_name)}." if hop_name else ""), S))
        for line in dr["findings"]:
            story.append(Paragraph("&bull; " + voice(line).replace("&", "&amp;"), B))
        if dr["worst"] and not case:                                # a case file lists the longest drops in detail in its appendix
            story += [Spacer(1, 6), Paragraph("Longest short drops", S),
                      table([["WHEN", "LENGTH", "ALSO LOST PACKETS AT"]] +
                            [[datetime.fromtimestamp(x["t"]).astimezone().strftime("%Y-%m-%d %H:%M:%S"), ("about " if x.get("estimated") else "") + f"{x['seconds']} s",
                              (hop_name if x["where"] == "isp" and hop_name else voice(insights.where_labels(at(x["t"])).get(x["where"], "unknown")).capitalize())
                              if x["where"] in ("gateway", "isp")
                              else {"beyond": "Nothing else (loss beyond the provider's first hop)",
                                    "upstream": voice(f"Not your {at(x['t']).gw} (first hop not measured)")}.get(x["where"], "-")]
                             for x in dr["worst"]], [2.0 * inch, 1.0 * inch, 3.8 * inch])]
        if any(dr["by_hour"]):
            story += [Spacer(1, 6), KeepTogether([Paragraph("Short drops by hour of day", S), bars(dr["by_hour"], [str(h) for h in range(24)], color=orange, h=100)])]

    if d.get("pack"):
        for name, flow in evidence_pack.detail_story(kit, d, parts=True).items():
            part("pack_" + name).extend(flow)

    # --- beyond the modem
    story = part("beyond")
    bm = d.get("beyond")
    if bm and bm.get("headline"):
        story.append(Paragraph("Beyond the modem", H2))
        story.append(Paragraph(bm["headline"].replace("&", "&amp;"), B))
        if bm.get("before"):
            story.append(Paragraph(f"{bm['before']} earlier event(s) are left out: the modem check began "
                                   f"{datetime.fromtimestamp(bm['first']).astimezone():%Y-%m-%d %H:%M}.", S))
        if bm["events"]:
            story += [Spacer(1, 4), table([["WHEN", "WHAT", "LENGTH", "MODEM"]] +
                                          [[datetime.fromtimestamp(e["t"]).astimezone().strftime("%Y-%m-%d %H:%M:%S"), "Outage" if e["kind"] == "outage" else "Short drop",
                                            fmt_dur(e["seconds"]), beyond_modem.LABELS[e["modem"]]]
                                           for e in beyond_modem.table_events(bm["events"], CASE_EXAMPLES if case else beyond_modem.TABLE_ROWS)], [1.9 * inch, 1.0 * inch, 1.0 * inch, 2.9 * inch])]
            limit = CASE_EXAMPLES if case else beyond_modem.TABLE_ROWS
            if len(bm["events"]) > limit:
                story.append(Paragraph(f"{limit} of {len(bm['events'])} events shown: those where the modem was unreachable first, then the most recent.", S))
        story += [Spacer(1, 4), Paragraph(beyond_modem.method_note(bm.get("modem_ip")), S)]

    # --- method
    story = part("method")
    signoff = [] if case else [Spacer(1, 14), table([["Prepared for:", "", "Account / ticket #:", ""], ["Date:", "", "Contact:", ""]],
                                                    [1.1 * inch, 2.3 * inch, 1.3 * inch, 2.1 * inch], header=False, zebra=False)]
    story.append(KeepTogether([
        Paragraph("How this was measured", H2),
        Paragraph(f"A Raspberry Pi connected to the network by {d['iface']} runs the Pi Network Monitor software. It pings {d['ping_target']} "
                  f"(a public server beyond the provider's network) every {every(d['ping_every'])} to detect outages, measures latency, jitter and packet loss every few minutes, "
                  f"and runs an Ookla speedtest every {every(d['speed_every'])}. All readings are stored with timestamps in a local database. "
                  f"Data covers {d['samples']} connectivity checks"
                  f"{' from ' + format(d['first_sample'], '%Y-%m-%d') if d['first_sample'] else ''}.", B),
        Spacer(1, 4),
        Paragraph(f"Limits worth knowing: speedtests measure to one test server and can be lower than the line's capability if the Pi, cable or {w.gw} is the "
                  f"bottleneck. An outage here means the Pi could not reach the test target; it can also be caused by {'the ' + w.gw if w.at_modem else 'the home ' + w.gw} or the Pi itself, "
                  "so rule those out (reboot, test with a second device) before attributing it to the provider."
                  + (f" Since {d['pack']['move']:%Y-%m-%d %H:%M} the monitor has been cabled directly into the provider's gateway, so no customer "
                     "router is in the path for readings taken after that." if (d.get("pack") or {}).get("move") else ""), S)] + ([Spacer(1, 4), Paragraph(case["method"], B)] if case else []) + signoff))

    if case:
        story = case["assemble"](kit, chunks)
    else:
        order = ("header", "pack_summary", "summary", "speed", "left_out", "outages", "modem", "servers", "drops", "pack_path", "pack_incidents",
                 "beyond", "method")
        story = [f for name in order for f in chunks.get(name, [])]

    Path(path).parent.mkdir(parents=True, exist_ok=True)
    SimpleDocTemplate(str(path), pagesize=LETTER, leftMargin=0.75 * inch, rightMargin=0.75 * inch, topMargin=0.7 * inch,
                      bottomMargin=0.8 * inch, title=title, author="Pi Network Monitor").build(story, onFirstPage=footer, onLaterPages=footer)
    return str(path)


def main(argv):
    days = float(argv[1]) if len(argv) > 1 else 30
    out = config.DATA_DIR / "evidence" / f"isp-evidence-{datetime.now():%Y%m%d}-{days:g}d.pdf"
    import ledger
    data = gather(days)
    data["report_id"] = ledger.next_id()
    path = build_pdf(out, data)
    ledger.record_file(path, "evidence", meta={"days": days})
    print(path, "(" + data["report_id"] + ")")
    if data.get("pack"):
        for extra in evidence_pack.write_csvs(str(out)[:-len(".pdf")], data):
            print(extra)


if __name__ == "__main__":
    main(sys.argv)
