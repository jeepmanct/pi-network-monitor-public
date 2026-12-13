#!/usr/bin/env python3
"""Watches the LAN's address table (ARP) for the signs of two classic problems:

  ip_conflict      two devices claiming the same IP address. The address flips
                   between owners (or the old owner is still online elsewhere).
                   Causes flaky connections for both; also what ARP spoofing looks like.
  gateway_mac_flap your router's address keeps changing hardware address: two
                   devices answering for the router, i.e. a rogue DHCP/router or
                   a man-in-the-middle attempt.
  many_ips         one device answering for lots of addresses (a poisoning tool,
                   or a bridge/VM host - check it).

Fed by device_scan.py's neighbour table every few minutes. Pure functions plus a
small JSON state file per location, so it is easy to test.
"""
import json
import os
import time

import config
import netsetup

CONFLICT_FLIPS = 2           # owner changes within CONFLICT_WINDOW that make a conflict
CONFLICT_WINDOW = 30 * 60
OLD_OWNER_STILL_HERE = 10 * 60
GATEWAY_FLIPS, GATEWAY_WINDOW = 2, 3600
MANY_IPS = 8
COOLDOWN = 6 * 3600
FORGET = 7 * 86400


def state_path(net_id):
    return config.state_file(f"arp_watch_{net_id}.json")


def load_state(net_id):
    try:
        with open(state_path(net_id)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(net_id, state):
    tmp = state_path(net_id) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, state_path(net_id))


def analyse(neigh, gateway_ip, state, now=None, names=None):
    """neigh: {ip: mac} of live neighbours. Returns (findings, new_state).
    A finding is {"key", "kind", "severity", "title", "detail"}; findings repeat at most once per COOLDOWN."""
    now = now or time.time()
    names = names or {}
    label = lambda mac: names.get(mac) or mac
    state = {"ip": dict(state.get("ip", {})), "gw": dict(state.get("gw", {})), "alerted": dict(state.get("alerted", {}))}
    findings = []

    def emit(key, kind, severity, title, detail):
        last = state["alerted"].get(key)
        if last is None or now - last >= COOLDOWN:
            state["alerted"][key] = now
            findings.append({"key": key, "kind": kind, "severity": severity, "title": title, "detail": detail})

    present = set(neigh.values())
    for ip, mac in neigh.items():
        prev = state["ip"].get(ip)
        if prev is None:
            state["ip"][ip] = {"mac": mac, "t": now, "flips": []}
            continue
        if prev["mac"] != mac:
            old = prev["mac"]
            flips = [t for t in prev.get("flips", []) if now - t < CONFLICT_WINDOW] + [now]
            old_still_here = old in present and now - prev["t"] < OLD_OWNER_STILL_HERE
            if ip != gateway_ip and (len(flips) >= CONFLICT_FLIPS or old_still_here):
                emit(f"conflict:{ip}", "ip_conflict", "warning", f"Two devices are using {ip}",
                     f"{label(old)} and {label(mac)} both claim {ip}. This causes dropouts for both devices; check for a static address that "
                     f"clashes with DHCP, or an ARP spoofing tool.")
            prev.update(mac=mac, flips=flips)
        prev["t"] = now

    gw_mac = neigh.get(gateway_ip) if gateway_ip else None
    gw = state["gw"]
    w = netsetup.words()
    if gw_mac:
        if gw.get("ip") == gateway_ip and gw.get("mac") not in (None, gw_mac):
            gw["flips"] = [t for t in gw.get("flips", []) if now - t < GATEWAY_WINDOW] + [now]
            if len(gw["flips"]) >= GATEWAY_FLIPS:
                emit("gateway_flap", "gateway_mac_flap", "critical", f"Your {w.gw}'s address keeps changing owner",
                     f"{gateway_ip} switched between hardware addresses {gw['mac']} and {gw_mac} {len(gw['flips'])} times in the last hour. "
                     f"Two devices are answering for your {w.gw}: a second router or rogue DHCP server, or someone intercepting traffic.")
        gw.update(ip=gateway_ip, mac=gw_mac)

    by_mac = {}
    for ip, mac in neigh.items():
        by_mac.setdefault(mac, []).append(ip)
    for mac, ips in by_mac.items():
        if len(ips) >= MANY_IPS and mac != gw_mac:
            emit(f"many:{mac}", "many_ips", "warning", f"{label(mac)} is answering for {len(ips)} addresses",
                 f"One device answers for {len(ips)} IP addresses ({', '.join(sorted(ips)[:6])}...). That is normal for a VM host or bridge, "
                 f"and a sign of ARP poisoning otherwise.")

    state["ip"] = {ip: v for ip, v in state["ip"].items() if now - v["t"] < FORGET}
    state["alerted"] = {k: t for k, t in state["alerted"].items() if now - t < 2 * COOLDOWN}
    return findings, state
