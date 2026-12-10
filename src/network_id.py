#!/usr/bin/env python3
"""Detects which physical network this Pi is currently plugged into, so
collectors can tag every metric with it. Identity is derived from the
default gateway's MAC address (via ARP) rather than its IP, since two
different routers can easily reuse the same 192.168.1.1-style address -
the MAC is what actually distinguishes "which router am I on" when moving
this Pi between networks.
"""
import hashlib
import json
import os
import re
import subprocess
import time
import config

CACHE_TTL = 300  # seconds; gateway doesn't change mid-session, avoid an ARP round-trip on every collector run
REGISTRY_FILE = config.NETWORK_REGISTRY_FILE  # network_id -> {label, first_seen}, shared across root/pi collectors


def _cache_file():
    # Per-uid, since some collectors run as root and some as pi - a shared
    # file would otherwise hit permission errors when one user can't write
    # over a file the other user created first.
    return config.state_file(f"network_id_cache_{os.getuid()}.json")


def _default_gateway():
    try:
        out = subprocess.check_output(
            "ip route | grep default | awk '{print $3}'", shell=True, stderr=subprocess.DEVNULL
        ).decode().strip()
        return out or None
    except Exception:
        return None


def _gateway_mac(gw):
    try:
        # Make sure there's a live ARP entry before reading it.
        subprocess.run(["ping", "-c", "1", "-W", "1", gw], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        neigh = subprocess.check_output(["ip", "neigh", "show", gw], stderr=subprocess.DEVNULL).decode()
        m = re.search(r"lladdr\s+([0-9a-fA-F:]{17})", neigh)
        return m.group(1).lower() if m else None
    except Exception:
        return None


def _compute_network_id():
    gw = _default_gateway()
    mac = _gateway_mac(gw) if gw else None
    if not mac:
        return "unknown"
    return "net-" + hashlib.sha256(mac.encode()).hexdigest()[:8]


STICKY_SECONDS = 6 * 3600      # how long a lost gateway keeps the previous identity (see _sticky)


def _boot_time():
    try:
        import psutil
        return int(psutil.boot_time())
    except Exception:
        return 0


def _sticky(last_good, now):
    """When the gateway can't be identified right now (cable unplugged, router rebooting,
    the Pi booted before the router answered), keep the last known network instead of
    tagging data 'unknown' - otherwise an outage would be filed under no location at all.
    Only trusted if the Pi hasn't rebooted since (a reboot may mean it was carried elsewhere)
    and the identity was confirmed recently."""
    if not last_good:
        return None
    if last_good.get("boot") != _boot_time():
        return None
    if now - last_good.get("at", 0) > STICKY_SECONDS:
        return None
    return last_good.get("network_id")


def get_network_id():
    """Short, stable id (e.g. 'net-a1b2c3d4') identifying the current network.
    Deterministic from the gateway MAC, so the same physical network always
    maps back to the same id even across reboots or process restarts."""
    cache_file = _cache_file()
    try:
        with open(cache_file) as f:
            cache = json.load(f)
        # The cache lives on disk and a Pi has no battery clock: right after boot the clock still shows the
        # time it was shut down, so an answer from the previous location can look fresh. A reboot voids it.
        if time.time() - cache.get("checked_at", 0) < CACHE_TTL and abs(cache.get("boot", -1) - _boot_time()) <= 60:
            return cache["network_id"]
    except Exception:
        pass

    net_id = _compute_network_id()
    good_file = config.state_file("network_last_good.json")
    now = time.time()
    if net_id == "unknown":
        try:
            with open(good_file) as f:
                net_id = _sticky(json.load(f), now) or "unknown"
        except (OSError, ValueError):
            pass
    else:
        try:
            with open(good_file, "w") as f:
                json.dump({"network_id": net_id, "at": now, "boot": _boot_time()}, f)
        except OSError:
            pass
    _register_if_new(net_id)

    try:
        with open(cache_file, "w") as f:
            json.dump({"network_id": net_id, "checked_at": time.time(), "boot": _boot_time()}, f)
    except Exception:
        pass

    return net_id


def _load_registry():
    try:
        with open(REGISTRY_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_registry(registry):
    tmp = REGISTRY_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(registry, f, indent=2)
    os.replace(tmp, REGISTRY_FILE)
    try:
        os.chmod(REGISTRY_FILE, 0o666)
    except PermissionError:
        pass  # owned by a different user (root vs pi collectors); fine to leave existing perms


def _register_if_new(net_id):
    if net_id == "unknown":
        return
    registry = _load_registry()
    if net_id not in registry:
        registry[net_id] = {"label": None, "first_seen": time.time()}
        _save_registry(registry)


def get_label(net_id):
    """Friendly label for a network id, falling back to the raw id if it was never renamed."""
    registry = _load_registry()
    return registry.get(net_id, {}).get("label") or net_id


def set_label(net_id, label):
    registry = _load_registry()
    entry = registry.setdefault(net_id, {"label": None, "first_seen": time.time()})
    entry["label"] = label.strip() or None
    _save_registry(registry)


def list_networks():
    """All known networks (ever seen), sorted oldest-first."""
    registry = _load_registry()
    return [
        {"id": nid, "label": info.get("label"), "first_seen": info.get("first_seen"), "same_location_as": info.get("same_location_as")}
        for nid, info in sorted(registry.items(), key=lambda kv: kv[1].get("first_seen", 0))
    ]


# --- same place, different router -------------------------------------------------------------------------------------------
# A new router has a new gateway MAC, so it gets a new network id even though the Pi has not moved. Linking the two ids marks them
# as one PLACE for read-only views (graphs, Timeline). It never merges data: every point and event keeps its own network_id, and
# everything built from that data as evidence (outage summary, SLA, reports, the evidence PDF) still uses one router at a time.
_ID_RE = re.compile(r"^net-[0-9a-f]{8}$")


def _root(registry, net_id):
    seen = set()
    while net_id in registry and registry[net_id].get("same_location_as") and net_id not in seen:
        seen.add(net_id)
        net_id = registry[net_id]["same_location_as"]
    return net_id


def same_location_ids(net_id):
    """Every network id that is the same place as net_id (itself included), in a stable order."""
    registry = _load_registry()
    root = _root(registry, net_id)
    group = {n for n in registry if _root(registry, n) == root}
    group.add(net_id)
    return sorted(group)


def as_ids(net_id):
    """One network id, or several that are one place, as a list."""
    return [net_id] if isinstance(net_id, str) else list(net_id)


def influx_scope(net_id):
    """InfluxDB condition for readings of these network ids; untagged ones count for any."""
    return "(" + " OR ".join(f"network_id = '{n}'" for n in [*as_ids(net_id), ""]) + ")"


def set_same_location(net_id, other_id):
    """Say net_id and other_id are one place (a router swap). Both must already be known networks."""
    registry = _load_registry()
    for n in (net_id, other_id):
        if not _ID_RE.match(n or "") or n not in registry:
            raise ValueError(f"unknown network {n!r}")
    root = _root(registry, other_id)
    if root == net_id or _root(registry, net_id) == root:
        return same_location_ids(net_id)
    registry[net_id]["same_location_as"] = root
    _save_registry(registry)
    return same_location_ids(net_id)


def clear_same_location(net_id):
    """Undo set_same_location for net_id."""
    registry = _load_registry()
    if net_id in registry and registry[net_id].pop("same_location_as", None) is not None:
        _save_registry(registry)


if __name__ == "__main__":
    print(get_network_id())
