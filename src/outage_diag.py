#!/usr/bin/env python3
"""Outage diagnosis: when a connectivity check fails, work out WHERE it broke.

Layers checked, in order: this Pi's own link -> your router -> the wider
internet. While an outage lasts, netcheck.py calls diagnose() on every failed
check; when the connection returns, finish() turns those checks into a single
record (data/outage_log.json) with a most-likely cause and a plain sentence:

  no_link   this Pi has no link/address/route (cable, switch, Wi-Fi, DHCP)
  router    the router stopped answering (off, rebooting, cable to it)
  provider  router answers but nothing beyond it does -> modem / line / provider
  route     other internet addresses still answered; only the ping target failed

An outage first seen as no_link becomes "router" when the router plugged into the same gateway logged its own link
going down during it, while this Pi is plugged into the gateway too: both cables lost the gateway at once, so the gateway was off or restarting, not this Pi's cable.

The sentence is used in alert messages, the outage report and the evidence PDF.
`python3 outage_diag.py` runs a diagnosis right now.
"""
import bisect
import json
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import config
import netsetup
from network_id import as_ids, get_network_id

LOG_FILE = config.DATA_DIR / "outage_log.json"
CURRENT = config.state_file("outage_diag.json")
LOG_MAX = 500
CHECK_EVERY_S = 60                 # the connection check runs this often, so trouble may start this long before an outage is noticed
BACKUP_IFACE = config.get("BACKUP_IFACE", "")          # optional second connection (e.g. a phone hotspot on usb0) to test during outages
PUBLIC_TARGETS = list(dict.fromkeys([config.PING_TARGET, "1.1.1.1", "9.9.9.9", "8.8.8.8"]))

LABELS = {"no_link": "Pi's own link", "router": "Your router / LAN", "provider": "Provider connection",
          "route": "One route only", "brief": "Brief break", "unknown": "Not diagnosed"}


def labels(w=netsetup.UNSET):
    """LABELS with the "router" cause (the gateway stopped answering) named for the network's setup."""
    return dict(LABELS, router={None: "Your router / LAN", "router": "Your router / LAN", "mixed": "Your router or modem",
                                "modem": "Your modem", "combined": "Your modem/router"}[w.setup])


# lower number = closer to the user; used only to break ties between causes
ORDER = {"no_link": 0, "router": 1, "provider": 2, "route": 3, "brief": 4, "unknown": 5}


# ------------------------------------------------------------------ probes
def ping_ok(ip, timeout=1):
    try:
        return subprocess.run(["ping", "-c", "1", "-W", str(timeout), ip],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout + 2).returncode == 0
    except Exception:
        return False


def backup_ping(iface, ip, timeout=2):
    try:
        return subprocess.run(["ping", "-I", iface, "-c", "1", "-W", str(timeout), ip],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout + 3).returncode == 0
    except Exception:
        return False


def default_gateway():
    try:
        out = subprocess.check_output(["ip", "route", "show", "default"], text=True)
        m = re.search(r"default via (\S+)", out)
        return m.group(1) if m else None
    except Exception:
        return None


def has_carrier(iface=None):
    """True/False for a wired link; None if the kernel doesn't say (e.g. Wi-Fi down)."""
    try:
        with open(f"/sys/class/net/{iface or config.NET_IFACE}/carrier") as f:
            return f.read().strip() == "1"
    except OSError:
        return None


# --------------------------------------------------------------- diagnosis
def diagnose(ping=ping_ok, gateway=default_gateway, carrier=has_carrier, targets=None, backup=backup_ping, backup_iface=None):
    """One snapshot. Returns {"cause": key|None, "gateway": ip|None, "reachable": [ips], "failed": [ips], "carrier": bool|None}.
    cause None means the main target answered (nothing wrong right now)."""
    targets = targets or PUBLIC_TARGETS
    gw = gateway()
    snap = {"gateway": gw, "carrier": carrier(), "reachable": [], "failed": [], "cause": None}
    if snap["carrier"] is False or not gw:
        snap["cause"] = "no_link"
        return snap
    with ThreadPoolExecutor(max_workers=len(targets) + 1) as pool:
        gw_future = pool.submit(ping, gw)
        results = dict(zip(targets, pool.map(ping, targets)))
        gw_ok = gw_future.result()
    snap["reachable"] = [t for t, ok in results.items() if ok]
    snap["failed"] = [t for t, ok in results.items() if not ok]
    snap["gateway_ok"] = gw_ok
    main = targets[0]
    if results[main]:
        snap["cause"] = None
    elif not gw_ok:
        snap["cause"] = "router"
    elif not snap["reachable"]:
        snap["cause"] = "provider"
    else:
        snap["cause"] = "route"
    iface = BACKUP_IFACE if backup_iface is None else backup_iface
    if snap["cause"] and iface:                       # does a second connection reach the internet while the main one doesn't?
        snap["backup"] = {"iface": iface, "ok": bool(backup(iface, main))}
    return snap


