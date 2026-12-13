#!/usr/bin/env python3
"""Hop-by-hop route monitoring (like MTR). Every run traces the route to the
ping target with 10 probes per hop and records loss and latency for each hop,
so a problem can be pinned on a specific hop ("loss starts at hop 3, your
ISP's first router") instead of just "the internet is slow".

Loss at a single hop that disappears further along is just a router that
rate-limits its replies, and is ignored. Loss is only blamed on a hop when it
continues to the destination.

The gateway (hop 1) is blamed only if direct pings to it lost packets too (see gateway_check.py).

Metrics: path_hop_ms{hop}, path_hop_loss_percent{hop}, path_final_loss_percent,
path_loss_hop (0 = none), path_reached.   Snapshot: data/path_snapshot.json
Events: route_change (the first hops of the route changed, confirmed twice).
"""
import ipaddress
import json
import logging
import os
import re
import socket
import subprocess
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import requests

import config
import events
import gateway_check
import netsetup
import pingutil
from network_id import get_network_id

influx_url = config.INFLUX_WRITE_URL
SNAPSHOT = config.DATA_DIR / "path_snapshot.json"
STATE = config.state_file("path_monitor.json")
PROBES = 10
GATEWAY_PINGS = 50             # direct pings to the gateway while the route is traced (about 10 s)
LOSS_THRESHOLD = 30.0          # percent of probes lost at a hop (and beyond) before it is blamed
SIGNATURE_HOPS = 4
IP_RE = re.compile(r"^\d+\.\d+\.\d+\.\d+$")
CGNAT = ipaddress.ip_network("100.64.0.0/10")


# ----------------------------------------------------------------- parsing
def parse_traceroute(text):
    """Parse `traceroute -n -q N` output into hops:
    [{"ttl", "ips": {ip: replies}, "rtts": [ms], "probes", "lost"}]"""
    hops = []
    for line in text.splitlines():
        tokens = line.split()
        if not tokens or not tokens[0].isdigit():
            continue
        hop = {"ttl": int(tokens[0]), "ips": Counter(), "rtts": [], "lost": 0}
        current = None
        for tok in tokens[1:]:
            if tok == "*":
                hop["lost"] += 1
            elif IP_RE.match(tok):
                current = tok
            elif tok == "ms" or tok.startswith("!"):
                continue
            else:
                try:
                    rtt = float(tok)
                except ValueError:
                    continue
                hop["rtts"].append(rtt)
                if current:
                    hop["ips"][current] += 1
        hop["probes"] = hop["lost"] + len(hop["rtts"])
        hops.append(hop)
    return hops


def summarise(hops):
    """Per-hop summary dicts (loss %, latency stats, main responder)."""
    out = []
    for h in hops:
        rt = h["rtts"]
        out.append({
            "ttl": h["ttl"], "ip": h["ips"].most_common(1)[0][0] if h["ips"] else None, "ips": sorted(h["ips"]),
            "loss": round(100 * h["lost"] / h["probes"], 1) if h["probes"] else None,
            "avg": round(sum(rt) / len(rt), 2) if rt else None, "min": min(rt) if rt else None, "max": max(rt) if rt else None,
            "probes": h["probes"],
        })
    return out


def find_culprit(summary, target, threshold=LOSS_THRESHOLD):
    """The first hop from which loss continues all the way to the destination, or None.
    Returns (culprit_hop|None, reached_destination, final_loss)."""
    if not summary:
        return None, False, None
    final = next((h for h in summary if h["ip"] == target or target in h["ips"]), None)
    if final is None:
        return None, False, None
    if final["loss"] is None or final["loss"] < threshold:
        return None, True, final["loss"]
    upto = [h for h in summary if h["ttl"] <= final["ttl"] and h["loss"] is not None]
    culprit = None
    for i, h in enumerate(upto):
        if all(x["loss"] >= threshold for x in upto[i:]):
            culprit = h
            break
    return culprit, True, final["loss"]


