#!/usr/bin/env python3
"""What the Live Drops page shows: each drop burst as it is recorded, and the captured packets around it.

Packets are decoded from capture.py's files with `tcpdump -r`; the file still being written is readable too (tcpdump -U).
A ping request with no reply after REPLY_S is marked unanswered, which is a drop seen packet by packet.
"""
import re
import subprocess
import time
from datetime import datetime

import capture
import drop_probe
import hop_loss
import netsetup
import web_check

BEFORE_S, AFTER_S = 15, 45          # packets shown around a chosen drop
LIVE_S = 30                         # packets shown when following live
MAX_PACKETS = 600
REPLY_S = 2.0
ECHO = re.compile(r"IP6? (\S+) > (\S+): ICMP6? echo (request|reply), id (\d+), seq (\d+)")


def _start(path):
    try:
        return datetime.strptime(path.stem, capture.STAMP).timestamp()
    except ValueError:
        return None


def files():
    """[(start, path, saved)] for every capture file, oldest first."""
    out = [(_start(p), p, saved) for d, saved in ((capture.RING, False), (capture.KEEP, True)) for p in d.glob("*.pcap")]
    return sorted((f for f in out if f[0] is not None), key=lambda f: f[0])


def overlapping(all_files, a, b):
    return [f for f in all_files if f[0] <= b and f[0] + capture.FILE_S >= a]


def read(path):
    """The decoded lines of one capture file as [(epoch, text)]."""
    try:
        out = subprocess.run(["tcpdump", "-n", "-tt", "-r", str(path)], capture_output=True, text=True, timeout=10, errors="replace").stdout
    except (OSError, subprocess.SubprocessError):
        return []
    rows = []
    for line in out.splitlines():
        stamp, _, text = line.partition(" ")
        try:
            rows.append((float(stamp), text))
        except ValueError:
            continue
    return rows


def mark_unanswered(rows, now, silent=()):
    """[{"t", "text", "unanswered"}]: echo requests with no matching reply, once there has been time for one. Hops in `silent` never answer, so are not marked."""
    replied = set()
    for _, text in rows:
        m = ECHO.search(text)
        if m and m[3] == "reply":
            replied.add((m[2], m[1], m[4], m[5]))
    out = []
    for t, text in rows:
        m = ECHO.search(text)
        lost = bool(m and m[3] == "request" and now - t > REPLY_S and m[2] not in silent and (m[1], m[2], m[4], m[5]) not in replied)
        out.append({"t": t, "text": text, "unanswered": lost})
    return out


def packets(at=None, now=None, reader=read):
    """Packets around `at` (epoch seconds), or the last LIVE_S seconds."""
    now = now or time.time()
    a, b = (at - BEFORE_S, at + AFTER_S) if at else (now - LIVE_S, now)
    found = overlapping(files(), a - REPLY_S, b + REPLY_S)
    rows = sorted(r for f in found for r in reader(f[1]))
    marked = [p for p in mark_unanswered(rows, now, hop_loss.silent_hops(hop_loss.load_log())) if a <= p["t"] <= b]
    return {"from": a, "to": b, "files": len(found), "total": len(marked), "unanswered": sum(p["unanswered"] for p in marked),
            "packets": marked[-MAX_PACKETS:] if not at else marked[:MAX_PACKETS]}


def _capture_state(all_files, t):
    found = overlapping(all_files, t, t)
    return "none" if not found else "saved" if found[0][2] else "held"


def status(days=1.0, now=None, net_id=None):
    now = now or time.time()
    all_files = files()
    probes = drop_probe.load(net_id, now - days * 86400, hops=True)
    silent = hop_loss.silent_hops(hop_loss.load_log() + probes)
    drops = []
    for p in reversed(probes[-200:]):
        p = hop_loss.mark_silent(p, silent)
        kind = drop_probe.classify(p)
        where, hop = hop_loss.first_loss(p)
        w = netsetup.words(p.get("network_id"), p["t"])
        dests = p.get("dests", [])
        drops.append({"t": p.get("start") or p["t"], "kind": kind, "label": ("Provider's hop only: " if p.get("source") == "hop" else "") + drop_probe.kinds(w)[kind],
                      "modem_loss": (p.get("gateway") or {}).get("loss"),
                      "internet_loss": round(sum(d["loss"] for d in dests) / len(dests), 1) if dests else None,
                      "where": f"hop {hop['ttl']} ({hop['ip']})" if where == "hop" else
                               {"gateway": f"the {w.hop1}", "beyond": "past the measured hops", "none": None}[where],
                      "web": p.get("web") or [], "web_failed": list(web_check.failed(p)),
                      "hops": p.get("hops", []), "dests": dests,
                      "capture": _capture_state(all_files, p.get("start") or p["t"])})
    newest = max((f[1].stat().st_mtime for f in all_files if not f[2]), default=None)
    return {"now": now, "capturing": newest is not None and now - newest < 90, "saved_files": sum(1 for f in all_files if f[2]),
            "drops": drops}
