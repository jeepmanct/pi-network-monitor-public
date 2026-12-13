#!/usr/bin/env python3
"""Extra material for the ISP evidence report: the one-page summary, the before/after-the-move split, credibility checks (clock,
fixed-time baseline, speed near drops), where loss first appears along the path, and the CSV files saved beside the PDF.

If the monitor was moved from behind the router to the modem, set MODEM_MOVE_AT (local time) in netmon.conf. Measurements from
before then include the router and the Wi-Fi/cable between router and modem, so the report keeps the two periods apart instead of
blending them. Unset (the default), there is one period.

Everything here reads data the monitor already stores; nothing measures anything.
"""
import csv
import statistics
from collections import defaultdict
from datetime import datetime

import clock_sync
import config
import daily_baseline
import drop_probe
import gateway_check
import hop_loss
import known_causes
import web_check
import incidents
import netsetup
from netsetup import move_time  # noqa: F401 (part of this module's interface)
from network_id import influx_scope, same_location_ids
from spans import within

NEAR_S = 600                         # a speedtest within this long of a drop counts as "near" it
# outage_diag causes where the gateway still answered while nothing beyond it did
MODEM_ANSWERED = {"provider", "route"}
GATEWAY_DOWN = {"router", "no_link"}


def period_labels(move):
    if not move:
        return "", "Whole period"
    return f"Before {move:%Y-%m-%d %H:%M} (measured behind the router)", "Since the move to the modem"


def period_of(ts, move):
    return "before" if move and ts < move.timestamp() else "since"


def modem_answered(cause):
    """True/False/None: did the gateway answer while the outage lasted?"""
    return True if cause in MODEM_ANSWERED else False if cause in GATEWAY_DOWN else None


def period_stats(outages, drops, move):
    """{"before": {...}, "since": {...}}: outage count, downtime, how many were 'gateway answered, nothing beyond', and short drops."""
    out = {k: {"outages": 0, "downtime": 0, "answered": 0, "diagnosed": 0, "drops": 0} for k in ("before", "since")}
    for o in outages:
        p = out[period_of(o["start"].timestamp(), move)]
        p["outages"] += 1
        p["downtime"] += o["seconds"]
        a = modem_answered(o.get("cause"))
        if a is not None:
            p["diagnosed"] += 1
            p["answered"] += bool(a)
    for b in drops:
        out[period_of(b["t"], move)]["drops"] += 1
    for p in out.values():
        p["share"] = round(100 * p["answered"] / p["diagnosed"]) if p["diagnosed"] else None
    return out


def daily_table(hourly, outages, move):
    """Per local day: average loss (from hourly averages of the 1-per-second internet pings), outages and downtime.
    `hourly` is [(epoch_seconds, loss_percent)]. Returns a list of dicts sorted by date."""
    days = defaultdict(lambda: {"loss": [], "outages": 0, "down": 0})
    for t, v in hourly:
        if v is not None:
            days[datetime.fromtimestamp(t).strftime("%Y-%m-%d")]["loss"].append(v)
    for o in outages:
        d = days[o["start"].strftime("%Y-%m-%d")]
        d["outages"] += 1
        d["down"] += o["seconds"]
    out = []
    for date in sorted(days):
        d = days[date]
        day_start = datetime.strptime(date, "%Y-%m-%d").astimezone().timestamp()
        period = ("since" if not move or day_start >= move.timestamp() else "before" if day_start + 86400 <= move.timestamp() else "move day")
        out.append({"date": date, "loss": round(statistics.fmean(d["loss"]), 3) if d["loss"] else None, "outages": d["outages"],
                    "down": d["down"], "period": period})
    return out


def speed_near_drops(tests, windows, plan_down, near=NEAR_S):
    """Speedtests (epoch, Mbps) taken within `near` seconds of a drop or outage window versus all others.
    Returns {"near": {n, median, pct}, "quiet": {...}} (None for an empty group)."""
    groups = {"near": [], "quiet": []}
    hit = within(windows, near)
    for t, v in tests:
        groups["near" if hit(t) else "quiet"].append(v)

    def stat(xs):
        if not xs:
            return None
        m = statistics.median(xs)
        return {"n": len(xs), "median": round(m, 1), "pct": round(100 * m / plan_down) if plan_down else None}
    return {k: stat(v) for k, v in groups.items()}