def classify(ip, ttl, gateway, modem=False, name=None):
    """Who owns this hop: used for plain-language explanations. `modem`: the gateway is the provider-facing modem.
    `name`: what to call the gateway (see netsetup.py)."""
    if ip is None:
        return "unknown"
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return "unknown"
    if ip == gateway or (ttl == 1 and a.is_private):
        return "your " + (name or ("modem" if modem else "router"))
    if a in CGNAT:
        return "your provider (carrier-grade NAT)"
    if a.is_private:
        return "your provider's internal network" if modem else "your network or provider's internal network"
    return "your provider or upstream network" if ttl <= 6 else "the wider internet"


def reverse_dns(ips, timeout=2.0):
    names = {}

    def look(ip):
        try:
            names[ip] = socket.gethostbyaddr(ip)[0]
        except OSError:
            pass
    ts = [threading.Thread(target=look, args=(ip,), daemon=True) for ip in ips if ip]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout)
    return names


# --------------------------------------------------------------- route change
def signature(summary):
    return [sorted(h["ips"]) for h in summary[:SIGNATURE_HOPS]]


def route_changed(old, new):
    """True if any of the first hops answered from a completely different set of addresses."""
    for a, b in zip(old, new):
        if a and b and not set(a) & set(b):
            return True
    return False


def check_route_change(summary, state, now=None):
    """Debounced: a change must be seen on two consecutive runs. Returns (state, event_text|None)."""
    sig = signature(summary)
    cur, cand = state.get("current"), state.get("candidate")
    if cur is None:
        state["current"] = sig
        state.pop("candidate", None)
        return state, None
    if not route_changed(cur, sig):
        state.pop("candidate", None)
        return state, None
    if cand is not None and not route_changed(cand, sig):
        text = f"First hops changed from {' > '.join(','.join(h) or '*' for h in cur)} to {' > '.join(','.join(h) or '*' for h in sig)}"
        state["current"] = sig
        state.pop("candidate", None)
        return state, text
    state["candidate"] = sig
    return state, None


# ------------------------------------------------------------------- runner
def trace(target=None):
    target = target or config.PING_TARGET
    out = subprocess.run(["traceroute", "-4", "-n", "-q", str(PROBES), "-w", "1", "-m", "20", target],
                         capture_output=True, text=True, timeout=120).stdout
    return parse_traceroute(out)


def gateway_ip():
    try:
        return re.search(r"default via (\S+)", subprocess.check_output(["ip", "route", "show", "default"], text=True)).group(1)
    except Exception:
        return None


def trace_checked(gateway, target=None):
    """trace(), with direct pings to the gateway running at the same time. Returns (hops, ping result or None)."""
    def ping():
        try:
            return pingutil.run_ping(gateway, count=GATEWAY_PINGS, interval=0.2)
        except Exception as e:
            logging.warning("gateway ping failed: %s", e)
            return None
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(ping) if gateway else None
        hops = trace(target)
        return hops, future.result() if future else None


def culprit_text():
    """Sentence for alerts: where loss starts. Reads the latest snapshot."""
    try:
        with open(SNAPSHOT) as f:
            snap = json.load(f)
    except (OSError, ValueError):
        return ""
    if snap.get("network_id") not in (None, get_network_id()):
        return ""
    snap = gateway_check.review(snap)
    c = snap.get("culprit")
    if snap.get("gateway_cleared") and not (c and c.get("ip")):
        return "Where the loss begins could not be pinned down: direct pings to hop 1 show it losing nothing."
    if not c:
        return ""
    name = f" {c['name']}" if c.get("name") else ""
    cleared = " Hop 1 is not blamed: direct pings to it show no loss." if snap.get("gateway_cleared") else ""
    return (f"Loss begins at hop {c['ttl']} ({c['ip']}{name}), {c['label']}: about {c['loss']:.0f}% of probes are lost there and at every hop after it."
            + cleared)


HISTORY_MAX = 4500              # about a month of route scans at one per 10 minutes; older ones go to data/archive/


