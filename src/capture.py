#!/usr/bin/env python3
"""A rolling packet capture that keeps only the minutes around drops (service netmon-capture).

tcpdump writes one file a minute to data/captures/ring. A file older than HOLD_S is moved to data/captures/drops when a drop
burst (drop_probe.py, including provider's-hop-only ones) fell in or near its minute, and deleted otherwise. The drops folder is capped at MAX_BYTES, oldest first.

Only the first 96 bytes of each packet are kept (headers), only for ping, ARP, DNS and port 443, and only traffic this Pi can
see (its own and broadcasts). The files can still show names the Pi looked up and addresses it talked to: they are never put
in a report or a backup. Open one with `tcpdump -r FILE` or Wireshark.

Needs tcpdump with permission to capture (see README); without it this logs why and exits.
"""
import logging
import shutil
import subprocess
import time
from datetime import datetime

import config
import drop_probe

DIR = config.DATA_DIR / "captures"
RING = DIR / "ring"
KEEP = DIR / "drops"
FILE_S = 60
HOLD_S = 600                    # wait this long before deciding, so every burst has been recorded
NEAR_S = 60                     # a file is kept if a drop began within this long of its minute
MAX_BYTES = 300 * 1024 * 1024
STAMP = "%Y%m%d-%H%M%S"
FILTER = "icmp or arp or port 53 or tcp port 443"


def command(tcpdump):
    return [tcpdump, "-i", config.NET_IFACE or "eth0", "-n", "-U", "-s", "96", "-G", str(FILE_S), "-w", str(RING / f"{STAMP}.pcap"), FILTER]


def sweep(drop_times, now=None):
    """Keep or delete finished ring files, then hold the kept ones under the cap."""
    now = now or time.time()
    for f in sorted(RING.glob("*.pcap")):
        try:
            start = datetime.strptime(f.stem, STAMP).timestamp()
        except ValueError:
            continue
        if now - start < HOLD_S:
            continue
        if any(start - NEAR_S <= t <= start + FILE_S + NEAR_S for t in drop_times):
            f.replace(KEEP / f.name)
        else:
            f.unlink()
    kept = sorted(KEEP.glob("*.pcap"))
    total = sum(f.stat().st_size for f in kept)
    while kept and total > MAX_BYTES:
        total -= kept[0].stat().st_size
        kept.pop(0).unlink()


def main():
    config.setup_logging("capture")
    tcpdump = shutil.which("tcpdump") or shutil.which("tcpdump", path="/usr/sbin:/usr/bin")
    if not tcpdump:
        logging.warning("tcpdump is not installed; no packet capture (see README)")
        return 0
    for d in (RING, KEEP):
        d.mkdir(parents=True, exist_ok=True)
        d.chmod(0o700)
    proc = subprocess.Popen(command(tcpdump), umask=0o077)
    try:
        time.sleep(3)
        if proc.poll() is not None:
            logging.warning("tcpdump could not start (code %s); it may lack capture permission (see README)", proc.returncode)
            return 0
        while proc.poll() is None:
            sweep([p.get("start") or p["t"] for p in drop_probe.load(since=time.time() - 2 * HOLD_S, hops=True)
                   if p.get("kind") != "recovered" or p.get("source") in ("drop", "hop")])
            time.sleep(15)
        return 1                    # it stopped on its own: let systemd restart us
    finally:
        if proc.poll() is None:
            proc.terminate()


if __name__ == "__main__":
    raise SystemExit(main())
