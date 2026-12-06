#!/usr/bin/env python3
"""Device watch list: get alerted when a specific device stops answering.

Mark a device as watched on the Devices page (e.g. the Radio, the repeater,
the NAS) with a grace period in minutes. alerts.py calls checks() every minute:
each watched device is probed, and the number of minutes since it last answered
is compared with its grace period using the same firing / reminder / resolved
state machine as the other alerts.

A device counts as reachable if it answers a ping, or if the kernel's neighbour
table shows a fresh ARP entry for its MAC address (catches devices that ignore
ICMP, and devices whose IP just changed).
"""
import json
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

import config
import devices

STATE_FILE = config.state_file("device_watch.json")
FRESH = ("REACHABLE", "DELAY", "PROBE")


def _read():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _write(data):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, STATE_FILE)


def neighbours():
    """{mac: state} from the kernel's ARP table."""
    try:
        out = subprocess.check_output(["ip", "-4", "neigh", "show", "dev", config.NET_IFACE], text=True)
    except Exception:
        return {}
    table = {}
    for line in out.splitlines():
        m = re.search(r"lladdr\s+([0-9a-f:]{17})\s+(\w+)", line)
        if m:
            table[m.group(1).lower()] = m.group(2)
    return table


def ping_ok(ip):
    try:
        return subprocess.run(["ping", "-c", "1", "-W", "1", ip], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=4).returncode == 0
    except Exception:
        return False


def probe(mac, ip, ping=ping_ok, neigh=neighbours):
    if ip and ping(ip):
        return True
    return neigh().get(mac) in FRESH


def watched(network_id):
    return [d for d in devices.list_devices(network_id) if (d.get("watch") or {}).get("enabled")]


def label(dev):
    return devices.display_name(dev).replace("{", "(").replace("}", ")")


def rule_for(dev):
    w, name = dev["watch"], label(dev)
    return {"id": "watch:" + dev["mac"], "name": f"{name} offline", "severity": w.get("severity", "warning"), "enabled": True,
            "op": ">", "unit": "min", "confirm": 1, "watch": True, "mac": dev["mac"],
            "text": f"{name} has been unreachable for {{value}} (alert after {{threshold}}).",
            "resolved_text": f"{name} is back online."}


def checks(network_id, now=None, probe_fn=probe):
    """[(rule, minutes_unreachable, grace_minutes)] for every watched device, after probing them."""
    now = now or time.time()
    devs = watched(network_id)
    state = _read()
    with ThreadPoolExecutor(max_workers=max(1, min(16, len(devs)))) as pool:
        ok = list(pool.map(lambda d: probe_fn(d["mac"], d.get("ip")), devs))
    out = []
    for dev, reachable in zip(devs, ok):
        st = state.setdefault(dev["mac"], {})
        if reachable or "last_ok" not in st:
            # a new watch starts its clock now, so enabling one never fires instantly
            st["last_ok"] = now
        out.append((rule_for(dev), round((now - st["last_ok"]) / 60, 1), dev["watch"].get("grace_min", 10)))
    keep = {d["mac"] for d in devs}
    _write({m: v for m, v in state.items() if m in keep})
    return out
