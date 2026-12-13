#!/usr/bin/env python3
"""Talking points for a support call: short, factual statements built from the
monitor's own data for the current location - what you pay for, what you
actually get, how often and how it fails, and what you've already ruled out.
"""

import config
import evidence
import incidents
import netsetup
from network_id import get_network_id


def build(days=30, net_id=None):
    nid = net_id or get_network_id()
    d = evidence.gather(days, nid)
    w = d.get("words") or netsetup.UNSET
    prov, plan = d["provider"], d["plan"]
    out = []
    who = prov.get("name") or (d["isp"].get("org") or "my provider")
    acct = f" Account number {prov['account']}." if prov.get("account") else ""
    out.append(f"I'm calling about my internet service with {who}.{acct} I've been measuring the connection continuously "
               f"with a monitor on my own network for the last {days:g} days.")
    n_out, down = len(d["outages"]), sum(o["seconds"] for o in d["outages"])
    if d["uptime_pct"] is not None:
        line = f"Availability was {d['uptime_pct']:.2f}%"
        if n_out:
            line += f", with {n_out} outage{'s' if n_out != 1 else ''} totalling {down / 60:.0f} minutes (longest {max(o['seconds'] for o in d['outages']) / 60:.0f} minutes)"
            causes = {}
            for o in d["outages"]:
                causes[o["cause"] or "unknown"] = causes.get(o["cause"] or "unknown", 0) + 1
            if causes.get("provider"):
                line += f". In {causes['provider']} of them my {w.hop1} stayed reachable while nothing beyond it answered"
        out.append(line + ".")
    drops = d["drops"]
    if drops["count"]:
        out.append(drops["findings"][0] + (" " + drops["findings"][1] if len(drops["findings"]) > 1 else ""))
    sp = d["down"]
    if sp and plan["down"]:
        out.append(f"I pay for {plan['down']} Mbps. The median measured download is {sp['median']:.0f} Mbps ({100 * sp['median'] / plan['down']:.0f}% of the plan), "
                   f"and {d['below80']}% of {sp['n']} tests were below 80%" + (f", {d['below50']}% below half" if d.get("below50") else "") + ".")
    elif sp:
        out.append(f"The median measured download speed is {sp['median']:.0f} Mbps.")
    findings = [f for f in d["report"]["findings"] if "7-11 PM" in f or "usual" in f]
    out.extend(findings[:2])
    if d["latency"].get("m") is not None and (d["loss"] or 0) > 0.5:
        out.append(f"Average packet loss was {d['loss']:.1f}% with latency averaging {d['latency']['m']:.0f} ms and jitter {d['jitter'] or 0:.0f} ms.")
    seg = drops.get("segment_loss") or {}
    wired = config.NET_IFACE.startswith(("eth", "en"))
    router_ok = seg.get("gateway") is None or seg["gateway"] < 1.0
    blamed = drops["where"].get("gateway", 0) if drops["count"] else 0
    if router_ok and blamed <= 0.2 * max(drops["count"], 1):
        out.append("I've already ruled out my own equipment: my monitor is " + ("wired by Ethernet" if wired else "on Wi-Fi") +
                   ", checks its own cable and power, and pings my " + w.hop1 + " once a second"
                   + (f" (it answers {100 - seg['gateway']:.1f}% of the time)" if seg.get("gateway") is not None else "")
                   + (f", and my {w.hop1} stays reachable when the connection drops." if drops["count"] else "."))
    else:
        out.append("Some packet loss also shows up between my monitor and my " + w.gw + ", so I'm checking my own equipment too, "
                   "but the loss to the internet is larger than that.")
    if d.get("servers", {}).get("finding"):
        out.append(d["servers"]["finding"])
    open_inc = [i for i in incidents.list_all(nid) if i["status"] == "open"]
    tix = sorted({t for i in open_inc for t in incidents.tickets(i)})
    if tix:
        out.append("I have open ticket(s): " + ", ".join(tix) + ". I'd like a status update and a named person who owns this case.")
    ask = "a line test and a check of the signal levels on my connection, and a technician visit if it isn't resolved remotely"
    out.append("What I'm asking for: " + ask + (", plus credit for the time the service was down." if n_out else "."))
    return out
