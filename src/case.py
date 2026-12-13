#!/usr/bin/env python3
"""Incident case file: everything the monitor measured during an incident's
time window, set against that location's normal, plus an automatic check that
your OWN equipment (the Pi's cable and power, your router) was not the cause.
Exported as JSON or a PDF to attach to a support ticket.

    case.py <incident-id>      writes data/evidence/case-<id>.pdf
"""
import statistics
import sys
import time
from datetime import datetime, timezone

import requests

import beyond_modem
import blipmon
import config
import events
import incidents
import insights
import netsettings
import outage_diag
import netsetup
from network_id import get_label

PAD_SECONDS = 30 * 60
BASELINE_DAYS = 7
SEGMENTS = (("gateway", "Your router"), ("isp", "Provider's first hop"), ("internet", "The internet"))


def segments(w=netsetup.UNSET):
    """SEGMENTS with the gateway named for the network's setup."""
    return (("gateway", f"Your {w.gw}"),) + SEGMENTS[1:]


def _query(sql):
    r = requests.get(config.INFLUX_QUERY_URL, params={"db": config.INFLUX_DB, "q": sql, "epoch": "s"}, timeout=15)
    r.raise_for_status()
    try:
        series = r.json()["results"][0]["series"]
    except (KeyError, IndexError):
        return []
    rows = []
    for s in series:
        for v in s["values"]:
            row = dict(zip(s["columns"], v))
            row.update(s.get("tags") or {})
            rows.append(row)
    return rows


def _scope(nid, a, b):
    return f"time >= {int(a)}s AND time <= {int(b)}s AND (network_id = '{nid}' OR network_id = '')"


def _one(sql, key="v"):
    rows = _query(sql)
    return rows[0].get(key) if rows else None


def stats(nid, a, b):
    """Core connectivity numbers for [a, b]."""
    w = _scope(nid, a, b)
    up = _one(f'SELECT mean(value) AS v FROM network_up WHERE {w}')
    lat = (_query(f'SELECT mean(value) AS m, max(value) AS mx, percentile(value, 95) AS p95 FROM ping_latency_ms WHERE {w}') or [{}])[0]
    loss = (_query(f'SELECT mean(value) AS m, max(value) AS mx FROM packet_loss_percent WHERE {w}') or [{}])[0]
    return {"availability": None if up is None else round(100 * up, 3), "latency_avg": lat.get("m"), "latency_p95": lat.get("p95"),
            "latency_max": lat.get("mx"), "loss_avg": loss.get("m"), "loss_max": loss.get("mx"),
            "jitter_avg": _one(f'SELECT mean(value) AS v FROM ping_jitter_ms WHERE {w}')}


