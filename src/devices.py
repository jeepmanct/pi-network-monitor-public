#!/usr/bin/env python3
"""Device registry for LAN discovery: who is on this network, what they are
called, and whether you've approved them. Shared by device_scan.py (writes
scan results) and monitor_api.py (rename / approve / forget).

Stored in data/devices.json, grouped by network_id so moving the Pi between
networks keeps each network's device list separate. File access is guarded
by an flock so the scanner and the API can't corrupt each other's writes.
"""
import fcntl
import json
import os
import time
from contextlib import contextmanager

import config

DEVICES_FILE = str(config.DATA_DIR / "devices.json")
LOCK_FILE = DEVICES_FILE + ".lock"
OFFLINE_AFTER_MISSES = 2     # consecutive missed scans before a device counts as offline
OUI_FILES = ("/usr/share/ieee-data/oui.txt", "/var/lib/ieee-data/oui.txt")

_oui_cache = None


@contextmanager
def _locked():
    with open(LOCK_FILE, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _load():
    try:
        with open(DEVICES_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"networks": {}}


def _save(data):
    tmp = DEVICES_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2, sort_keys=True)
    os.replace(tmp, DEVICES_FILE)


def normalize_mac(mac):
    mac = (mac or "").strip().lower().replace("-", ":")
    parts = mac.split(":")
    if len(parts) != 6 or not all(len(p) in (1, 2) and all(c in "0123456789abcdef" for c in p) for p in parts):
        raise ValueError(f"not a MAC address: {mac!r}")
    return ":".join(p.zfill(2) for p in parts)


def is_randomized(mac):
    """Locally-administered bit set -> a private/randomized address (modern
    phones use a different one per Wi-Fi network), so no vendor lookup applies."""
    return bool(int(mac.split(":")[0], 16) & 0b10)


def _load_oui():
    global _oui_cache
    if _oui_cache is not None:
        return _oui_cache
    table = {}
    for path in OUI_FILES:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    if "(hex)" in line:
                        prefix, _, vendor = line.partition("(hex)")
                        table[prefix.strip().replace("-", ":").lower()] = vendor.strip()
            break
        except OSError:
            continue
    _oui_cache = table
    return table


def vendor_for(mac):
    if is_randomized(mac):
        return "Private (randomized) address"
    return _load_oui().get(mac[:8], "")


def merge_scan(network_id, found, now=None):
    """Fold one scan into the registry.

    `found` maps MAC -> {"ip", "hostname"(optional), "is_self", "is_gateway"}
    for every device seen this scan. Returns (events, summary):
      events  - [{"type": "new_device"|"device_offline"|"device_online", "device": {...}}]
      summary - counts for metrics
    The first scan on a network adopts everything it sees as already known, so
    you aren't alerted about your whole house on day one.
    """
    now = now or time.time()
    events = []
    with _locked():
        data = _load()
        net = data["networks"].setdefault(network_id, {"baseline_done": False, "devices": {}})
        devices = net["devices"]
        first_scan = not net["baseline_done"]

        for mac, info in found.items():
            dev = devices.get(mac)
            if dev is None:
                dev = devices[mac] = {
                    "mac": mac, "name": None, "known": first_scan or bool(info.get("is_self")),
                    "first_seen": now, "online": False, "misses": 0, "vendor": vendor_for(mac),
                    "randomized": is_randomized(mac),
                }
                if not dev["known"]:
                    events.append({"type": "new_device", "device": dev})
            was_online = dev.get("online", False)
            dev.update(ip=info["ip"], last_seen=now, online=True, misses=0,
                       is_self=bool(info.get("is_self")), is_gateway=bool(info.get("is_gateway")))
            if info.get("hostname"):
                dev["hostname"] = info["hostname"]
            if not dev.get("vendor"):
                dev["vendor"] = vendor_for(mac)
            if not was_online and not first_scan and dev["known"]:
                events.append({"type": "device_online", "device": dev})

        for mac, dev in devices.items():
            if mac in found:
                continue
            dev["misses"] = dev.get("misses", 0) + 1
            if dev.get("online") and dev["misses"] >= OFFLINE_AFTER_MISSES:
                dev["online"] = False
                events.append({"type": "device_offline", "device": dev})

        net["baseline_done"] = True
        _save(data)

        online = [d for d in devices.values() if d.get("online")]
        summary = {
            "devices_online": len(online),
            "devices_unknown": sum(1 for d in online if not d.get("known")),
            "devices_total": len(devices),
        }
    return events, summary


def list_devices(network_id):
    with _locked():
        net = _load()["networks"].get(network_id, {"devices": {}})
    out = list(net["devices"].values())
    out.sort(key=lambda d: (not d.get("online"), tuple(int(p) for p in (d.get("ip") or "0.0.0.0").split("."))))
    return out


def update_device(network_id, mac, name=None, known=None, watch=None):
    mac = normalize_mac(mac)
    with _locked():
        data = _load()
        dev = data["networks"].get(network_id, {}).get("devices", {}).get(mac)
        if dev is None:
            raise KeyError(mac)
        if name is not None:
            dev["name"] = name.strip()[:60] or None
        if known is not None:
            dev["known"] = bool(known)
        if watch is not None:
            dev["watch"] = _clean_watch(watch, dev.get("watch"))
            if dev["watch"]["enabled"]:
                dev["known"] = True      # watching a device implies you recognise it
        _save(data)
        return dict(dev)


def _clean_watch(watch, previous=None):
    """Validate a watch setting: {"enabled": bool, "grace_min": 1-1440, "severity": info|warning|critical}."""
    cur = dict({"enabled": False, "grace_min": 10, "severity": "warning"}, **(previous or {}))
    if "enabled" in watch:
        cur["enabled"] = bool(watch["enabled"])
    if "grace_min" in watch:
        g = int(watch["grace_min"])
        if not 1 <= g <= 1440:
            raise ValueError("grace_min must be between 1 and 1440 minutes")
        cur["grace_min"] = g
    if "severity" in watch:
        if watch["severity"] not in ("info", "warning", "critical"):
            raise ValueError("severity must be info, warning or critical")
        cur["severity"] = watch["severity"]
    return cur


def forget_device(network_id, mac):
    mac = normalize_mac(mac)
    with _locked():
        data = _load()
        removed = data["networks"].get(network_id, {}).get("devices", {}).pop(mac, None)
        _save(data)
    if removed is None:
        raise KeyError(mac)


def display_name(dev):
    return dev.get("name") or dev.get("hostname") or dev.get("vendor") or dev["mac"]
