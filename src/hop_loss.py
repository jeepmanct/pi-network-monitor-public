#!/usr/bin/env python3
"""Per-hop loss (MTR-style) plus several independent destinations pinged at the same moment.

Every run reads the hops found by the route scan (path_monitor, data/path_snapshot.json), picks the provider's first hop and a few
hops beyond it, and pings those hops and the public destinations all at once for the same short window. Two findings come out:

  where loss first appears   the nearest hop on the path that lost packets, so "the modem and the first hop were clean, loss
                             started at hop 4" can be shown to the provider
  all together or one only   if every destination lost packets in the same window the line itself dropped; if only one did,
                             that server (or its route) was the problem

Pings go straight to each hop's own address, so a router that rate-limits its replies can show some loss on its own; a hop is only
blamed when it and everything after it lost packets (see where_loss_starts). Each run is also kept in data/hop_log.json.
`mtr` is not needed: it would add a package that needs sudo, and this uses plain ping like the rest of the monitor.

Metrics: hop_probe_loss_percent{hop,ip}, hop_probe_rtt_ms{hop,ip}, dest_loss_percent{dest}, dest_ms{dest}, dests_all_lost (0/1),
clock_synchronized.    Log: data/hop_log.json
"""
import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor

import requests

import archive
import config
import netsetup
import outage_diag
import pingutil
import web_check
from network_id import as_ids, get_network_id

influx_url = config.INFLUX_WRITE_URL
LOG_FILE = config.DATA_DIR / "hop_log.json"
LOG_MAX = 6000                  # about three weeks at one run per five minutes
PROBES = 20                     # pings per target in a scheduled run (about 4 seconds)
HOPS_BEYOND = 4                 # hops measured after the provider's first hop
LOSS_MARK = 20.0                # percent: at or above this a hop counts as losing packets
SILENT_MIN_RUNS = 3            # runs with something beyond answering before a hop is written off as ignoring pings
DEFAULT_DESTS = ("8.8.8.8", "1.1.1.1", "9.9.9.9", "208.67.222.222")


def destinations():
    """Independent public destinations (LOSS_DESTS in netmon.conf, comma separated), always including PING_TARGET."""
    raw = config.get("LOSS_DESTS", "") or ""
    wanted = [d.strip() for d in raw.split(",") if d.strip()] or list(DEFAULT_DESTS)
    return list(dict.fromkeys([config.PING_TARGET] + wanted))[:6]


def pick_hops(snapshot, gateway, net_id=None):
    """The hops to measure, from a route scan snapshot: [{"ttl", "ip"}]. Starts at the provider's first hop (the first answering
    address after the modem/router) and takes HOPS_BEYOND more. Hops that never answered the scan, the gateway itself and the final
    destination are left out (the destinations are measured separately)."""
    if not snapshot or snapshot.get("network_id") not in (None, net_id or snapshot.get("network_id")):
        return []
    final = snapshot.get("target")
    out = []
    for h in snapshot.get("hops", []):
        ip = h.get("ip")
        if not ip or ip == gateway or ip == final or h.get("ttl", 0) < 2:
            continue
        if h.get("loss") is not None and h["loss"] >= 50:
            continue                                        # ignores pings sent to it: nothing could be learned
        out.append({"ttl": h["ttl"], "ip": ip})
        if len(out) >= 1 + HOPS_BEYOND:
            break
    return out


def load_snapshot():
    try:
        with open(config.DATA_DIR / "path_snapshot.json") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def measure(count=PROBES, interval=0.2, net_id=None, ping=None, snapshot=None, gateway=None):
    """Ping the gateway, the chosen hops and the destinations at once. Returns
    {"gateway": {"ip","loss","avg"}|None, "hops": [{"ttl","ip","loss","avg"}], "dests": [{"ip","loss","avg"}]}."""
    ping = ping or pingutil.run_ping
    net_id = net_id or get_network_id()
    gateway = gateway or outage_diag.default_gateway()
    snapshot = snapshot if snapshot is not None else load_snapshot()
    hops = pick_hops(snapshot, gateway, net_id)
    jobs = ([("gateway", 0, gateway)] if gateway else []) + [("hop", h["ttl"], h["ip"]) for h in hops] + [("dest", 0, d) for d in destinations()]

    def one(job):
        try:
            r = ping(job[2], count=count, interval=interval)
        except Exception as e:
            logging.warning("hop ping %s failed: %s", job[2], e)
            r = {"loss": 100.0, "avg": None}
        return {"ip": job[2], "loss": r["loss"], "avg": r["avg"]}

    with ThreadPoolExecutor(max_workers=len(jobs) or 1) as pool:
        results = list(pool.map(one, jobs))
    out = {"gateway": None, "hops": [], "dests": []}
    for (kind, ttl, _), r in zip(jobs, results):
        if kind == "gateway":
            out["gateway"] = r
        elif kind == "hop":
            out["hops"].append({"ttl": ttl, **r})
        else:
            out["dests"].append(r)
    return out


