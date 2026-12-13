#!/usr/bin/env python3
"""Technical evidence for the case file: the detail a network engineer at the provider needs to find the fault.

Everything here comes from records the monitor already keeps for the period:
  * the test setup (how the monitor is connected, the gateway, the clock, the software version)
  * the network path, hop by hop, with each address, who operates it (from who announces the address, the router's name, and its
    place on the route), its packet loss at quiet times and during drops, its delay, and how often loss started there
  * every provider address that was measured, and the once-a-second readings for each watched point
  * route, public address and cable link changes
  * every outage with what the measurements taken at the time showed, and the longest short drops in detail
  * the packet captures kept around drops (listed with SHA-256 checksums; the files themselves stay on the monitor)
  * checksums for every file handed over, so nothing can be altered unnoticed

Addresses inside the customer's home (other than the gateway the monitor is plugged into) never appear. Provider router addresses
do: they are the point of the report.
"""
import hashlib
import logging
import statistics
import subprocess
from collections import Counter
from datetime import datetime
from xml.sax.saxutils import escape

import blipmon
import config
import drop_points
import drop_probe
import evidence_pack
import hop_loss

CHANGE_KINDS = {"route_change": "Route changed", "path_change": "Where loss begins changed", "ip_change": "Public address changed", "network_change": "Network changed",
                "link": "Cable link change", "reboot": "Monitor restarted", "power": "Monitor power event"}
OUTAGE_ROWS = 200            # outages listed one by one (the spreadsheets hold every one)
DROP_ROWS = 40               # longest short drops listed in detail
CAPTURE_ROWS = 25            # capture files listed in the PDF (the manifest lists every one)


# ------------------------------------------------------------------ helpers
def provider_asn(org):
    """64500 from "AS64500 Example Cable Corp.", else None."""
    try:
        return int(str(org or "").split()[0].upper().removeprefix("AS"))
    except (ValueError, IndexError):
        return None


def private(ip):
    return blipmon.private_ip(ip)


def _median(xs):
    xs = [x for x in xs if x is not None]
    return round(statistics.median(xs), 1) if xs else None


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / len(xs), 1) if xs else None


