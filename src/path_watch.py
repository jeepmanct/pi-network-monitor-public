#!/usr/bin/env python3
"""Notice when the provider changes something on the path: where packet loss most often begins moves to another hop, or that
hop becomes a different router. Run hourly from path_monitor. A change must show on two checks in a row before it is reported,
and each change is reported once: as an event (it appears among the route changes in reports) and through the alert channels.

State in data/path_watch.json: {"key": {"ttl", "ip"}, "candidate": {...}, "checked": epoch}.
"""
import json
import logging
import os
import time
from collections import Counter

import config
import drop_probe
import hop_loss

WINDOW_S = 86400        # the drop bursts looked at
EVERY_S = 3600          # how often the check runs
MIN_STARTS = 10         # bursts in which loss began at some hop: fewer says nothing


def _file():
    return config.DATA_DIR / "path_watch.json"


def _load():
    try:
        with open(_file()) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save(state):
    tmp = f"{_file()}.tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, _file())


def key_hop(probes, silent=frozenset()):
    """{"ttl", "ip", "began", "bursts"} for the hop where loss most often began in these bursts, or None if too few did."""
    starts = Counter()
    for p in probes:
        where, hop = hop_loss.first_loss(hop_loss.mark_silent(p, silent))
        if where == "hop":
            starts[(hop["ttl"], hop["ip"])] += 1
    if sum(starts.values()) < MIN_STARTS:
        return None
    by_ttl = Counter()
    for (ttl, _), n in starts.items():
        by_ttl[ttl] += n
    ttl, began = by_ttl.most_common(1)[0]
    ip = max(((i, n) for (t, i), n in starts.items() if t == ttl), key=lambda x: x[1])[0]
    return {"ttl": ttl, "ip": ip, "began": began, "bursts": len(probes)}


def describe(old, new):
    if old["ttl"] != new["ttl"]:
        return (f"Packet loss now most often begins at hop {new['ttl']} ({new['ip']}), not hop {old['ttl']} ({old['ip']}): "
                f"in {new['began']} of {new['bursts']} drop bursts over the last 24 hours. The provider may have changed something on the path.")
    return (f"Hop {new['ttl']}, where packet loss most often begins, is now a different router: {new['ip']} (was {old['ip']}). "
            f"Loss began there in {new['began']} of {new['bursts']} drop bursts over the last 24 hours.")


def check(now=None, net_id=None, state=None, probes=None, notify=None, record=None):
    """Run the check if it is due. Returns the change text when one was reported, else None."""
    now = now or time.time()
    state = _load() if state is None else state
    if now - state.get("checked", 0) < EVERY_S - 60:
        return None
    state["checked"] = now
    if probes is None:
        from network_id import get_network_id
        probes = [p for p in drop_probe.load(net_id or get_network_id(), now - WINDOW_S)]
    silent = hop_loss.silent_hops(hop_loss.load_log() + list(probes))
    new = key_hop(probes, silent)
    old = state.get("key")
    text = None
    if new is None:
        state.pop("candidate", None)
    elif old is None:
        state["key"] = {"ttl": new["ttl"], "ip": new["ip"]}
    elif (old["ttl"], old["ip"]) == (new["ttl"], new["ip"]):
        state.pop("candidate", None)
    else:
        cand = state.get("candidate")
        if cand and (cand["ttl"], cand["ip"]) == (new["ttl"], new["ip"]):
            text = describe(old, new)
            state["key"] = {"ttl": new["ttl"], "ip": new["ip"]}
            state.pop("candidate", None)
        else:
            state["candidate"] = {"ttl": new["ttl"], "ip": new["ip"]}
    _save(state)
    if text:
        (record or _record)(text)
        (notify or _notify)(text)
    return text


def _record(text):
    import events
    events.record("path_change", "Where loss begins changed", text, "warning")


def _notify(text):
    try:
        import alerts
        for channel, error in alerts.deliver("Where loss begins changed", text, "warning"):
            if error:
                logging.warning("path watch: %s alert failed: %s", channel, error)
    except Exception as e:
        logging.warning("path watch: alert not sent: %s", e)