def router_link_dropped(start, end, network_id=None, events=None):
    """Did the router log its link to the gateway going down between `start` (less one check interval) and `end`?"""
    if events is None:
        try:
            import router_analysis
            events = router_analysis.key_events(days=1, net_id=network_id, now=end + 60)
        except Exception:
            return False                                  # no router log: keep the plain diagnosis
    return any(e.get("type") == "wan" and "link down" in e.get("text", "").lower()
               and start - CHECK_EVERY_S - 60 <= e["t"] <= end + 60 for e in events)


def sentence(cause, snap=None, w=None):
    snap = snap or {}
    base = _sentence(cause, snap, w or netsetup.words())
    if cause == "router" and snap.get("router_link_down"):
        base += " The router plugged into it lost its link at the same moment, so the NetMonitor Tool's own cable was not the cause."
    b = snap.get("backup")
    if b and cause:
        base += (f" A second connection ({b['iface']}) reached the internet at the same time, so the fault is on your main connection."
                 if b.get("ok") else
                 f" The second connection ({b['iface']}) failed too, so the problem may be wider than your provider (or on the Pi itself).")
    return base


def _sentence(cause, snap, w):
    gw = snap.get("gateway") or f"your {w.hop1}"
    beyond = "(modem, line or network)" if w.setup == "router" else "(line or network)"
    return {
        "no_link": "The NetMonitor Tool had no network link or address (cable, switch, Wi-Fi or DHCP), so the fault may be local to the NetMonitor Tool.",
        "router": f"Your {w.hop1} ({gw}) stopped answering, so it was off, restarting or unreachable.",
        "provider": f"Your {w.hop1} ({gw}) stayed reachable but nothing beyond it answered. That points to the provider's connection {beyond}.",
        "brief": "The connection stopped answering and was back before the cause could be checked.",
        "route": f"Other internet addresses still answered ({', '.join(snap.get('reachable', [])) or 'some'}) while {config.PING_TARGET} did not. The connection was mostly up; only the path to that one server failed.",
    }.get(cause, "The cause could not be determined (the outage was too short for a diagnosis).")


def current_outage():
    """{since, cause, checks} for the outage in progress (from its first failed check), or None."""
    try:
        with open(CURRENT) as f:
            checks = json.load(f)["checks"]
    except (OSError, ValueError, KeyError):
        return None
    return {"since": checks[0]["t"], "cause": checks[-1]["cause"], "checks": len(checks)} if checks else None


def current():
    """Diagnosis of the outage in progress, from the failed checks so far: {cause, label, summary} or None."""
    try:
        with open(CURRENT) as f:
            checks = json.load(f)["checks"]
    except (OSError, ValueError, KeyError):
        return None
    if not checks:
        return None
    last = checks[-1]
    return {"cause": last["cause"], "label": labels(netsetup.words()).get(last["cause"]), "summary": sentence(last["cause"], last)}