# ------------------------------------------------------------------ findings
def silent_hops(records):
    """Addresses of hops that never answer pings sent to them: lost every packet in every record they appear in, while something
    farther along answered in at least SILENT_MIN_RUNS of them. Their 100% says nothing about the line."""
    answered, proof = set(), {}
    for r in records:
        for h in r.get("hops", []):
            if h["loss"] < 100:
                answered.add(h["ip"])
            elif any(x["loss"] < 100 for x in r.get("dests", [])):
                proof[h["ip"]] = proof.get(h["ip"], 0) + 1
    return {ip for ip, n in proof.items() if n >= SILENT_MIN_RUNS and ip not in answered}


def mark_silent(result, silent):
    """A copy of one measurement with the hops in `silent` flagged, so they are kept but never counted as loss."""
    return dict(result, hops=[dict(h, silent=True) if h["ip"] in silent else h for h in result.get("hops", [])])


def counted_hops(result):
    return [h for h in result.get("hops", []) if not h.get("silent")]


def first_loss(result, mark=LOSS_MARK):
    """Where loss first shows along the path in ONE measurement: ("none", None) when nothing lost packets, ("gateway", gw),
    ("hop", hop) for the first hop (in path order) from which every later hop also lost packets, or ("beyond", None) when the
    hops were clean but the destinations lost packets."""
    gw = result.get("gateway")
    if gw and gw["loss"] >= mark:
        return "gateway", gw
    hops = sorted(counted_hops(result), key=lambda h: h["ttl"])
    for i, h in enumerate(hops):
        if all(x["loss"] >= mark for x in hops[i:]):
            return "hop", h
    if any(d["loss"] >= mark for d in result.get("dests", [])):
        return "beyond", None
    return "none", None


def spread(result, mark=LOSS_MARK):
    """"all" if every destination lost packets, "one" if only some did, "none" if none did."""
    lost = [d["loss"] >= mark for d in result.get("dests", [])]
    if not lost or not any(lost):
        return "none"
    return "all" if all(lost) else "some"


