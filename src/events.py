#!/usr/bin/env python3
"""Event log: one chronological record of everything notable that happens -
outages, alerts, new devices, public-IP and route changes, link problems,
reboots, Wi-Fi channel moves, backup failures, snoozes.

Events are kept in data/events.json (for the Timeline page) and also written to
InfluxDB as measurement `events`, so they can be queried beside the readings.

    events.py record <kind> "<title>" ["<detail>"] [severity]
"""
import fcntl
import json
import os
import sys
import time
from contextlib import contextmanager

import requests

import config

FILE = config.DATA_DIR / "events.json"
MAX_EVENTS = 3000
SEVERITIES = ("info", "warning", "critical")


@contextmanager
def _locked():
    with open(f"{FILE}.lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _load():
    try:
        with open(FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def _escape_tag(v):
    return str(v).replace(" ", "\\ ").replace(",", "\\,").replace("=", "\\=")


def _escape_field(v):
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def record(kind, title, detail="", severity="info", ts=None, key=None, influx=True, network_id=None):
    """Add an event. `key` makes it idempotent (a second event with the same key is ignored).
    Never raises: event logging must not break the code that calls it."""
    try:
        ts = ts or time.time()
        severity = severity if severity in SEVERITIES else "info"
        if network_id is None:
            try:
                from network_id import get_network_id
                network_id = get_network_id()
            except Exception:
                network_id = "unknown"
        entry = {"t": ts, "kind": kind, "title": title, "detail": detail, "severity": severity, "network_id": network_id}
        if key:
            entry["key"] = key
        with _locked():
            events = _load()
            if key and any(e.get("key") == key for e in events[-300:]):
                return None
            events.append(entry)
            tmp = f"{FILE}.tmp"
            with open(tmp, "w") as f:
                json.dump(events[-MAX_EVENTS:], f)
            os.replace(tmp, FILE)
        if influx:
            nid = network_id
            line = (f'events,kind={_escape_tag(kind)},severity={severity},network_id={_escape_tag(nid)},host={_escape_tag(config.HOSTNAME)} '
                    f'title="{_escape_field(title)}",text="{_escape_field(detail)}" {int(ts * 1e9)}')
            requests.post(config.INFLUX_WRITE_URL, data=line, timeout=3)
        return entry
    except Exception:
        return None


def list_events(days=7, kinds=None, limit=1000, network_id=None):
    """Newest first. With `network_id`, only that location's events (older untagged events count for any);
    network-change events always show, since they mark the boundary between locations."""
    cutoff = time.time() - days * 86400
    wanted = None if network_id is None else {network_id} if isinstance(network_id, str) else set(network_id)   # one id, or the ids of one place
    out = [e for e in _load() if e["t"] >= cutoff and (not kinds or e["kind"] in kinds)
           and (wanted is None or e.get("network_id") in wanted or e.get("network_id") is None or e["kind"] == "network_change")]
    out.sort(key=lambda e: e["t"], reverse=True)
    import gateway_check                    # shown wording only: the stored file is not changed
    return [dict(e, detail=gateway_check.display_text(e)) for e in out[:limit]]


if __name__ == "__main__":
    if len(sys.argv) >= 4 and sys.argv[1] == "record":
        record(sys.argv[2], sys.argv[3], sys.argv[4] if len(sys.argv) > 4 else "",
               sys.argv[5] if len(sys.argv) > 5 else "info")
    else:
        print(__doc__)