def software_version(run=subprocess.run):
    try:
        out = run(["git", "-C", str(config.APP_DIR), "log", "-1", "--format=%h %cd", "--date=short"], capture_output=True, text=True, timeout=5)
        return out.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def test_route(target=None, run=subprocess.run):
    """How test traffic leaves the monitor: {"dev", "via", "others": [(dev, address)]}: the interface and next hop the kernel uses
    for the ping target, and the monitor's other connections (which therefore carry no test traffic)."""
    import re
    target = target or config.PING_TARGET
    try:
        route = run(["ip", "route", "get", target], capture_output=True, text=True, timeout=5).stdout
        addrs = run(["ip", "-4", "-br", "addr"], capture_output=True, text=True, timeout=5).stdout
        defaults = run(["ip", "route", "show", "default"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    dev = re.search(r"\bdev (\S+)", route)
    via = re.search(r"\bvia (\S+)", route)
    if not dev:
        return None
    others = []
    for line in addrs.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[0] not in ("lo", dev.group(1)) and not parts[0].startswith(("tailscale", "docker", "veth", "wg")):
            others.append((parts[0], parts[2].split("/")[0], f"dev {parts[0]} " in defaults + " "))
    return {"dev": dev.group(1), "via": via.group(1) if via else None, "others": others}


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


# ----------------------------------------------------------------- the path
def path_rows(pack, gateway, provider, asn, owner=None, names=None):
    """One row per hop address measured in the period: [{"ttl", "ip", "name", "role", "operator", "provider", "quiet_runs",
    "quiet_loss", "drop_runs", "drop_loss", "rtt", "first_loss"}], in path order, with the gateway first and the destinations last.

    Quiet = scheduled runs not within five minutes of a drop; during drops = the fast bursts taken as drops began. Hops that never
    answer pings sent to them are kept but their loss is left blank (it says nothing)."""
    owner = owner or blipmon.owner_of
    names = names or {}
    probes = pack.get("probes", [])
    log = pack.get("hop_log", [])
    near = {r.get("t") for r in pack.get("hop_log_near", [])}
    silent = hop_loss.silent_hops(log + probes)
    rows = {}

    def readings(rec):
        g = rec.get("gateway")
        if g and g.get("ip"):
            yield ("gw", 1, g["ip"], g.get("loss"), g.get("avg"), False)
        for h in rec.get("hops", []):
            yield ("hop", h.get("ttl", 0), h["ip"], h.get("loss"), h.get("avg"), h["ip"] in silent or h.get("silent"))
        for x in rec.get("dests", []):
            yield ("dest", 99, x["ip"], x.get("loss"), x.get("avg"), False)

    for during, recs in ((False, [r for r in log if r.get("t") not in near]), (True, probes)):
        for rec in recs:
            for kind, ttl, ip, loss, avg, quiet in readings(rec):
                r = rows.setdefault((kind, ip), {"kind": kind, "ttls": Counter(), "ip": ip, "quiet": [], "drop": [], "rtt": [], "silent": False})
                r["ttls"][ttl] += 1
                r["silent"] = r["silent"] or bool(quiet)
                if not quiet and loss is not None:
                    r["drop" if during else "quiet"].append(loss)
                if avg is not None:
                    r["rtt"].append(avg)

    starts = Counter()
    for p in probes:
        where, hop = hop_loss.first_loss(hop_loss.mark_silent(p, silent))
        starts[(p.get("gateway") or {}).get("ip") if where == "gateway" else hop["ip"] if where == "hop" else where] += 1

    # where the route leaves the provider: the first hop announced by a different network
    hop_list = sorted((r for r in rows.values() if r["kind"] == "hop"), key=lambda r: r["ttls"].most_common(1)[0][0])
    handoff = None
    for r in hop_list:
        o = owner(r["ip"]) if not private(r["ip"]) else None
        r["owner"] = o
        if o and asn and o.get("asn") != asn and handoff is None:
            handoff = r["ttls"].most_common(1)[0][0]

    out = []
    for r in sorted(rows.values(), key=lambda r: ({"gw": 0, "hop": 1, "dest": 2}[r["kind"]], r["ttls"].most_common(1)[0][0], r["ip"])):
        ttl = r["ttls"].most_common(1)[0][0]
        o = r.get("owner") if r["kind"] == "hop" else (owner(r["ip"]) if r["kind"] == "dest" and not private(r["ip"]) else None)
        prov = False
        if r["kind"] == "gw" or r["ip"] == gateway:
            role, op, prov = "Gateway the monitor is plugged into (cable modem)", f"{provider} gateway at the customer's address", True
        elif r["kind"] == "dest":
            role, op = "Test destination", f"{o['owner']} (AS{o['asn']})" if o else "Internet server"
        elif private(r["ip"]):
            role, op, prov = f"{provider} internal router", f"{provider} (private address inside its network)", True
        elif o and asn and o.get("asn") == asn:
            role, op, prov = f"{provider} router", f"{provider} (AS{asn}, {o['owner']})", True
        elif o:
            role, op = "Router on another network", f"{o['owner']} (AS{o['asn']})"
        elif handoff is None or ttl < handoff:
            role, op, prov = f"{provider} router", f"{provider} (by route position; address not announced)", True
        else:
            role, op = "Router", "Not announced on the internet"
        out.append({"kind": r["kind"], "ttl": ttl if r["kind"] != "dest" else None, "ip": r["ip"], "name": names.get(r["ip"], ""),
                    "role": role, "operator": op, "provider": prov, "silent": r["silent"],
                    "quiet_runs": len(r["quiet"]), "quiet_loss": _mean(r["quiet"]), "drop_runs": len(r["drop"]), "drop_loss": _mean(r["drop"]),
                    "rtt": _median(r["rtt"]), "first_loss": starts.get(r["ip"], 0)})
    return out, {"beyond": starts.get("beyond", 0), "none": starts.get("none", 0), "bursts": len(probes)}


def hop_names(snapshot):
    """Reverse names of route hops from the latest route scan and the watched points."""
    out = {ip: p["name"] for ip, p in blipmon.known_points().items() if p.get("name")}
    for h in (snapshot or {}).get("hops", []):
        if h.get("name") and h.get("ip"):
            out[h["ip"]] = h["name"]
    return out


# ------------------------------------------------------------ route scans
def routes(history, snapshot=None):
    """The routes traced in the period: {"source", "scans", "variants": [{"hops": [(ttl, ip)], "scans", "first", "last"}],
    "main": [{"ttl", "ips", "name", "loss", "avg"}]} from the route history, or from the latest scan when there is no history yet."""
    scans = list(history) or ([{"t": snapshot["time"], "hops": snapshot.get("hops", [])}] if snapshot and snapshot.get("hops") else [])
    if not scans:
        return None
    variants = {}
    for sc in scans:
        key = tuple((h.get("ttl"), h.get("ip") or "*") for h in sc["hops"])
        v = variants.setdefault(key, {"hops": list(key), "scans": 0, "first": sc["t"], "last": sc["t"]})
        v["scans"] += 1
        v["first"], v["last"] = min(v["first"], sc["t"]), max(v["last"], sc["t"])
    per_ttl = {}
    for sc in scans:
        for h in sc["hops"]:
            p = per_ttl.setdefault(h.get("ttl"), {"ips": Counter(), "names": {}, "loss": [], "avg": []})
            for ip in h.get("ips") or ([h["ip"]] if h.get("ip") else []):
                p["ips"][ip] += 1
            if h.get("name") and h.get("ip"):
                p["names"][h["ip"]] = h["name"]
            p["loss"].append(h.get("loss"))
            p["avg"].append(h.get("avg"))
    main = [{"ttl": ttl, "ips": [ip for ip, _ in p["ips"].most_common()], "names": p["names"], "loss": _mean(p["loss"]), "avg": _median(p["avg"])}
            for ttl, p in sorted(per_ttl.items(), key=lambda kv: kv[0] or 0)]
    return {"source": "history" if history else "latest", "scans": len(scans),
            "variants": sorted(variants.values(), key=lambda v: -v["scans"])[:5], "main": main}


# ----------------------------------------------------- once-a-second points
POINT_LABELS = {"gateway": "Gateway (cable modem)", "isp": "{p} router (first that answers pings)", "isp2": "{p} router, deeper in its network",
                "isp_dns": "{p} DNS server", "internet": "Internet: {t}", "internet2": "Internet: {t2}", "ipv6": "IPv6 internet address",
                "tcp": "Ordinary web connection (TCP 443 to {t})", "dns": "Ordinary DNS lookup (at {t2})"}


def second_points(query, where, provider, since, end, gateway=None):
    """Average loss of each point watched once a second over the period, with the address(es) it was."""
    rows = []
    known = blipmon.known_points()
    t2 = config.get("PING_TARGET_2", "1.1.1.1")
    fixed = {"gateway": gateway or "", "internet": config.PING_TARGET, "internet2": t2, "tcp": f"{config.PING_TARGET} port 443", "dns": t2}
    for target, label in POINT_LABELS.items():
        try:
            r = query(f"SELECT mean(value) AS loss, count(value) AS n FROM blip_loss_percent {where} AND target = '{target}'{blipmon.segment_clause(target)}")
            late = query(f"SELECT sum(value) AS s FROM blip_late_count {where} AND target = '{target}'")
        except Exception as e:
            logging.warning("technical: per-second readings unavailable: %s", e)
            return []
        r = r[0] if r else {}
        if not r.get("n"):
            continue
        ips = [ip for ip, p in known.items() if p.get("point") == target and p.get("first", 0) <= end and p.get("last", 0) >= since - 86400]
        rows.append({"target": target, "label": label.format(p=provider, t=config.PING_TARGET, t2=t2), "addresses": ", ".join(sorted(ips)) or fixed.get(target, ""),
                     "loss": round(r["loss"], 2) if r.get("loss") is not None else None, "minutes": int(r["n"]),
                     "late": int((late[0] if late else {}).get("s") or 0)})
    return rows


# ------------------------------------------------------------------ changes
def changes(since, end, ids, list_events=None, known=()):
    if list_events is None:
        import events
        list_events = events.list_events
    try:
        evs = list_events(days=(end - since) / 86400 + 1 + (datetime.now().timestamp() - end) / 86400, kinds=list(CHANGE_KINDS), limit=500, network_id=ids)
    except Exception as e:
        logging.warning("technical: events unavailable: %s", e)
        return []
    import known_causes

    def text(e):
        p = known_causes.match(list(known), e["t"])
        return " ".join(x for x in (e.get("title"), e.get("detail")) if x) + (f" [Known cause: {p['reason']}]" if p else "")
    return sorted(({"t": e["t"], "kind": CHANGE_KINDS[e["kind"]], "text": text(e)} for e in evs if since <= e["t"] <= end), key=lambda e: e["t"])


# ----------------------------------------------------------------- captures
def captures(since, end, folder=None):
    """[{"file", "start", "bytes", "sha256"}] for the packet captures kept around drops in the period."""
    from capture import KEEP, STAMP
    folder = folder or KEEP
    out = []
    for f in sorted(folder.glob("*.pcap")) if folder.exists() else []:
        try:
            start = datetime.strptime(f.stem, STAMP).timestamp()
        except ValueError:
            continue
        if since - 60 <= start <= end:
            try:
                out.append({"file": f.name, "start": start, "bytes": f.stat().st_size, "sha256": sha256(f)})
            except OSError:
                continue
    return out


# ------------------------------------------------------------------ outages
def outage_rows(outages, probes, path):
    """Every outage with the burst taken during it: its result, internet loss, and where loss started."""
    silent = {r["ip"] for r in path if r.get("silent")}
    out = []
    for o in outages[:OUTAGE_ROWS] if len(outages) <= OUTAGE_ROWS else sorted(outages, key=lambda o: -o["seconds"])[:OUTAGE_ROWS]:
        s, e = o["start"].timestamp(), o["end"].timestamp()
        p = next(iter(sorted(drop_probe.near(probes, s, e), key=lambda p: abs(p["t"] - s))), None)
        start = ""
        if p:
            where, hop = hop_loss.first_loss(hop_loss.mark_silent(p, silent))
            start = {"gateway": "modem", "beyond": "past the hops measured", "none": "-"}.get(where, f"hop {hop['ttl']} ({hop['ip']})" if hop else "-")
        out.append({"start": s, "end": e, "seconds": o["seconds"], "cause": o.get("cause"),
                    "modem": evidence_pack.modem_answered(o.get("cause")), "burst": p["kind"] if p else None,
                    "internet_loss": round(sum(x["loss"] for x in p["dests"]) / len(p["dests"]), 1) if p and p.get("dests") else None,
                    "loss_started": start})
    return sorted(out, key=lambda r: r["start"])


# ------------------------------------------------------------------ gather
def gather(d, query=None, owner=None, list_events=None, capture_dir=None):
    """Everything the technical pages need, from evidence.gather()'s result `d`."""
    from network_id import influx_scope, same_location_ids
    import outage_diag
    pack = d.get("pack") or {}
    provider = (d.get("provider") or {}).get("name") or "the provider"
    asn = provider_asn((d.get("isp") or {}).get("org"))
    gateway = outage_diag.default_gateway()
    snap = hop_loss.load_snapshot()
    path, start_counts = path_rows(pack, gateway, provider, asn, owner=owner, names=hop_names(snap))
    ids = same_location_ids(d["network_id"])
    where = f"WHERE time > {int(d['since_ts'])}s AND time <= {int(d['end_ts']) + 1}s AND {influx_scope(ids)}"
    if query is None:
        import evidence
        query = evidence._iso_query
    link = {}
    try:
        r = query(f"SELECT last(value) AS v FROM link_speed_mbps {where}")
        link["speed"] = r[0]["v"] if r else None
        r = query(f"SELECT last(value) AS v FROM link_duplex_full {where}")
        link["duplex"] = (r[0]["v"] == 1) if r else None
    except Exception:
        pass
    move = pack.get("move")
    import path_monitor
    try:
        route = routes(path_monitor.load_history(ids, d["since_ts"], d["end_ts"]), snap)
    except Exception as e:
        logging.warning("technical: route history unavailable: %s", e)
        route = None
    return {"route": route, "provider": provider, "asn": asn, "org": (d.get("isp") or {}).get("org"), "gateway": gateway,
            "gateway_name": next((h.get("name") for h in (snap or {}).get("hops", []) if h.get("ip") == gateway and h.get("name")), ""),
            "direct_since": move, "iface": config.NET_IFACE or "eth0", "link": link,
            "clock_pct": pack.get("clock_pct"), "route_out": test_route(), "software": software_version(), "path": path, "starts": start_counts,
            "points": second_points(query, where, provider, d["since_ts"], d["end_ts"], gateway),
            "changes": changes(d["since_ts"], d["end_ts"], ids, list_events, d.get("known_periods") or ()),
            "captures": captures(d["since_ts"], d["end_ts"], capture_dir),
            "outages": outage_rows(d.get("outages", []), pack.get("probes", []), path),
            "drops": sorted(d.get("drop_list") or [], key=lambda b: (-b["seconds"], b["t"]))[:DROP_ROWS],
            "route_hops": len([r for r in path if r["kind"] == "hop"])}


def key_hop(t):
    """The provider router where loss most often began, with what the case file says about it; None when loss never began at one.
    {"ttl", "ip", "began", "bursts", "quiet_loss", "quiet_runs", "drop_loss", "gateway_drop_loss", "silent_before": [rows]}"""
    path = t.get("path") or []
    pr = [r for r in path if r["provider"] and r["kind"] == "hop"]
    if not pr:
        return None
    worst = max(pr, key=lambda r: (r["first_loss"], r["drop_loss"] or 0))
    if not worst["first_loss"]:
        return None
    gw = next((r for r in path if r["kind"] == "gw"), None)
    before = [r for r in pr if r["ttl"] is not None and r["ttl"] < worst["ttl"]]
    return {"ttl": worst["ttl"], "ip": worst["ip"], "began": worst["first_loss"], "bursts": (t.get("starts") or {}).get("bursts", 0),
            "quiet_loss": worst["quiet_loss"], "quiet_runs": worst["quiet_runs"], "drop_loss": worst["drop_loss"],
            "gateway_drop_loss": gw["drop_loss"] if gw else None, "silent_before": before if before and all(r["silent"] for r in before) else []}


def display_rows(path, most=3):
    """The path table for the PDF: hops where traffic is shared across more than `most` routers become one row (the spreadsheet
    keeps every address). Rows are the path rows, plus {"group": n, "ips": [...]} for a merged hop."""
    out, i = [], 0
    while i < len(path):
        r = path[i]
        same = [x for x in path[i:] if x["kind"] == r["kind"] == "hop" and x["ttl"] == r["ttl"]]
        if len(same) > most:
            mean = lambda key, runs: (round(sum(x[key] * x[runs] for x in same if x[key] is not None) / sum(x[runs] for x in same if x[key] is not None), 1)
                                      if any(x[key] is not None and x[runs] for x in same) else None)
            rtts = [x["rtt"] for x in same if x["rtt"] is not None]
            out.append({**r, "group": len(same), "ips": [x["ip"] for x in same], "name": "",
                        "quiet_runs": sum(x["quiet_runs"] for x in same), "quiet_loss": mean("quiet_loss", "quiet_runs"),
                        "drop_runs": sum(x["drop_runs"] for x in same), "drop_loss": mean("drop_loss", "drop_runs"),
                        "rtt": _median(rtts), "first_loss": sum(x["first_loss"] for x in same), "silent": False})
            i += len(same)
        else:
            out.append(r)
            i += 1
    return out


def finding_lines(kh, prov):
    """The plain sentences about where loss began, shared by the cover and the path page."""
    pct = lambda v: "-" if v is None else f"{v:g}%"
    lines = [f"Loss most often began at hop {kh['ttl']}, {kh['ip']}, on {prov}'s network: in {kh['began']} of {kh['bursts']} drop bursts"
             + (f", while the gateway lost {pct(kh['gateway_drop_loss'])} of its pings in the same bursts" if kh["gateway_drop_loss"] is not None else "")
             + (f". At quiet times the same router lost {pct(kh['quiet_loss'])} over {kh['quiet_runs']} runs" if kh["quiet_runs"] else "") + "."]
    if kh["silent_before"]:
        lines.append(f"The {prov} hop(s) before it (" + ", ".join(f"hop {r['ttl']} {r['ip']}" for r in kh["silent_before"]) + ") do not answer pings "
                     f"sent to them, so the loss begins somewhere between the gateway and hop {kh['ttl']}: on the cable line or "
                     f"{prov}'s first routers, not inside the home.")
    return lines


def provider_addresses(t):
    """The provider router addresses measured: they may be named to the AI and in the report."""
    return {r["ip"] for r in t.get("path", []) if r["provider"] and r["kind"] == "hop" and not private(r["ip"])} | {p for row in t.get("points", []) if row["target"].startswith("isp")
                                                                     for p in row["addresses"].split(", ") if p}


def facts(t):
    """Compact technical facts for the written summary."""
    prov = [r for r in t.get("path", []) if r["provider"] and r["kind"] == "hop"]
    return {"provider_network_asn": t.get("asn"), "drop_bursts": (t.get("starts") or {}).get("bursts", 0),
            "monitor_cabled_directly_to_provider_gateway_since": f"{t['direct_since']:%Y-%m-%d %H:%M}" if t.get("direct_since") else None,
            "provider_routers_measured": [{"hop": r["ttl"], "address": r["ip"], "name": r["name"] or None, "operator": r["operator"],
                                           "average_loss_percent_quiet": r["quiet_loss"], "average_loss_percent_during_drops": r["drop_loss"],
                                           "median_delay_ms": r["rtt"], "drops_where_loss_started_here": r["first_loss"],
                                           "ignores_direct_pings": r["silent"] or None} for r in prov],
            "gateway_loss_percent_during_drops": next((r["drop_loss"] for r in t.get("path", []) if r["kind"] == "gw"), None),
            "once_a_second_points": [{"point": p["label"], "average_loss_percent": p["loss"]} for p in t.get("points", [])],
            "route_or_address_changes": len([c for c in t.get("changes", []) if c["kind"] != "Cable link change"]),
            "packet_capture_files_kept": len(t.get("captures", []))}


# ------------------------------------------------------------- spreadsheets
def write_csvs(stem, t):
    """<stem>-path.csv (every hop address), <stem>-captures.csv (capture manifest), <stem>-second-points.csv. Returns paths."""
    import csv
    files = {
        "path": (["hop", "address", "name", "role", "operator", "provider_equipment", "ignores_direct_pings", "quiet_runs",
                  "quiet_avg_loss_pct", "drop_bursts", "drop_avg_loss_pct", "median_delay_ms", "drops_where_loss_started_here"],
                 [[r["ttl"] if r["ttl"] is not None else "dest", r["ip"], r["name"], r["role"], r["operator"], "yes" if r["provider"] else "no",
                   "yes" if r["silent"] else "no", r["quiet_runs"], r["quiet_loss"], r["drop_runs"], r["drop_loss"], r["rtt"], r["first_loss"]]
                  for r in t["path"]]),
        "captures": (["file", "start_local", "bytes", "sha256"],
                     [[c["file"], datetime.fromtimestamp(c["start"]).strftime("%Y-%m-%d %H:%M:%S"), c["bytes"], c["sha256"]] for c in t["captures"]]),
        "second-points": (["point", "addresses", "average_loss_pct", "minutes_measured", "late_replies"],
                          [[p["label"], p["addresses"], p["loss"], p["minutes"], p["late"]] for p in t["points"]]),
    }
    paths = []
    for suffix, (head, rows) in files.items():
        path = f"{stem}-{suffix}.csv"
        with open(path, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(head)
            w.writerows(rows)
        paths.append(path)
    return paths


def manifest(paths, t, report_id=None):
    """Text listing every file handed over with its SHA-256, so any later change to one can be detected."""
    from pathlib import Path
    lines = ["Case file manifest", f"Generated: {datetime.now().astimezone():%Y-%m-%d %H:%M:%S %Z}",
             f"Report: {report_id or '-'}", f"Software: Pi Network Monitor {t.get('software') or '-'}", "",
             "SHA-256                                                           FILE"]
    lines += [f"{sha256(p)}  {Path(p).name}" for p in paths]
    if t.get("captures"):
        lines += ["", f"Packet captures kept on the monitor for this period ({len(t['captures'])} files, available on request):"]
        lines += [f"{c['sha256']}  {c['file']}" for c in t["captures"]]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------- PDF
def story(t, voice=str):
    """The technical pages, as a function of the PDF kit."""
    built = parts(t, voice)
    return lambda kit: [f for part in built(kit).values() for f in part]


def parts(t, voice=str):
    """A function of the PDF kit giving {name: flowables}: intro, setup, path, routes, points, changes, outages, drops, captures, files."""
    def build(kit):
        from reportlab.lib.units import inch
        from reportlab.platypus import PageBreak, Paragraph, Spacer
        P = lambda x, style=kit.B: Paragraph(escape(str(x)).replace("\n", "<br/>") if x is not None else "-", style)
        when = lambda ts: datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
        pct = lambda v: "-" if v is None else f"{v:g}%"
        prov = t["provider"]
        sections = {}

        def new(name):
            sections[name] = []
            return sections[name]
        out = new("intro")
        out += [PageBreak(), Paragraph("Technical evidence", kit.H1),
                P("The detail behind the figures above, for the provider's network engineers. Every address below was measured by the "
                  "NetMonitor Tool during this period. Times are local.", kit.S)]

        # test setup
        out = new("setup")
        setup = [["Monitor", f"Raspberry Pi running Pi Network Monitor {t['software'] or ''}".strip()],
                 ["Connection", f"Wired Ethernet ({t['iface']})" + (f", {t['link']['speed']:g} Mbps" if t["link"].get("speed") else "")
                  + (", full duplex" if t["link"].get("duplex") else "")]]
        if t.get("direct_since"):
            setup.append(["Where it is plugged in", f"Directly into the {prov} gateway since {t['direct_since']:%Y-%m-%d %H:%M}: no customer router or "
                          "other equipment between the NetMonitor Tool and the provider's equipment"])
        if t.get("gateway"):
            setup.append(["Gateway", t["gateway"] + (f" ({t['gateway_name']})" if t.get("gateway_name") else "")])
        ro = t.get("route_out")
        if ro:
            setup.append(["Test traffic", f"Every test leaves by {ro['dev']}" + (f" to {ro['via']}" if ro.get("via") else "") + " (the NetMonitor Tool's only route to the internet)"])
            for dev, addr, default in ro["others"]:
                kind = "Wi-Fi" if dev.startswith("wl") else "Connection"
                setup.append([f"Other link ({dev})", f"{kind} on a separate local network ({addr})" + (
                    ", used only to read the customer router's logs. It has no route to the internet, so no test traffic passes through "
                    "the customer's router." if not default else f". It also has a default route, but tests use {ro['dev']}, the preferred one.")])
        if t.get("org"):
            setup.append(["Provider network", t["org"]])
        if t.get("clock_pct") is not None:
            setup.append(["Clock", f"Synchronised to network time (NTP) in {t['clock_pct']:g}% of checks; all times are from this clock"])
        out += [Paragraph("Test setup", kit.H2), kit.table([[P(a), P(b)] for a, b in setup], [1.6 * inch, 5.2 * inch], header=False)]

        # path
        out = new("path")
        path = t["path"]
        if path:
            st = t["starts"]
            out += [Paragraph("The network path, hop by hop", kit.H2),
                    P(f"Each address the NetMonitor Tool measured on the way to the internet. Loss is the share of direct pings to that address that went "
                      f"unanswered: at quiet times (scheduled runs every 5 minutes, not near a drop) and during drops (fast bursts as each drop began). "
                      f"'Loss began here' counts the drop bursts in which this was the nearest address from which every later hop also lost packets "
                      f"({st['bursts']} bursts; in {st['beyond']} the hops were clean and only the far servers lost packets). Operators come from who "
                      f"announces each address on the internet, and the route position for addresses not announced. A hop marked * ignores pings sent "
                      f"straight to it, so its loss cannot be measured that way.", kit.S),
                    kit.table([["HOP", "ADDRESS", "OPERATOR", "QUIET LOSS", "DROP LOSS", "DELAY", "LOSS BEGAN"]] +
                              [[P(r["ttl"] if r["ttl"] is not None else "dest", kit.S),
                                P(f"{r['group']} routers sharing traffic\n{r['ips'][0]} and others (all in the path spreadsheet)" if r.get("group") else
                                  r["ip"] + ("*" if r["silent"] else "") + (f"\n{r['name']}" if r["name"] else ""), kit.S),
                                P(r["operator"], kit.S),
                                P(f"{pct(r['quiet_loss'])} ({r['quiet_runs']})" if r["quiet_runs"] else "-", kit.S),
                                P(f"{pct(r['drop_loss'])} ({r['drop_runs']})" if r["drop_runs"] else "-", kit.S),
                                P(f"{r['rtt']:g} ms" if r["rtt"] is not None else "-", kit.S), P(r["first_loss"] or "-", kit.S)]
                               for r in display_rows(path)], [0.4 * inch, 1.45 * inch, 1.9 * inch, 0.8 * inch, 0.85 * inch, 0.6 * inch, 0.8 * inch])]
            pr = [r for r in path if r["provider"] and r["kind"] == "hop"]
            if pr:
                kh = key_hop(t)
                by_hop = Counter(r["ttl"] for r in pr)
                lines = [f"{len(pr)} {prov} router address(es) were measured, at hops {min(by_hop)} to {max(by_hop)}: "
                         + "; ".join(f"hop {h}: " + (next(r["ip"] for r in pr if r["ttl"] == h) if n == 1 else f"{n} addresses (traffic is shared across several routers)")
                                     for h, n in sorted(by_hop.items()))
                         + ". Every one is listed in the table above and in the path spreadsheet."]
                if kh:
                    lines += finding_lines(kh, prov)
                out += [Spacer(1, 4)] + [P("• " + x) for x in lines]

        # route scans
        out = new("routes")
        rt = t.get("route")
        if rt:
            op = {r["ip"]: r["operator"] for r in path}
            out += [Paragraph("Route traces", kit.H2),
                    P((f"{rt['scans']} route traces (traceroute, 10 probes per hop) in this period." if rt["source"] == "history" else
                       "The route as traced by the latest scan (route traces are kept from this version on).")
                      + " Loss here is the share of traceroute probes a hop did not answer; many routers answer these only some of the "
                        "time, so it is not loss on the line unless every later hop shows it too. All addresses seen at each hop are listed.", kit.S),
                    kit.table([["HOP", "ADDRESSES SEEN", "OPERATOR", "TRACE LOSS", "DELAY"]] +
                              [[h["ttl"], P("\n".join(ip + (f" ({h['names'][ip]})" if ip in h["names"] else "") for ip in h["ips"][:6]) or "* (no reply)", kit.S),
                                P(next((op[ip] for ip in h["ips"] if ip in op), "-"), kit.S), pct(h["loss"]), f"{h['avg']:g} ms" if h["avg"] is not None else "-"]
                               for h in rt["main"]], [0.4 * inch, 2.6 * inch, 2.2 * inch, 0.8 * inch, 0.8 * inch])]
            if rt["source"] == "history" and len(rt["variants"]) > 1:
                out += [Spacer(1, 4), P(f"The route took {len(rt['variants'])} or more forms in this period:", kit.S),
                        kit.table([["SCANS", "FIRST", "LAST", "ADDRESSES (HOP BY HOP)"]] +
                                  [[v["scans"], when(v["first"]), when(v["last"]), P(" > ".join(ip for _, ip in v["hops"]), kit.S)] for v in rt["variants"]],
                                  [0.6 * inch, 1.4 * inch, 1.4 * inch, 3.4 * inch])]

        # once a second
        out = new("points")
        if t["points"]:
            out += [Paragraph("Points measured once a second", kit.H2),
                    P("Average share of the once-a-second tests that failed over the whole period, quiet times included. The web connection and "
                      "DNS lookup are ordinary traffic, not ping. Late: replies that came back after more than a second (counted as lost).", kit.S),
                    kit.table([["POINT", "ADDRESS", "AVERAGE LOSS", "MINUTES", "LATE"]] +
                              [[P(p["label"], kit.S), P(p["addresses"] or "-", kit.S), pct(p["loss"]), p["minutes"], p["late"]] for p in t["points"]],
                              [2.5 * inch, 1.9 * inch, 0.9 * inch, 0.8 * inch, 0.7 * inch])]

        # changes
        out = new("changes")
        if t["changes"]:
            out += [Paragraph("Route, address and cable link changes", kit.H2),
                    kit.table([["TIME", "WHAT", "DETAIL"]] + [[when(c["t"]), P(c["kind"], kit.S), P(c["text"], kit.S)] for c in t["changes"][:60]],
                              [1.5 * inch, 1.4 * inch, 3.9 * inch])]

        # outages
        out = new("outages")
        if t["outages"]:
            out += [Paragraph("Every outage, with the measurements taken during it", kit.H2),
                    P("Modem: whether the gateway still answered. Burst: the fast pings taken at the time. Internet loss: their average loss to the "
                      "public servers. Loss began: the nearest point from which everything further out lost packets.", kit.S),
                    kit.table([["START", "END", "LENGTH", "MODEM", "BURST", "NET LOSS", "LOSS BEGAN"]] +
                              [[when(o["start"]), datetime.fromtimestamp(o["end"]).strftime("%H:%M:%S"), f"{o['seconds']:.0f} s",
                                {True: "answered", False: "silent", None: "-"}[o["modem"]], P((o["burst"] or "-").replace("_", " "), kit.S),
                                pct(o["internet_loss"]), P(o["loss_started"] or "-", kit.S)] for o in t["outages"]],
                              [1.35 * inch, 0.7 * inch, 0.6 * inch, 0.7 * inch, 0.95 * inch, 0.8 * inch, 1.7 * inch])]

        # drops in detail
        out = new("drops")
        if t["drops"]:
            name = drop_points.where_label(t["drops"], prov)
            where = {"gateway": "the gateway too", "isp": name or f"{prov} router too", "beyond": f"only beyond the {prov} router",
                     "upstream": f"beyond the gateway ({prov} router not measured then)"}
            out += [Paragraph(f"The {len(t['drops'])} longest short drops in detail", kit.H2),
                    P(f"{config.get('PING_TARGET_2', '1.1.1.1')} too: pings the second internet server also lost during the drop (or yes, for drops recorded before the count was kept). Web / DNS: whether the ordinary connection and lookup "
                      "tested once a second also failed for at least half of the drop (only for drops recorded since that test began).", kit.S),
                    kit.table([["START", "LENGTH", "ALSO LOST AT", f"{config.get('PING_TARGET_2', '1.1.1.1')} TOO", "WEB / DNS", "LATE"]] +
                              [[when(b["t"]), f"{b['seconds']} s", P(where.get(b.get("where"), "-"), kit.S),
                                b.get("confirm_lost", "-") if b.get("confirm_lost") is not None else ("yes" if b.get("confirmed") else "-"),
                                " / ".join({True: "failed", False: "ok", None: "-"}[blipmon.also_failed(b, k)] for k in ("tcp", "dns")),
                                b.get("late", "-")] for b in t["drops"]],
                              [1.4 * inch, 0.6 * inch, 2.4 * inch, 0.8 * inch, 1.0 * inch, 0.5 * inch])]

        # captures
        out = new("captures")
        caps = t["captures"]
        if caps:
            total = sum(c["bytes"] for c in caps)
            out += [Paragraph("Packet captures", kit.H2),
                    P(f"{len(caps)} one-minute packet captures from around drops are kept on the monitor for this period "
                      f"({total / 1e6:.1f} MB, {when(caps[0]['start'])} to {when(caps[-1]['start'])}). They hold packet headers only (ping, ARP, DNS "
                      f"and port 443) and can be provided on request. Each file's SHA-256 is listed in the manifest, so a copy can be checked "
                      f"against it. The first {min(len(caps), CAPTURE_ROWS)}:", kit.S),
                    kit.table([["FILE", "START", "SIZE", "SHA-256 (FIRST 16)"]] +
                              [[c["file"], when(c["start"]), f"{c['bytes'] / 1000:.0f} kB", c["sha256"][:16]] for c in caps[:CAPTURE_ROWS]],
                              [1.7 * inch, 1.6 * inch, 0.8 * inch, 2.7 * inch])]

        out = new("files")
        out += [Paragraph("Files and checksums", kit.H2),
                P("The zip version of this case file holds the spreadsheets (every outage and drop, every hop reading, the path table above, "
                  "the once-a-second points and the capture list) and manifest.txt, which gives each file's SHA-256 checksum.", kit.S)]
        return {k: v for k, v in sections.items() if v}
    return build


# ----------------------------------------------------------------- diagram
def path_nodes(t, target="the internet"):
    """Boxes for the cover's path diagram: [{"title", "detail", "mark"}], mark being "loss" (where loss began), "silent" (ignores
    pings) or ""; None when there is no provider hop to show."""
    path = t.get("path") or []
    hops = [r for r in path if r["kind"] == "hop" and r["provider"]]
    if not hops:
        return None
    kh = key_hop(t) or {}
    nodes = [{"title": "NetMonitor", "detail": "Tool (the Pi)", "mark": ""}]
    gw = next((r for r in path if r["kind"] == "gw"), None)
    if gw:
        nodes.append({"title": "Gateway", "detail": gw["ip"], "mark": ""})
    for ttl in sorted({r["ttl"] for r in hops}):
        rows = [r for r in hops if r["ttl"] == ttl]
        mark = "loss" if ttl == kh.get("ttl") else "silent" if all(r["silent"] for r in rows) else ""
        detail = rows[0]["ip"] if len(rows) == 1 else (kh["ip"] if mark == "loss" else f"{len(rows)} routers")
        nodes.append({"title": f"Hop {ttl}", "detail": detail, "mark": mark})
    nodes.append({"title": "Internet", "detail": target, "mark": ""})
    return nodes


def diagram(kit, nodes, caption, width=470):
    """A row of boxes joined by arrows, the hop where loss began in red, with `caption` under it."""
    from reportlab.graphics.shapes import Drawing, Line, Polygon, Rect, String
    from reportlab.lib import colors
    n = len(nodes)
    gap = 12
    box = (width - gap * (n - 1)) / n
    h, top = 34, 34
    d = Drawing(width, top + h + 6)
    red, grey = kit.bad, colors.HexColor("#9a9993")
    for i, node in enumerate(nodes):
        x = i * (box + gap)
        mark = node["mark"]
        d.add(Rect(x, top, box, h, rx=4, ry=4, strokeWidth=1.6 if mark == "loss" else 0.8,
                   strokeColor=red if mark == "loss" else grey, fillColor=colors.HexColor("#fdecea") if mark == "loss" else colors.white))
        size = 6.5 if box < 60 else 7.5
        d.add(String(x + box / 2, top + h - 12, node["title"], fontName="Helvetica-Bold", fontSize=size, textAnchor="middle",
                     fillColor=red if mark == "loss" else kit.ink))
        d.add(String(x + box / 2, top + 9, node["detail"], fontSize=size - 0.5, textAnchor="middle", fillColor=grey if mark == "silent" else kit.ink))
        if mark == "silent":
            d.add(String(x + box / 2, top - 9, "no ping replies", fontSize=6, textAnchor="middle", fillColor=grey))
        if mark == "loss":
            d.add(String(x + box / 2, top - 24, caption, fontName="Helvetica-Bold", fontSize=7, textAnchor="middle", fillColor=red))
            d.add(Line(x + box / 2, top - 2, x + box / 2, top - 16, strokeColor=red, strokeWidth=0.8))
        if i < n - 1:
            y = top + h / 2
            d.add(Line(x + box + 1, y, x + box + gap - 3, y, strokeColor=grey, strokeWidth=0.8))
            d.add(Polygon([x + box + gap - 1, y, x + box + gap - 4, y + 2, x + box + gap - 4, y - 2], fillColor=grey, strokeColor=grey))
    return d
