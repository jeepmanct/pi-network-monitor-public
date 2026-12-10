#!/usr/bin/env python3
"""Small shared helpers for running and reading `ping`."""
import re
import subprocess


def parse_ping_summary(text):
    """(loss_percent, avg_ms|None, jitter_ms|None) from `ping -q` output. Jitter is ping's mean deviation (mdev)."""
    loss = re.search(r"([\d.]+)% packet loss", text)
    rtt = re.search(r"= [\d.]+/([\d.]+)/[\d.]+/([\d.]+) ms", text)
    if not loss:
        raise ValueError("no ping summary")
    return float(loss.group(1)), (float(rtt.group(1)) if rtt else None), (float(rtt.group(2)) if rtt else None)


def run_ping(ip, count=20, interval=0.2, iface=None):
    """Ping `ip` `count` times; returns {"loss": %, "avg": ms|None, "jitter": ms|None}. `iface` pins the pings to one interface."""
    out = subprocess.run(["ping", "-c", str(count), "-i", str(interval), "-W", "1", "-q"] + (["-I", iface] if iface else []) + [ip],
                         capture_output=True, text=True, timeout=count * (interval + 1) + 10).stdout
    loss, avg, jitter = parse_ping_summary(out)
    return {"loss": loss, "avg": avg, "jitter": jitter}
