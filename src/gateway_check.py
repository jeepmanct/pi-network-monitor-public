#!/usr/bin/env python3
"""Cross-check the route scan against direct pings before the gateway (the router or modem, hop 1) is blamed for loss.

The route scan (path_monitor) learns each hop from "time exceeded" replies, which many devices send only some of the time:
a cable modem can skip 4 in 10 of them while answering every ping sent to it. Whenever there is also loss further along, that
looks like "loss begins at hop 1". So the gateway is blamed only if a direct ping to it, from the same few minutes, lost
packets too: the pings sent alongside the scan, the drop bursts (drop_probes.json) or the scheduled hop runs (hop_log.json).

Everything here only changes what is shown. Stored records are never rewritten.
"""
import ipaddress
import json
import re

import config
import netsetup
from network_id import as_ids

BEFORE_S = 150            # a scan takes up to two minutes: direct pings from this long before its end ...
AFTER_S = 60              # ... to this long after it belong to the same window
ALERT_BEFORE_S = 660      # an alert can quote a scan up to one scan interval older than itself
BLAME_RE = re.compile(r"Loss begins at hop \d+ \((\d+\.\d+\.\d+\.\d+)[^)]*\), your (?:router|modem|modem/router): about \d+% of probes are lost there "
                      r"and at every hop after it\.")
RUN_ON_RE = re.compile(r"(stopped answering|be measured|further upstream|compare with) (?=Confirmed|A real)")


def direct_losses(gateway, start, end, net_id=None):
    """Loss percentages of every recorded direct ping run to `gateway` between start and end (epoch seconds)."""
    out = []
    for name in ("drop_probes.json", "hop_log.json"):
        try:
            with open(config.DATA_DIR / name) as f:
                log = json.load(f)
        except (OSError, ValueError):
            continue
        for r in log:
            g = r.get("gateway") or {}
            if (start <= r.get("t", 0) <= end and g.get("ip") == gateway and g.get("loss") is not None
                    and (net_id is None or r.get("network_id") in (None, *as_ids(net_id)))):
                out.append(g["loss"])
    return out


def gateway_hop(snap):
    """The route scan's entry for the Pi's gateway, or None."""
    for h in snap.get("hops", []):
        ip = h.get("ip")
        if ip and (ip == snap.get("gateway") or h.get("ttl") == 1 and ipaddress.ip_address(ip).is_private):
            return h
    return None


def review(snap):
    """A copy of a route snapshot with the gateway cross-checked. If the gateway shows loss that no direct ping from the same
    window shows, its hop gets "unconfirmed", and if it was the culprit the next hop that fits takes its place
    (None if there is none) and "gateway_cleared" is set."""
    snap = dict(snap, hops=[dict(h) for h in snap.get("hops", [])])
    gw = gateway_hop(snap)
    if not gw or not gw.get("loss"):
        return snap
    t = snap.get("time", 0)
    losses = direct_losses(gw["ip"], t - BEFORE_S, t + AFTER_S, snap.get("network_id"))
    ping = snap.get("gateway_ping")
    if ping:
        losses.append(ping["loss"])
    if any(x > 0 for x in losses):
        return snap
    gw["unconfirmed"] = True
    culprit = snap.get("culprit")
    if culprit and culprit.get("ttl") == gw["ttl"]:
        from path_monitor import find_culprit
        beyond = [h for h in snap["hops"] if h["ttl"] > gw["ttl"]]
        snap["culprit"] = find_culprit(beyond, snap.get("target"))[0]
        snap["gateway_cleared"] = True
    return snap


def display_text(event):
    """A stored event's or alert's wording as it should be shown now: an unproven "loss begins at your router/modem" is
    replaced, and the gateway is named for how the network was wired at the time."""
    text = event.get("detail", event.get("text", "")) or ""
    t = event.get("t", event.get("time", 0))
    m = BLAME_RE.search(text)
    if m and not any(x > 0 for x in direct_losses(m[1], t - ALERT_BEFORE_S, t + AFTER_S, event.get("network_id"))):
        text = text.replace(m[0], f"Where the loss began could not be pinned down: the route scan marked {m[1]}, but no direct "
                                  "ping on record from that time shows it losing packets.")
    if event.get("kind") == "blip":
        return blip_wording(text, t, event.get("network_id"))
    return netsetup.rephrase(text, netsetup.words(event.get("network_id"), t))


def blip_wording(text, t, net_id=None):
    """The sentence stored with a short drop, naming the gateway as it was."""
    return netsetup.rephrase(RUN_ON_RE.sub(r"\1. ", text), netsetup.words(net_id, t))