def gather(incident_id):
    inc = incidents.get(incident_id)
    if inc is None:
        raise KeyError(incident_id)
    nid = inc["network_id"]
    start, end = inc["start"], inc["end"] or time.time()
    a, b = start - PAD_SECONDS, min(end + PAD_SECONDS, time.time())
    w = _scope(nid, a, b)
    during = stats(nid, start, end)
    normal = stats(nid, start - BASELINE_DAYS * 86400, start - 3600)

    outages = []
    for r in _query(f'SELECT value FROM network_outage_duration WHERE {w}'):
        diag = outage_diag.lookup(datetime.fromtimestamp(r["time"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), network_id=nid)
        outages.append({"end": r["time"], "start": r["time"] - r["value"], "seconds": r["value"],
                        "cause": diag["cause"] if diag else None, "summary": diag["summary"] if diag else None})

    drops = [x for x in blipmon.load_blips(nid, a) if x["t"] <= b and x["target"] == "internet" and blipmon.trusted(x)]
    seg = {}
    for key, _label in SEGMENTS:
        row = (_query(f"SELECT mean(value) AS m, max(value) AS mx FROM blip_loss_percent WHERE {w} AND target = '{key}'{blipmon.segment_clause(key)}") or [{}])[0]
        base = _one(f"SELECT mean(value) AS v FROM blip_loss_percent WHERE {_scope(nid, start - BASELINE_DAYS * 86400, start - 3600)} AND target = '{key}'{blipmon.segment_clause(key)}")
        seg[key] = {"avg": row.get("m"), "max": row.get("mx"), "normal": base}

    if not blipmon.credible_loss(seg.get("isp", {}).get("avg"), seg.get("internet", {}).get("avg")):
        del seg["isp"]

    hops = {}
    for r in _query(f'SELECT mean(value) AS v FROM path_hop_loss_percent WHERE {w} GROUP BY hop'):
        hops.setdefault(r["hop"], {})["loss"] = r["v"]
    for r in _query(f'SELECT mean(value) AS v FROM path_hop_ms WHERE {w} GROUP BY hop'):
        hops.setdefault(r["hop"], {})["ms"] = r["v"]
    names = {}
    try:
        import json
        with open(config.DATA_DIR / "path_snapshot.json") as f:
            snap = json.load(f)
        if snap.get("network_id") in (None, nid):
            names = {f"{h['ttl']:02d}": (h["ip"], h.get("name") or "", h.get("label") or "") for h in snap["hops"]}
    except (OSError, ValueError):
        pass
    route = [{"hop": int(k), "ip": names.get(k, ("", "", ""))[0], "name": names.get(k, ("", "", ""))[1], "label": names.get(k, ("", "", ""))[2],
              "loss": v.get("loss"), "ms": v.get("ms")} for k, v in sorted(hops.items())]
    note = route_note(route, seg.get("gateway", {}).get("avg"))

    plan = insights.load_plan(nid)
    speeds = [r["v"] for r in _query(f"SELECT value AS v FROM speedtest_download_mbps WHERE {w}")]
    speed = {"tests": len(speeds), "min": min(speeds) if speeds else None, "avg": statistics.mean(speeds) if speeds else None,
             "plan_down": plan["down"], "normal": _one(f"SELECT median(value) AS v FROM speedtest_download_mbps WHERE {_scope(nid, start - BASELINE_DAYS * 86400, start - 3600)}")}

    w = netsetup.words(nid, b, a)
    equipment = own_equipment(nid, a, b, seg, w)
    timeline = [e for e in events.list_events(365, network_id=nid, limit=3000) if a <= e["t"] <= b]
    timeline.sort(key=lambda e: e["t"])
    case = {"words": w, "incident": inc, "location": get_label(nid), "network_id": nid, "provider": netsettings.get(nid)["provider"],
            "window": {"start": start, "end": inc["end"], "ongoing": inc["end"] is None, "padded": [a, b]},
            "during": during, "normal": normal, "outages": outages, "drops": drops, "segments": seg, "route": route, "route_note": note, "speed": speed,
            "equipment": equipment, "timeline": timeline, "generated": time.time(),
            "beyond": beyond_modem.section(nid, [{"start": o["start"], "end": o["end"]} for o in outages], drops, _query)}
    case["findings"] = findings(case)
    return case


def route_note(route, direct_loss):
    """What to say under the route table when hop 1 shows loss that the once-a-second direct pings do not (see gateway_check.py).
    `direct_loss` is their average loss % over the incident, None if there were none."""
    first = next((r for r in route if r["hop"] == "01" and r["loss"]), None)
    if not first or (direct_loss is not None and direct_loss >= 1.0):
        return None
    seen = ("There are no direct pings from this period to confirm it" if direct_loss is None
            else f"Direct pings to it over the same period lost {direct_loss:.2f}%")
    return (f"The {first['loss']:.1f}% shown for hop 1 is not counted as loss there. {seen}; such a device can skip some of the "
            "route scan's questions while passing traffic.")


def own_equipment(nid, a, b, seg, w=netsetup.UNSET):
    """Checks that rule your own equipment in or out. Each: {"check", "ok", "detail"}."""
    items = []

    def agg(measurement, fn):
        return _one(f'SELECT {fn}(value) AS v FROM "{measurement}" WHERE time >= {int(a)}s AND time <= {int(b)}s')

    spd_min, spd_max = agg("link_speed_mbps", "min"), agg("link_speed_mbps", "max")
    if spd_min is not None:
        ok = spd_min == spd_max
        items.append({"check": "Pi's Ethernet link speed", "ok": ok,
                      "detail": f"steady at {spd_min:.0f} Mbps" if ok else f"varied between {spd_min:.0f} and {spd_max:.0f} Mbps"})
    errs, flaps = agg("link_errors_delta", "sum"), agg("link_carrier_changes_delta", "sum")
    if errs is not None:
        items.append({"check": "Ethernet errors and link drops", "ok": not (errs > 20 or (flaps or 0) > 0),
                      "detail": f"{errs:.0f} errors, {flaps or 0:.0f} link drops"})
    under, throt = agg("pi_undervoltage_now", "max"), agg("pi_throttled_now", "max")
    if under is not None:
        items.append({"check": "Pi power supply and throttling", "ok": not (under or throt), "detail": "no undervoltage or throttling" if not (under or throt) else "power or heat problems recorded"})
    temp = agg("cpu_temp_c", "max")
    if temp is not None:
        items.append({"check": "Pi temperature", "ok": temp < 80, "detail": f"peaked at {temp:.0f} C"})
    ro = agg("rootfs_readonly", "max")
    if ro is not None:
        items.append({"check": "Pi storage health", "ok": not ro, "detail": "normal" if not ro else "filesystem went read-only"})
    g = seg.get("gateway", {})
    if g.get("avg") is not None:
        items.append({"check": f"{w.Gw} responsiveness (1 packet per second)", "ok": g["avg"] < 1.0 and (g.get("max") or 0) < 5,
                      "detail": f"{100 - g['avg']:.2f}% of packets answered"})
    return items


def findings(c):
    d, n = c["during"], c["normal"]
    out = []
    if d["availability"] is not None:
        line = f"Availability during the incident was {d['availability']:.2f}%"
        if n["availability"] is not None:
            line += f" (normally {n['availability']:.2f}%)"
        out.append(line + ".")
    if d["latency_avg"] is not None and n["latency_avg"]:
        ratio = d["latency_avg"] / n["latency_avg"]
        out.append(f"Average latency was {d['latency_avg']:.0f} ms ({ratio:.1f}x the usual {n['latency_avg']:.0f} ms), worst {d['latency_max']:.0f} ms.")
    if d["loss_avg"]:
        out.append(f"Packet loss averaged {d['loss_avg']:.1f}% (peak {d['loss_max']:.0f}%).")
    if c["outages"]:
        total = sum(o["seconds"] for o in c["outages"])
        causes = {}
        for o in c["outages"]:
            causes[o["cause"] or "unknown"] = causes.get(o["cause"] or "unknown", 0) + 1
        label = ", ".join(f"{v} {outage_diag.labels(c.get('words') or netsetup.UNSET).get(k, k).lower()}" for k, v in causes.items())
        out.append(f"{len(c['outages'])} outage(s) totalling {total / 60:.1f} minutes ({label}).")
    if c["drops"]:
        rep = insights.blip_report(c["drops"], 1)
        out.extend(rep["findings"][:2])
    seg = c["segments"]
    bits = [f"{label.lower()} {seg[k]['avg']:.2f}%" for k, label in segments(c.get("words") or netsetup.UNSET) if seg.get(k, {}).get("avg") is not None]
    if bits:
        out.append("Average packet loss by measurement point: " + ", ".join(bits) + ".")
    sp = c["speed"]
    if sp["tests"] and sp["plan_down"]:
        out.append(f"Speedtests during the incident averaged {sp['avg']:.0f} Mbps against a {sp['plan_down']} Mbps plan ({100 * sp['avg'] / sp['plan_down']:.0f}%).")
    bad = [e for e in c["equipment"] if not e["ok"]]
    good = [e for e in c["equipment"] if e["ok"]]
    if good and not bad:
        out.append("Your own equipment checked out: " + "; ".join(f"{e['check']} ({e['detail']})" for e in good[:3]) + ".")
    for e in bad:
        out.append(f"Check your own equipment first: {e['check']} - {e['detail']}.")
    return out


# --------------------------------------------------------------------------- PDF
def build_pdf(path, c):
    from pathlib import Path
    from reportlab.lib.units import inch
    from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer
    import evidence
    import pdfutil
    kit = pdfutil.Kit()
    H1, H2, B, S, table = kit.H1, kit.H2, kit.B, kit.S, kit.table
    inc, esc = c["incident"], lambda s: str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    fmt = lambda ts: datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d %H:%M")
    num = lambda v, unit="", nd=0: "-" if v is None else f"{v:.{nd}f}{unit}"
    prov = c["provider"]
    story = [Paragraph("Incident case file", H1), Paragraph(esc(inc["title"]), B), Spacer(1, 4),
             Paragraph(esc(f"Location: {c['location']}. " if c["location"] != c["network_id"] else "") +
                       esc(f"Provider: {prov.get('name') or 'not set'}" + (f", account {prov['account']}" if prov.get("account") else "") +
                           (f", support {prov['phone']}" if prov.get("phone") else "") + ". ") +
                       f"Incident window: {fmt(c['window']['start'])} to {'ongoing' if c['window']['ongoing'] else fmt(c['window']['end'])}. "
                       f"Tickets: {esc(', '.join(incidents.tickets(inc)) or 'none logged')}.", S)]
    story.append(Paragraph("Summary", H2))
    for line in c["findings"] or ["No measurements were recorded in this window."]:
        story.append(Paragraph("&bull; " + esc(line), B))

    if inc["contacts"]:
        story.append(Paragraph("Contact log", H2))
        story.append(table([["WHEN", "HOW", "REP", "TICKET", "OUTCOME", "FOLLOW-UP"]] +
                           [[fmt(x["t"]), x["channel"], esc(x["rep"]) or "-", esc(x["ticket"]) or "-", Paragraph(esc(x["outcome"]) or "-", S),
                             fmt(x["followup"]) if x.get("followup") else "-"] for x in inc["contacts"]],
                          [1.15 * inch, 0.6 * inch, 0.75 * inch, 0.8 * inch, 2.45 * inch, 1.15 * inch]))

    d, n = c["during"], c["normal"]
    story.append(Paragraph("Measurements: during the incident versus normal", H2))
    story.append(Paragraph(f"'Normal' is this location's average for the {BASELINE_DAYS} days before the incident.", S))
    story.append(table([["", "DURING", "NORMAL"],
                        ["Availability", num(d["availability"], "%", 2), num(n["availability"], "%", 2)],
                        ["Latency average", num(d["latency_avg"], " ms"), num(n["latency_avg"], " ms")],
                        ["Latency 95th percentile / worst", f"{num(d['latency_p95'])} / {num(d['latency_max'])} ms", f"{num(n['latency_p95'])} / {num(n['latency_max'])} ms"],
                        ["Packet loss average / peak", f"{num(d['loss_avg'], '%', 1)} / {num(d['loss_max'], '%')}", f"{num(n['loss_avg'], '%', 1)} / {num(n['loss_max'], '%')}"],
                        ["Jitter average", num(d["jitter_avg"], " ms", 1), num(n["jitter_avg"], " ms", 1)]],
                       [3.2 * inch, 1.8 * inch, 1.8 * inch]))
    sp = c["speed"]
    if sp["tests"]:
        story += [Spacer(1, 6), Paragraph(f"Speedtests in the window: {sp['tests']} (lowest {sp['min']:.0f} Mbps, average {sp['avg']:.0f} Mbps"
                                         + (f"; normally {sp['normal']:.0f} Mbps" if sp["normal"] else "") + (f"; plan {sp['plan_down']} Mbps" if sp["plan_down"] else "") + ").", B)]

    seg = c["segments"]
    if any(seg[k]["avg"] is not None for k in seg):
        story.append(Paragraph("Where packets were lost (one ping per second)", H2))
        story.append(table([["MEASUREMENT POINT", "LOSS DURING", "PEAK MINUTE", "NORMAL"]] +
                           [[label, num(seg[k]["avg"], "%", 2), num(seg[k]["max"], "%", 1), num(seg[k]["normal"], "%", 2)] for k, label in SEGMENTS if seg[k]["avg"] is not None],
                           [2.6 * inch, 1.4 * inch, 1.4 * inch, 1.4 * inch]))
    if c["drops"]:
        story.append(Paragraph("Short drops", H2))
        if any(x.get("seconds_estimated") for x in c["drops"]):
            story.append(Paragraph('Lengths marked "about" are corrected estimates, mostly upper limits: they were first logged too long.', S))
        story.append(table([["WHEN", "LENGTH", "ALSO LOST PACKETS AT"]] +
                           [[datetime.fromtimestamp(x["t"]).astimezone().strftime("%Y-%m-%d %H:%M:%S"), ("about " if x.get("seconds_estimated") else "") + f"{x['seconds']} s",
                             insights.WHERE_LABELS.get(x.get("where", "unknown"), "unknown").capitalize()] for x in sorted(c["drops"], key=lambda x: x["t"])[:40]],
                          [2.0 * inch, 1.0 * inch, 3.8 * inch]))
    if c["outages"]:
        story.append(Paragraph("Outages", H2))
        story.append(table([["START", "END", "LENGTH", "LIKELY CAUSE"]] +
                           [[fmt(o["start"]), fmt(o["end"]), f"{o['seconds'] / 60:.1f} min", outage_diag.LABELS.get(o["cause"], "Not diagnosed")] for o in c["outages"]],
                          [1.6 * inch, 1.6 * inch, 1.0 * inch, 2.6 * inch]))
    bm = c.get("beyond")
    if bm and bm.get("headline"):
        story.append(Paragraph("Beyond the modem", H2))
        story.append(Paragraph(esc(bm["headline"]), B))
        if bm["events"]:
            story.append(table([["WHEN", "WHAT", "LENGTH", "MODEM"]] +
                               [[datetime.fromtimestamp(e["t"]).astimezone().strftime("%Y-%m-%d %H:%M:%S"), "Outage" if e["kind"] == "outage" else "Short drop",
                                 f"{e['seconds']:.0f} s", beyond_modem.LABELS[e["modem"]]] for e in beyond_modem.table_events(bm["events"])],
                              [1.9 * inch, 1.0 * inch, 1.0 * inch, 2.9 * inch]))
            if len(bm["events"]) > beyond_modem.TABLE_ROWS:
                story.append(Paragraph(f"{beyond_modem.TABLE_ROWS} of {len(bm['events'])} events shown: every one where the modem was unreachable, then the most recent.", S))
        story.append(Paragraph(beyond_modem.method_note(), S))
    if c["route"]:
        story.append(Paragraph("Route to the internet during the incident", H2))
        story.append(Paragraph("Rate-limited hops may show loss without affecting traffic; loss that continues to the destination does.", S))
        story.append(table([["HOP", "ADDRESS", "WHO", "LOSS", "LATENCY"]] +
                           [[r["hop"], Paragraph(esc((r["ip"] or "* * *") + (" " + r["name"] if r["name"] else "")), S), Paragraph(esc(r["label"]), S), num(r["loss"], "%", 1), num(r["ms"], " ms", 1)] for r in c["route"]],
                          [0.4 * inch, 2.9 * inch, 1.9 * inch, 0.8 * inch, 1.0 * inch]))
        if c.get("route_note"):
            story.append(Paragraph(esc(c["route_note"]), S))
    if c["equipment"]:
        story.append(KeepTogether([
            Paragraph("Ruling out your own equipment", H2),
            table([["CHECK", "RESULT", "DETAIL"]] + [[e["check"], "OK" if e["ok"] else "CHECK", e["detail"]] for e in c["equipment"]],
                  [2.6 * inch, 0.8 * inch, 3.4 * inch])]))
    if c["timeline"]:
        story.append(Paragraph("Events during the incident", H2))
        story.append(table([["WHEN", "EVENT", "DETAIL"]] +
                           [[fmt(e["t"]), esc(e["title"]), Paragraph(esc(e["detail"]), S)] for e in c["timeline"][:60]], [1.1 * inch, 2.2 * inch, 3.5 * inch]))
    if inc["notes"]:
        story.append(Paragraph("Notes", H2))
        for note in inc["notes"]:
            story.append(Paragraph(f"<b>{fmt(note['t'])}</b> &mdash; {esc(note['text'])}", B))
    story.append(Paragraph(evidence.FCC_RULES_HEADING, H2))
    story += [Paragraph("&bull; " + esc(v), B) for v in evidence.FCC_RULES]
    story += [Spacer(1, 10), Paragraph(evidence.FCC_NOTICE, B), Spacer(1, 10),
              Paragraph(f"Measured by a Raspberry Pi on the customer's network: a ping every second to the {(c.get('words') or netsetup.UNSET).hop1}, the provider's first hop and the "
                                       "internet, a route trace every 10 minutes, speedtests, and checks of the monitor's own cable and power. "
                                       "All readings are timestamped and stored locally.", S)]
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    gen = datetime.fromtimestamp(c["generated"]).astimezone()
    SimpleDocTemplate(str(path), pagesize=pdfutil.LETTER, leftMargin=0.75 * inch, rightMargin=0.75 * inch, topMargin=0.7 * inch, bottomMargin=0.8 * inch,
                      title="Incident case file", author="Pi Network Monitor").build(story, onFirstPage=kit.footer(gen, c.get("report_id")), onLaterPages=kit.footer(gen, c.get("report_id")))
    return str(path)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    out = config.DATA_DIR / "evidence" / f"case-{sys.argv[1]}.pdf"
    import ledger
    data = gather(sys.argv[1])
    data["report_id"] = ledger.next_id()
    path = build_pdf(out, data)
    ledger.record_file(path, "case", meta={"incident": sys.argv[1]})
    print(path, "(" + data["report_id"] + ")")