# --------------------------------------------------------- outage bookkeeping
def _read(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write(path, data):
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def record_check(snap, now=None):
    """Remember one failed check's diagnosis for the outage in progress."""
    cur = _read(CURRENT, {"checks": []})
    cur["checks"].append({"t": now or time.time(), "cause": snap["cause"] or "brief",
                          "gateway": snap.get("gateway"), "reachable": snap.get("reachable", []), "backup": snap.get("backup")})
    _write(CURRENT, cur)


def finish(start_dt, end_dt, duration, network_id=None):
    """Close the outage in progress and append it to the log. Returns the log entry."""
    cur = _read(CURRENT, {"checks": []})
    checks = cur["checks"]
    counts = {}
    for c in checks:
        counts[c["cause"]] = counts.get(c["cause"], 0) + 1
    if counts:
        last_seen = {c["cause"]: c["t"] for c in checks}
        known = [k for k in counts if k != "brief"] or list(counts)     # a check that found it already back says nothing about why
        cause = max(known, key=lambda k: (counts[k], last_seen[k]))
        snap = next(c for c in reversed(checks) if c["cause"] == cause)
    else:
        cause, snap = "unknown", {}
    as_ts = lambda d: d.replace(tzinfo=timezone.utc).timestamp() if d.tzinfo is None else d.timestamp()
    if (cause == "no_link" and netsetup.words(network_id or get_network_id(), as_ts(start_dt)).at_modem
            and router_link_dropped(as_ts(start_dt), as_ts(end_dt), network_id or get_network_id())):
        cause, snap = "router", dict(snap, router_link_down=True)     # both cables lost the gateway: it was off or restarting
    to_iso = lambda d: (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    entry = {"network_id": network_id or get_network_id(), "start": to_iso(start_dt), "end": to_iso(end_dt), "seconds": round(duration),
             "cause": cause, "summary": sentence(cause, snap),
             "phases": [{"cause": k, "checks": v} for k, v in sorted(counts.items(), key=lambda kv: ORDER.get(kv[0], 9))]}
    if snap.get("router_link_down"):
        entry["router_link_down"] = True
    try:
        import weather
        as_ts = lambda d: d.replace(tzinfo=timezone.utc).timestamp() if d.tzinfo is None else d.timestamp()
        for key, moment in (("weather", start_dt), ("weather_end", end_dt)):
            w = weather.reading_near(as_ts(moment), entry["network_id"])
            if w:
                entry[key] = w
    except Exception:
        pass                                    # the weather is a bonus; never lose the outage over it
    try:
        import beyond_modem
        as_ts = lambda d: d.replace(tzinfo=timezone.utc).timestamp() if d.tzinfo is None else d.timestamp()
        verdict = beyond_modem.classify_outage(as_ts(start_dt), as_ts(end_dt), entry["network_id"])
        if verdict in ("beyond", "modem_down"):
            entry["modem"] = verdict                    # did the modem answer throughout? (see beyond_modem.py)
    except Exception:
        pass                                            # a bonus field; never lose the outage over it
    log = _read(LOG_FILE, [])
    log.append(entry)
    _write(LOG_FILE, log[-LOG_MAX:])
    try:
        os.remove(CURRENT)
    except OSError:
        pass
    return entry


def mark_notified(entry, notified):
    """Record whether a message about this outage went out, for the missed-alert measure."""
    log = _read(LOG_FILE, [])
    for e in reversed(log):
        if e.get("start") == entry["start"] and e.get("network_id") == entry["network_id"]:
            e["notified"] = bool(notified)
            _write(LOG_FILE, log)
            return


def load_log(network_id=None):
    """The outage log; with `network_id`, only that location's entries (older untagged entries count for any)."""
    log = _read(LOG_FILE, [])
    return _named([e for e in log if network_id is None or e.get("network_id") in (None, *as_ids(network_id))])


def entry_words(entry):
    """netsetup.words() as of one log entry's outage."""
    try:
        t = datetime.fromisoformat(entry["start"].replace("Z", "+00:00")).timestamp()
    except (KeyError, TypeError, ValueError):
        t = None
    return netsetup.words(entry.get("network_id"), t)


def _named(entries):
    """The same entries with their stored sentences naming the gateway as the network was wired then (the file is not changed)."""
    move, cache, out = netsetup.move_time(), {}, []
    for e in entries:
        key = (e.get("network_id"), bool(move and str(e.get("start", "")) < move.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")))
        if key not in cache:
            cache[key] = entry_words(e)
        out.append(dict(e, summary=netsetup.rephrase(e["summary"], cache[key])) if e.get("summary") else e)
    return out


def offline(entry, blips):
    """How long the connection was really lost around a logged outage, from the once-a-second drop monitor:
    {"offline_seconds", "longest_drop_seconds", "drops"}, counting every drop of the internet target that overlaps the time
    from one check interval before the outage was noticed until it was seen to be over. Unconfirmed drops are left out.
    None when no drop was recorded there (drop monitor off, or history gone), which is not the same as zero."""
    try:
        start, end = (datetime.fromisoformat(entry[k].replace("Z", "+00:00")).timestamp() for k in ("start", "end"))
    except (KeyError, ValueError):
        return None
    found = [b for b in blips
             if b.get("target") == "internet" and b.get("confirmed") is not False
             and b.get("network_id") in (None, entry.get("network_id"))
             and b["t"] < end and b["t"] + b["seconds"] > start - CHECK_EVERY_S]
    if not found:
        return None
    out = {"offline_seconds": sum(b["seconds"] for b in found), "longest_drop_seconds": max(b["seconds"] for b in found), "drops": len(found)}
    if any(b.get("seconds_estimated") for b in found):
        out["estimated"] = True                      # at least one length was corrected after being logged too long
    return out


def near(blips):
    """For callers that measure many outages: returns a function giving just the drops that could overlap an entry, so
    offline() does not read the whole history once per outage. The answer from offline() is the same either way."""
    ordered = sorted(blips, key=lambda b: b["t"])
    times = [b["t"] for b in ordered]
    longest = max((b["seconds"] for b in ordered), default=0)

    def pick(entry):
        try:
            start, end = (datetime.fromisoformat(entry[k].replace("Z", "+00:00")).timestamp() for k in ("start", "end"))
        except (KeyError, ValueError):
            return []
        return ordered[bisect.bisect_left(times, start - CHECK_EVERY_S - longest):bisect.bisect_right(times, end)]
    return pick


def lookup(end_iso,tolerance=300, network_id=None, log=None):
    """The log entry whose end is closest to `end_iso` (UTC, any ISO form), within `tolerance` seconds."""
    def ts(s):
        return datetime.fromisoformat(s.replace("Z", "+00:00").split(".")[0] + "+00:00" if "+" not in s and not s.endswith("Z") else s.replace("Z", "+00:00")).timestamp()
    try:
        target = ts(end_iso)
    except ValueError:
        return None
    best = min(load_log(network_id) if log is None else log, key=lambda e: abs(ts(e["end"]) - target), default=None)
    return best if best and abs(ts(best["end"]) - target) <= tolerance else None


if __name__ == "__main__":
    snap = diagnose()
    print(json.dumps(snap, indent=1))
    print(sentence(snap["cause"], snap) if snap["cause"] else "All good: the ping target answered.")