def burst_summary(probes):
    """Counts of what the fast bursts taken during drops showed."""
    kinds = defaultdict(int)
    for p in probes:
        kinds[p["kind"]] += 1
    return {"n": len(probes), "kinds": dict(kinds)}


def incident_lines(nid, a, b):
    """The Incidents page's tickets timeline for the period: [{"start", "title", "status", "tickets"}], oldest first."""
    try:
        items = incidents.list_all(nid)
    except Exception:
        return []
    out = []
    for i in items:
        if i["start"] <= b and (i.get("end") or i["start"]) >= a - 86400:
            out.append({"start": datetime.fromtimestamp(i["start"]).astimezone(), "title": i["title"], "status": i["status"],
                        "tickets": incidents.tickets(i), "contacts": len(i["contacts"])})
    return sorted(out, key=lambda x: x["start"])


def gather(d, query, since_ts, now_ts, drops, windows):
    """Add d["pack"] to the report data. `query(sql)` returns rows as dicts with epoch times; `windows` are (start, end) epoch
    pairs of outages and trusted drops."""
    nid = d["network_id"]
    move = netsetup.move_for(nid)
    w = netsetup.words(nid, now_ts, since_ts)
    ids = same_location_ids(nid)
    where = f"WHERE time > {int(since_ts)}s AND time <= {int(now_ts) + 1}s AND {influx_scope(ids)}"
    try:
        hourly = [(r["time"], r["v"]) for r in query(f"SELECT mean(value) AS v FROM blip_loss_percent {where} AND target = 'internet' GROUP BY time(1h) fill(none)")]
    except Exception:
        hourly = []
    if not hourly:
        try:
            hourly = [(r["time"], r["v"]) for r in query(f"SELECT mean(value) AS v FROM packet_loss_percent {where} GROUP BY time(1h) fill(none)")]
        except Exception:
            hourly = []
    try:
        tests = [(r["time"], r["value"]) for r in query(f"SELECT value FROM speedtest_download_mbps {where}") if r.get("value") is not None]
    except Exception:
        tests = []
    try:
        synced = query(f"SELECT mean(value) AS v FROM clock_synchronized {where}")
        synced_pct = 100 * synced[0]["v"] if synced and synced[0].get("v") is not None else None
    except Exception:
        synced_pct = None
    skip = known_causes.covered(d.get("known_periods") or [])      # periods with a known cause (see known_causes.py)
    probes = [p for p in drop_probe.load(ids, since_ts) if p["t"] <= now_ts and not skip(p["t"])]
    log = [r for r in hop_loss.load_log(ids, since_ts) if r["t"] <= now_ts and not skip(r["t"])]
    # hops that never answer pings are flagged, and bursts recorded before that was known are classified again
    silent = hop_loss.silent_hops(hop_loss.load_log() + probes)
    probes = [hop_loss.mark_silent(p, silent) for p in probes]
    probes = [dict(p, kind=drop_probe.classify(p)) for p in probes]
    log = [hop_loss.mark_silent(r, silent) for r in log]
    hit = within(windows, 300)
    near_log = [r for r in log if hit(r["t"])]
    d["pack"] = {
        "move": move, "words": w, "network_id": nid, "labels": period_labels(move), "periods": period_stats(d["outages"], drops, move),
        "daily": daily_table(hourly, d["outages"], move), "speed": speed_near_drops(tests, windows, d["plan"]["down"]),
        "clock": clock_sync.status(), "clock_pct": synced_pct, "clock_text": clock_sync.sentence(clock_sync.status(), synced_pct),
        "baseline": daily_baseline.summary([r for r in daily_baseline.load(ids, since_ts) if r.get("t", 0) <= now_ts]),
        "probes": probes, "bursts": burst_summary(probes),
        "path_findings": hop_loss.where_loss_starts(probes) or hop_loss.where_loss_starts(near_log),
        "path_all": hop_loss.where_loss_starts(log), "hop_log_near": near_log, "hop_log": log, "hop_runs": len(log),
        "incidents": incident_lines(ids, since_ts, now_ts),
    }
    return d["pack"]


