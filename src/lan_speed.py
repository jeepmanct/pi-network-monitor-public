#!/usr/bin/env python3
"""LAN speed test between this Pi and another machine on your network, using
iperf3. Compared with the internet speedtest it tells you where a slowdown
lives: if the LAN is fast but the internet is slow, the problem is outside
your house; if both are slow, look at your cable, switch or Wi-Fi.

Setup: on the OTHER machine run  sudo apt install iperf3  and make sure its
server is running: `sudo systemctl enable --now iperf3` (answer "no" if the
installer asks whether to start it as a daemon, then use that command), or
just `iperf3 -s -D`. Then set the peer for this location on the Locations page
(a single-location install can also use LAN_IPERF_HOST=... in netmon.conf, adopted once).
Optional: LAN_IPERF_SECONDS in netmon.conf.
and install iperf3 here too (`sudo apt install iperf3`).
Metrics: lan_down_mbps, lan_up_mbps, lan_retransmits
"""
import json
import logging
import shutil
import time
import subprocess

import requests

import config
import netsettings
from network_id import get_network_id

influx_url = config.INFLUX_WRITE_URL
HOST = ""          # set per run from the current location's settings (see main)
PORT = config.get_int("LAN_IPERF_PORT", 5201)
SECONDS = config.get_int("LAN_IPERF_SECONDS", 5)
BIN = config.get("IPERF3_BIN") or shutil.which("iperf3")
STATUS = config.state_file("lan_speed.json")


def parse(result):
    """(mbps, retransmits|None) from iperf3 -J output. Uses what the receiving side measured."""
    end = result["end"]
    recv = end.get("sum_received") or end.get("sum") or {}
    sent = end.get("sum_sent") or {}
    bps = recv.get("bits_per_second") or sent.get("bits_per_second")
    if bps is None:
        raise ValueError("no throughput in iperf3 output")
    return round(bps / 1e6, 1), sent.get("retransmits")


def run_once(reverse, host=None, port=None, seconds=None, binary=None):
    cmd = [binary or BIN, "-c", host or HOST, "-p", str(port or PORT), "-t", str(seconds or SECONDS), "-J"]
    if reverse:
        cmd.append("-R")
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=(seconds or SECONDS) + 30)
    try:
        data = json.loads(out.stdout) if out.stdout.strip() else {}
    except ValueError:
        data = {}
    if "error" in data:
        raise RuntimeError(data["error"])
    if "end" not in data:
        raise RuntimeError((out.stderr or out.stdout or f"iperf3 exited with code {out.returncode}").strip()[:200])
    return parse(data)


def explain(error):
    if "unable to connect" in error or "refused" in error or "timed out" in error:
        return (f"No iperf3 server is answering at {HOST}:{PORT}. On that machine run `iperf3 -s -D` "
                f"(or `sudo systemctl enable --now iperf3`), and make sure nothing blocks port {PORT}.")
    return error


def write_status(ok, message="", net_id=None):
    try:
        with open(STATUS, "w") as f:
            json.dump({"ok": ok, "message": message, "time": time.time(), "network_id": net_id}, f)
    except OSError:
        pass


def main():
    global HOST, PORT
    config.setup_logging("lan_speed")
    nid = get_network_id()
    HOST, PORT = netsettings.lan_peer(nid, PORT)
    if not HOST:
        print("LAN speed test is not set up for this location. Set a peer on the Locations page (see this file's docstring).")
        return
    if not BIN:
        print("iperf3 is not installed here. Run: sudo apt install iperf3")
        return
    try:
        up, retr = run_once(False)
        down, _ = run_once(True)
    except Exception as e:
        msg = explain(str(e))
        logging.error("LAN speed test failed: %s", msg)
        write_status(False, msg, nid)
        print("LAN speed test failed:", msg)
        return
    base = f"host={config.HOSTNAME},network_id={nid},peer={HOST}"
    lines = [f"lan_up_mbps,{base} value={up}", f"lan_down_mbps,{base} value={down}"]
    if retr is not None:
        lines.append(f"lan_retransmits,{base} value={retr}")
    write_status(True, "", nid)
    try:
        requests.post(influx_url, data="\n".join(lines), timeout=5)
    except Exception as e:
        logging.error("Failed to write LAN metrics: %s", e)
    print(f"LAN to {HOST}: up {up} Mbps, down {down} Mbps, retransmits {retr}")


if __name__ == "__main__":
    main()