def where_loss_starts(records, mark=LOSS_MARK, words=None):
    """Plain-English findings from several measurements (hop_log entries or drop probes); [] when there is no loss to talk about."""
    silent = silent_hops(load_log() + list(records))
    records = [mark_silent(r, silent) for r in records]
    lossy = [(r, first_loss(r, mark)) for r in records]
    lossy = [(r, f) for r, f in lossy if f[0] != "none"]
    if not lossy:
        return []
    n, total = len(lossy), len(records)
    w = words or netsetup.span([r.get("t") for r, _ in lossy], next((r.get("network_id") for r, _ in reversed(lossy) if r.get("network_id")), None))
    box = w.hop1
    kinds = [f[0] for _, f in lossy]
    out = []
    gw_n = kinds.count("gateway")
    hops = [f[1] for _, f in lossy if f[0] == "hop"]
    if gw_n * 2 > n:
        out.append(f"Loss was seen in {n} of {total} path measurements, and in {gw_n} of those the {box} itself lost packets, "
                   f"so the problem is between the NetMonitor Tool and the {box} or in the {box}.")
    else:
        parts = []
        beyond = kinds.count("beyond")
        if hops:
            common = max({h["ip"] for h in hops}, key=lambda ip: sum(1 for h in hops if h["ip"] == ip))
            same = [h for h in hops if h["ip"] == common]
            nth = f"first hop beyond the {box}" if min(h["ttl"] for h in same) <= 2 else f"hop {same[0]['ttl']}"
            parts.append(f"in {len(same)} of them loss first appeared at {nth} (the provider's network)")
        if beyond:
            parts.append(f"in {beyond} the {box} and the hops measured were clean and only the far destinations lost packets")
        if gw_n:
            parts.append(f"in {gw_n} the {box} itself lost packets")
        out.append(f"Loss appeared in {n} of {total} path measurements; " + "; ".join(parts) + ".")
        if hops or beyond:
            after = (f" Loss that starts after the {box} is past the {box}: in the modem, the line or the provider's network."
                     if w.setup in ("router", "mixed") else f" Loss that starts after the {box} is not caused by the home network.")
            out.append(f"The {box} answered every packet in " + ("all of them." if not gw_n else f"{n - gw_n} of them.") + after)
    spreads = [spread(r, mark) for r, _ in lossy]
    if spreads.count("all"):
        out.append(f"In {spreads.count('all')} of {n} lossy measurements every destination lost packets at the same moment "
                   "(they are independent servers), which points to the line, not to one server."
                   + (f" In {spreads.count('some')} only some did." if spreads.count("some") else ""))
    elif spreads.count("some"):
        out.append(f"In {spreads.count('some')} lossy measurements only some destinations lost packets, which can mean one server or route rather than the line.")
    return out


# ------------------------------------------------------------------- storage
def load_log(net_id=None, since=0):
    try:
        with open(LOG_FILE) as f:
            log = json.load(f)
    except (OSError, ValueError):
        log = []
    log = archive.with_archive("hop_log", log, since)
    return [r for r in log if r["t"] >= since and (net_id is None or r.get("network_id") in (None, *as_ids(net_id)))]


def save(entry):
    try:
        log = archive.read_log(LOG_FILE)
        log.append(entry)
        archive.spill("hop_log", log[:-LOG_MAX])
        tmp = f"{LOG_FILE}.tmp"
        with open(tmp, "w") as f:
            json.dump(log[-LOG_MAX:], f)
        os.replace(tmp, LOG_FILE)
    except OSError as e:
        logging.error("could not save hop log: %s", e)


def influx_lines(result, base):
    lines = []
    for h in result["hops"]:
        tag = f"{base},hop={h['ttl']:02d},ip={h['ip']}"
        lines.append(f"hop_probe_loss_percent,{tag} value={h['loss']}")
        if h["avg"] is not None:
            lines.append(f"hop_probe_rtt_ms,{tag} value={h['avg']}")
    for d in result["dests"]:
        lines.append(f"dest_loss_percent,{base},dest={d['ip']} value={d['loss']}")
        if d["avg"] is not None:
            lines.append(f"dest_ms,{base},dest={d['ip']} value={d['avg']}")
    if result["dests"]:
        lines.append(f"dests_all_lost,{base} value={1 if spread(result, 100.0) == 'all' else 0}")
    return lines


def main():
    config.setup_logging("hop_loss")
    nid = get_network_id()
    result = measure(net_id=nid)
    result["web"] = web_check.run_safely()
    base = f"host={config.HOSTNAME},network_id={nid}"
    lines = influx_lines(result, base)
    try:
        import clock_sync
        lines += clock_sync.influx_lines(clock_sync.status(), base)
    except Exception as e:
        logging.warning("clock status failed: %s", e)
    try:
        requests.post(influx_url, data="\n".join(lines), timeout=5)
    except Exception as e:
        logging.error("Failed to write hop metrics: %s", e)
    kind, hop = first_loss(result)
    save({"t": time.time(), "network_id": nid, **result})
    print(f"{len(result['hops'])} hops, {len(result['dests'])} destinations: {kind}" + (f" at hop {hop['ttl']}" if kind == "hop" else ""))
    for h in result["hops"]:
        print(f"  hop {h['ttl']:>2} {h['ip']:<16} loss {h['loss']}%  avg {h['avg']} ms")
    for d in result["dests"]:
        print(f"  dest {d['ip']:<16} loss {d['loss']}%  avg {d['avg']} ms")


if __name__ == "__main__":
    main()