# ----------------------------------------------------------------- summary lines
def duration(s):
    s = int(round(s))
    return f"{s // 3600}h {s % 3600 // 60}m" if s >= 3600 else f"{s // 60}m {s % 60:02d}s" if s >= 60 else f"{s}s"


def findings(pack):
    """The credibility and path bullets for the summary page, plain English."""
    out = []
    w = pack.get("words") or netsetup.UNSET
    p = pack["periods"]["since"]
    if p["diagnosed"]:
        # "since the move" counts only readings taken since it, so it names today's device even when the whole period spans the move
        now_w = netsetup.words(pack.get("network_id")) if pack.get("move") else w
        lead, box = ("Since the move to the modem: in", now_w.hop1) if pack.get("move") else ("In", w.either)
        out.append(f"{lead} {p['answered']} of {p['diagnosed']} outages ({p['share']}%) the {box} kept answering but nothing beyond it did."
                   + (f" The other {p['outages'] - p['diagnosed']} were too brief, or had no reading of the {box} during them, to judge either way."
                      if p["outages"] > p["diagnosed"] else ""))
    b = pack["bursts"]
    if b["n"]:
        k = b["kinds"]
        parts = [f"{k[x]} {label}" for x, label in (("clean_outage", f"clean outage(s) ({w.hop1} answered, nothing beyond)"), ("partial_loss", "partial loss"),
                                                    ("modem_down", f"{w.hop1} not answering"), ("recovered", "already recovered")) if k.get(x)]
        out.append(f"Fast bursts taken at the start of {b['n']} drops: " + ", ".join(parts) + ".")
    out += pack["path_findings"][:2]
    web = web_check.finding(pack["probes"], pack.get("hop_log", []))
    if web:
        out.append(web)
    out.append(pack["clock_text"])
    bl = pack["baseline"]
    if bl:
        out.append(f"Fixed-time wired baseline ({bl['runs']} night{'s' if bl['runs'] != 1 else ''}, same time and targets each day): average loss "
                   f"{bl['avg_loss']}%, worst night {bl['worst_loss']}%, {bl['clean_runs']} with no loss"
                   + (f", average delay {bl['avg_rtt']} ms." if bl["avg_rtt"] is not None else "."))
    else:
        out.append("The daily fixed-time wired baseline has not run yet in this period.")
    sp = pack["speed"]
    if sp["near"] and sp["quiet"]:
        pct = lambda x: f" ({x['pct']}% of plan)" if x["pct"] is not None else ""
        out.append(f"Download speed within {NEAR_S // 60} minutes of a drop: median {sp['near']['median']:.0f} Mbps{pct(sp['near'])} over {sp['near']['n']} tests, "
                   f"against {sp['quiet']['median']:.0f} Mbps{pct(sp['quiet'])} over {sp['quiet']['n']} tests at quiet times.")
    elif sp["quiet"]:
        out.append("No speedtest ran within %d minutes of a drop, so speed near drops cannot be compared." % (NEAR_S // 60))
    inc = pack["incidents"]
    if inc:
        t = sorted({x for i in inc for x in i["tickets"]})
        out.append(f"Incidents page: {len(inc)} incident(s) in this period" + (f", {len(t)} provider ticket number(s) logged." if t else ".") + " Timeline on a later page.")
    return out


# ----------------------------------------------------------------------- CSV
def _local(ts):
    return datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def drop_rows(d):
    """Every outage and trusted short drop in the period as CSV rows, with what the burst taken at the time showed."""
    pack, move = d["pack"], d["pack"]["move"]
    rows = []
    for o in d["outages"]:
        s, e = o["start"].timestamp(), o["end"].timestamp()
        rows.append(("outage", s, e, o["seconds"], o.get("cause") or "unknown", modem_answered(o.get("cause")), {}))
    for b in d.get("drop_list", []):
        a = {"gateway": False, "isp": True, "beyond": True, "upstream": True}.get(b.get("where"))
        rows.append(("short drop", b["t"], b["t"] + b["seconds"], b["seconds"], b.get("where", "unknown"), a, b))
    out = []
    for kind, s, e, secs, cause, answered, b in sorted(rows, key=lambda r: r[1]):
        also, points = b.get("also") or {}, b.get("points") or {}
        probe = next(iter(drop_probe.near(pack["probes"], s, e)), None)
        out.append([("before move (behind router)" if period_of(s, move) == "before" else "since move (at modem)") if move else "", kind, _local(s), _local(e), round(secs),
                    cause, {True: "yes", False: "no", None: "unknown"}[answered],
                    probe["kind"] if probe else "", round(sum(x["loss"] for x in probe["dests"]) / len(probe["dests"]), 1) if probe and probe.get("dests") else "",
                    "{} of {}".format(*web_check.failed(probe)) if probe and probe.get("web") else ""]
                   + [x for p in POINT_COLUMNS for x in (points.get(p, ""), also.get(p, ""))]
                   + [b.get("confirm_lost", ""), b.get("late", "")])
    return out


POINT_COLUMNS = ("isp", "isp2", "isp_dns", "ipv6", "tcp", "dns")     # blipmon's extra points, kept with each drop


DROP_HEADER = ["period", "type", "start_local", "end_local", "seconds", "cause_or_where", "modem_answered", "burst_result", "burst_internet_loss_pct", "burst_connections_failed",
               "provider_router", "provider_router_lost", "deeper_provider_router", "deeper_provider_router_lost",
               "provider_dns_server", "provider_dns_server_lost", "ipv6_target", "ipv6_lost",
               "tcp_443_target", "tcp_443_failed", "dns_lookup_server", "dns_lookup_failed",
               "second_destination_lost", "late_replies"]
HOP_HEADER = ["time_local", "source", "burst_result", "hop", "address", "role", "loss_pct", "avg_ms"]


def hop_rows(d, route=None):
    """Hop-by-hop readings taken during drops (bursts) and by scheduled runs within 5 minutes of one, plus the latest route scan."""
    pack = d["pack"]
    out = []

    def add(t, source, kind, r):
        if r.get("gateway"):
            out.append([_local(t), source, kind, 0, r["gateway"]["ip"], f"{netsetup.words(pack.get('network_id'), t).hop1} (gateway)", r["gateway"]["loss"], r["gateway"]["avg"]])
        for h in r.get("hops", []):
            quiet = h.get("silent")
            out.append([_local(t), source, kind, h["ttl"], h["ip"], "path hop (ignores pings, loss not measurable)" if quiet else "path hop",
                        "" if quiet else h["loss"], h["avg"]])
        for x in r.get("dests", []):
            out.append([_local(t), source, kind, "", x["ip"], "destination", x["loss"], x["avg"]])
    for p in pack["probes"]:
        add(p["t"], "burst at drop", p["kind"], p)
    for r in pack["hop_log_near"]:
        add(r["t"], "scheduled run near a drop", "", r)
    for h in gateway_check.review(route or {}).get("hops", []):
        role = "path hop (skips some route-scan replies; direct pings show no loss)" if h.get("unconfirmed") else "path hop"
        out.append([_local((route or {}).get("time", 0)), "latest route scan", "", h["ttl"], h.get("ip") or "*", role, h.get("loss"), h.get("avg")])
    return out


def write_csvs(stem, d):
    """Save <stem>-drops.csv and <stem>-hops.csv; returns their paths."""
    import json
    try:
        with open(config.DATA_DIR / "path_snapshot.json") as f:
            route = json.load(f)
    except (OSError, ValueError):
        route = None
    paths = []
    for suffix, header, rows in (("drops", DROP_HEADER, drop_rows(d)), ("hops", HOP_HEADER, hop_rows(d, route))):
        path = f"{stem}-{suffix}.csv"
        with open(path, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(header)
            w.writerows(rows)
        paths.append(path)
    return paths


# ------------------------------------------------------------------ PDF pieces
def summary_story(kit, d, bullets=True, page_break=True):
    """Flowables for the one-page summary (page 1), ending with a page break. A case file leaves out the bullets (its cover states
    the findings) and the page break."""
    from reportlab.lib.units import inch
    from reportlab.platypus import KeepTogether, PageBreak, Paragraph, Spacer
    from xml.sax.saxutils import escape
    pack, B, S = d["pack"], kit.B, kit.S
    story = [Paragraph("One-page summary" if bullets else "Over the whole period", kit.H2)]
    w = pack.get("words") or netsetup.UNSET
    now_w = netsetup.words(pack.get("network_id")) if pack["move"] else w
    rows = [["", "OUTAGES", "DOWNTIME", f"{now_w.hop1.upper()} OK, NOTHING BEYOND", "SHORT DROPS"]]
    for key, label in (("before", pack["labels"][0]), ("since", pack["labels"][1])):
        p = pack["periods"][key]
        if key == "before" and not (p["outages"] or p["drops"]):
            continue
        rows.append([Paragraph(escape(label), S), p["outages"], duration(p["downtime"]),
                     (f"{p['answered']} of {p['diagnosed']} ({p['share']}%)" if p["diagnosed"] else "n/a")
                     if key == "since" else (f"gateway: {p['answered']} of {p['diagnosed']} ({p['share']}%)" if p["diagnosed"] else "n/a"), p["drops"]])
    story += [kit.table(rows, [2.3 * inch, 0.7 * inch, 0.9 * inch, 2.0 * inch, 0.9 * inch]), Spacer(1, 3)]
    if len(rows) > 2:
        story.append(Paragraph("Before the move the NetMonitor Tool sat behind the router, so those outages include the router and its link to the modem; "
                               "they are not comparable with readings taken at the modem.", S))
    days = pack["daily"]
    if days:
        worst = max((x for x in days if x["loss"] is not None), key=lambda x: x["loss"], default=None)
        story += [Spacer(1, 4), KeepTogether([Paragraph("Packet loss per day (% of the once-a-second internet pings lost)", S),
                  kit.bars([x["loss"] for x in days[-31:]], [x["date"][5:] for x in days[-31:]], color=kit.orange, w=470, h=105)])]
        total = sum(x["down"] for x in days)
        story.append(Paragraph(f"Total outage downtime {duration(total)}, {sum(x['outages'] for x in days)} outage(s)." +
                               (f" Worst day for loss: {worst['date']} at {worst['loss']:.2f}%" + (f" ({ {'before': 'behind the router', 'since': 'at the modem'}.get(worst['period'], 'the day of the move: part behind the router') })" if pack["move"] else "") + "." if worst else ""), B))
    else:
        story.append(Paragraph("No per-day loss data in this period.", B))
    if bullets:
        for line in findings(pack):
            story.append(Paragraph("&bull; " + escape(line), S))
    if page_break:
        story.append(PageBreak())
    return story


def detail_story(kit, d, parts=False):
    """Flowables for the later page(s): path findings and the incidents timeline; with `parts`, {"path": ..., "incidents": ...}."""
    from reportlab.lib.units import inch
    from reportlab.platypus import Paragraph, Spacer
    from xml.sax.saxutils import escape
    pack, B, S = d["pack"], kit.B, kit.S
    story = []
    if pack["path_findings"] or pack["path_all"] or pack["bursts"]["n"]:
        story.append(Paragraph("Where loss starts along the path", kit.H2))
        story.append(Paragraph(f"The NetMonitor Tool pings the {pack.get('words', netsetup.UNSET).hop1}, the provider's first hops and several unrelated internet servers at the same moment, every "
                               f"5 minutes and again as a burst of fast pings at the start of each drop. {pack['hop_runs']} scheduled run(s) in this period.", S))
        for heading, lines in (("Measurements taken during drops:", pack["path_findings"]),
                               ("All scheduled measurements, including quiet times:", pack["path_all"])):
            if lines:
                story.append(Paragraph(heading, S))
                story += [Paragraph("&bull; " + escape(line), B) for line in lines]
        story.append(Paragraph("The CSV files saved beside this report list every drop window and the hop-by-hop readings taken during drops.", S))
    path, story = story, []
    if pack["incidents"]:
        story += [Spacer(1, 6), Paragraph("Incidents and provider tickets (timeline)", kit.H2),
                  kit.table([["DATE", "INCIDENT", "STATUS", "TICKETS"]] +
                            [[f"{i['start']:%Y-%m-%d %H:%M}", Paragraph(escape(i["title"]), S), i["status"], ", ".join(i["tickets"]) or "-"] for i in pack["incidents"][:25]],
                           [1.3 * inch, 3.3 * inch, 0.8 * inch, 1.4 * inch])]
    return {"path": path, "incidents": story} if parts else path + story
