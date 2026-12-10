#!/usr/bin/env python3
"""Health of this Pi's own network link - the cable and switch port it
depends on. A cable or port that is going bad shows up as the link
negotiating down (1000 -> 100 Mbps), carrier flaps, or climbing error counts
long before anything fails outright.

Metrics: link_speed_mbps, link_duplex_full, link_downgraded (1 if slower than
the best speed ever seen), link_carrier_changes_delta, link_errors_delta,
link_drops_delta,
tcp_retransmit_percent (share of this Pi's own TCP data that had to be sent again).      Events: link (speed/duplex change, flapping)
Reads only /sys/class/net, no root needed.
"""
import json
import logging
import os
import time

import requests

import config
import events
from network_id import get_network_id

influx_url = config.INFLUX_WRITE_URL
STATE = config.state_file("link_health.json")
TCP_MIN_SEGMENTS = 200       # below this, one resend would look like a big percentage
ERROR_COUNTERS = ("rx_errors", "tx_errors", "rx_crc_errors", "rx_length_errors", "rx_missed_errors")
DROP_COUNTERS = ("rx_dropped", "tx_dropped")


def _sys(iface, name, default=None):
    try:
        with open(f"/sys/class/net/{iface}/{name}") as f:
            return f.read().strip()
    except OSError:
        return default


def read_link(iface):
    """Current link facts, or None for an interface that doesn't exist."""
    if _sys(iface, "operstate") is None:
        return None
    speed = _sys(iface, "speed")
    link = {"carrier": _sys(iface, "carrier") == "1", "duplex": _sys(iface, "duplex"),
            "speed": int(speed) if speed and speed.lstrip("-").isdigit() and int(speed) > 0 else None,
            "carrier_changes": int(_sys(iface, "carrier_changes", 0) or 0), "counters": {}}
    for c in ERROR_COUNTERS + DROP_COUNTERS:
        v = _sys(iface, f"statistics/{c}")
        link["counters"][c] = int(v) if v and v.isdigit() else 0
    return link


def read_tcp(path="/proc/net/snmp"):
    """{"OutSegs", "RetransSegs"} counted by the kernel for all of this Pi's TCP traffic, or None."""
    try:
        with open(path) as f:
            names, values = [line.split()[1:] for line in f if line.startswith("Tcp:")][:2]
        found = dict(zip(names, values))
        return {k: int(found[k]) for k in ("OutSegs", "RetransSegs")}
    except (OSError, ValueError, KeyError):
        return None


def tcp_retransmit_percent(cur, prev):
    """Share of TCP segments sent again since the last run; None with too little traffic to mean anything."""
    if not cur or not prev:
        return None
    sent = delta(cur["OutSegs"], prev["OutSegs"])
    return round(100 * delta(cur["RetransSegs"], prev["RetransSegs"]) / sent, 2) if sent >= TCP_MIN_SEGMENTS else None


def delta(cur, prev):
    """Counter difference; a counter that went backwards was reset by a reboot, so count from zero."""
    return cur - prev if cur >= prev else cur


def best_speeds(state, net_id):
    """Best negotiated speed ever seen, kept PER LOCATION: a 100 Mbps switch port at a new
    place isn't a downgrade from a gigabit port somewhere else."""
    best = dict(state.get("best") or {})
    if "best_speed" in state and not best and net_id:          # state written before locations were tracked
        best[net_id] = state["best_speed"]
    return best


def evaluate(link, state, now=None, net_id=None):
    """Compare a reading with the previous one. Returns (metrics dict, events [(title, detail, severity)], new_state)."""
    now = now or time.time()
    prev, metrics, evs = state.get("prev"), {}, []
    if prev and prev.get("net") != net_id:
        prev = None                       # different location since last run: no deltas, no "speed changed" events
    bests = best_speeds(state, net_id)
    best = max(bests.get(net_id, 0), link["speed"] or 0)
    bests[net_id] = best
    if link["speed"]:
        metrics["link_speed_mbps"] = link["speed"]
        metrics["link_downgraded"] = 1 if link["speed"] < best else 0
    if link["duplex"] in ("full", "half"):
        metrics["link_duplex_full"] = 1 if link["duplex"] == "full" else 0
    if prev:
        c, p = link["counters"], prev["counters"]
        metrics["link_errors_delta"] = sum(delta(c[k], p.get(k, 0)) for k in ERROR_COUNTERS)
        metrics["link_drops_delta"] = sum(delta(c[k], p.get(k, 0)) for k in DROP_COUNTERS)
        metrics["link_carrier_changes_delta"] = delta(link["carrier_changes"], prev["carrier_changes"])
        resent = tcp_retransmit_percent(link.get("tcp"), prev.get("tcp"))
        if resent is not None:
            metrics["tcp_retransmit_percent"] = resent
        if link["speed"] and prev.get("speed") and link["speed"] != prev["speed"]:
            sev = "warning" if link["speed"] < prev["speed"] else "info"
            evs.append(("Ethernet speed changed", f"Link went from {prev['speed']} to {link['speed']} Mbps.", sev))
        if link["duplex"] == "half" and prev.get("duplex") == "full":
            evs.append(("Ethernet is half duplex", "The link fell back to half duplex, usually a failing cable or port.", "warning"))
        if metrics["link_carrier_changes_delta"] > 0:
            evs.append(("Ethernet link flapped", f"The link went up/down {metrics['link_carrier_changes_delta']} time(s) since the last check.", "warning"))
    new = {"prev": {"speed": link["speed"], "duplex": link["duplex"], "carrier_changes": link["carrier_changes"],
                    "counters": link["counters"], "tcp": link.get("tcp"), "time": now, "net": net_id}, "best": bests}
    return metrics, evs, new


def best_speed(net_id):
    try:
        with open(STATE) as f:
            return best_speeds(json.load(f), net_id).get(net_id)
    except (OSError, ValueError):
        return None


def detail_text():
    """Sentence for the link-downgrade alert."""
    try:
        with open(STATE) as f:
            st = json.load(f)
        cur, best = st["prev"]["speed"], best_speeds(st, get_network_id()).get(get_network_id())
        if cur and cur < best:
            return f"The link is running at {cur} Mbps but has run at {best} Mbps before. Reseat or replace the Ethernet cable and try another switch port."
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return ""


def main():
    config.setup_logging("link_health")
    iface = config.NET_IFACE
    link = read_link(iface)
    if link is None:
        print(f"Interface {iface} not found.")
        return
    link["tcp"] = read_tcp()
    try:
        with open(STATE) as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    metrics, evs, new = evaluate(link, state, net_id=get_network_id())
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(new, f)
    os.replace(tmp, STATE)
    for title, detail, sev in evs:
        events.record("link", title, detail, sev)
    if metrics:
        base = f"host={config.HOSTNAME},network_id={get_network_id()},iface={iface}"
        try:
            requests.post(influx_url, data="\n".join(f"{k},{base} value={v}" for k, v in metrics.items()), timeout=5)
        except Exception as e:
            logging.error("Failed to write link metrics: %s", e)
    print(iface, {"carrier": link["carrier"], "speed": link["speed"], "duplex": link["duplex"]}, metrics)


if __name__ == "__main__":
    main()