def save_history(snap):
    """Keep each route scan (hop, address, loss, delay, name) in data/path_log.json, so reports can show the route over time."""
    import archive
    path = config.DATA_DIR / "path_log.json"
    entry = {"t": snap["time"], "network_id": snap["network_id"], "target": snap["target"], "reached": snap["reached"],
             "hops": [{k: h.get(k) for k in ("ttl", "ip", "ips", "loss", "avg", "name") if h.get(k) not in (None, "", [])} for h in snap["hops"]]}
    try:
        log = archive.read_log(path)
        log.append(entry)
        archive.spill("path_log", log[:-HISTORY_MAX])
        tmp = f"{path}.tmp"
        with open(tmp, "w") as f:
            json.dump(log[-HISTORY_MAX:], f)
        os.replace(tmp, path)
    except OSError as e:
        logging.error("could not save route history: %s", e)


def load_history(net_ids=None, since=0, until=None):
    """Route scans kept by save_history, with archived ones for an earlier start."""
    import archive
    from network_id import as_ids
    try:
        with open(config.DATA_DIR / "path_log.json") as f:
            log = json.load(f)
    except (OSError, ValueError):
        log = []
    log = archive.with_archive("path_log", log, since)
    ids = None if net_ids is None else set(as_ids(net_ids))
    return [r for r in log if r["t"] >= since and (until is None or r["t"] <= until) and (ids is None or r.get("network_id") in ids)]


def main():
    config.setup_logging("path_monitor")
    target = config.PING_TARGET
    gw = gateway_ip()
    hops, gw_ping = trace_checked(gw, target)
    summary = summarise(hops)
    culprit, reached, final_loss = find_culprit(summary, target)
    names = reverse_dns([h["ip"] for h in summary])
    words = netsetup.words()
    for h in summary:
        h["name"] = names.get(h["ip"], "")
        h["label"] = classify(h["ip"], h["ttl"], gw, words.at_modem, words.gw if words.setup else None)
    if culprit:
        culprit = next(h for h in summary if h["ttl"] == culprit["ttl"])
    cgnat = any(h["ip"] and ipaddress.ip_address(h["ip"]) in CGNAT for h in summary[1:4])
    nid = get_network_id()
    snap = {"network_id": nid, "time": time.time(), "target": target, "reached": reached, "final_loss": final_loss, "hops": summary,
            "culprit": culprit, "cgnat_suspected": cgnat, "gateway": gw, "gateway_ping": gw_ping}
    snap = gateway_check.review(snap)
    culprit = snap["culprit"]
    tmp = f"{SNAPSHOT}.tmp"
    with open(tmp, "w") as f:
        json.dump(snap, f)
    os.replace(tmp, SNAPSHOT)
    save_history(snap)

    base = f"host={config.HOSTNAME},network_id={nid}"
    lines = [f"path_reached,{base} value={1 if reached else 0}", f"path_loss_hop,{base} value={culprit['ttl'] if culprit else 0}"]
    if final_loss is not None:
        lines.append(f"path_final_loss_percent,{base} value={final_loss}")
    for h in summary:
        if h["avg"] is not None:
            lines.append(f"path_hop_ms,{base},hop={h['ttl']:02d} value={h['avg']}")
        if h["loss"] is not None:
            lines.append(f"path_hop_loss_percent,{base},hop={h['ttl']:02d} value={h['loss']}")
    try:
        requests.post(influx_url, data="\n".join(lines), timeout=5)
    except Exception as e:
        logging.error("Failed to write path metrics: %s", e)

    try:
        with open(STATE) as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    if state.get("network_id") != nid:
        state = {"network_id": nid}              # a different location has a different route: start over, no "change" event
    state, change = check_route_change(summary, state)
    with open(STATE, "w") as f:
        json.dump(state, f)
    if change:
        events.record("route_change", "Route to the internet changed", change, "info")
    try:
        import path_watch
        path_watch.check(net_id=nid)
    except Exception as e:
        logging.error("path watch failed: %s", e)
    print(f"{len(summary)} hops, reached={reached}, final loss={final_loss}, culprit={culprit['ttl'] if culprit else None}, cgnat={cgnat}")
    for h in summary:
        print(f"  {h['ttl']:>2} {h['ip'] or '*':<16} loss {h['loss']}%  avg {h['avg']} ms  {h['label']}  {h['name']}")


if __name__ == "__main__":
    main()
