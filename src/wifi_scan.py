#!/usr/bin/env python3
"""Wi-Fi airspace survey. Lists nearby access points (needs NetworkManager's
nmcli, no root), works out which belong to your own router, and measures how
crowded your router's channel is. If this Pi is itself connected over Wi-Fi it
also records link quality (signal, bitrate).

Metrics:  wifi_nearby_aps{band}, wifi_overlapping_aps{band}, wifi_signal_dbm,
          wifi_bitrate_mbps
Snapshot: data/wifi_scan.json (full AP list for the Insights page)
"""
import json
import logging
import os
import re
import subprocess
import time

import requests

import config
import events
from network_id import get_network_id, _default_gateway, _gateway_mac

influx_url = config.INFLUX_WRITE_URL
SNAPSHOT = config.DATA_DIR / "wifi_scan.json"
config.setup_logging("wifi_scan")


def band_of(freq_mhz):
    return "2.4" if freq_mhz < 3000 else "5" if freq_mhz < 5925 else "6"


def wifi_device():
    try:
        out = subprocess.check_output(["nmcli", "-t", "-f", "DEVICE,TYPE", "dev"], text=True)
    except (OSError, subprocess.CalledProcessError):
        return None
    for line in out.splitlines():
        dev, _, typ = line.partition(":")
        if typ == "wifi":
            return dev
    return None


def _split(line):
    return [p.replace("\\:", ":").replace("\\\\", "\\") for p in re.split(r"(?<!\\):", line)]


def scan_aps(dev):
    out = subprocess.check_output(
        ["nmcli", "-t", "-f", "IN-USE,SSID,BSSID,CHAN,FREQ,SIGNAL,SECURITY", "dev", "wifi", "list", "ifname", dev],
        text=True, timeout=30)
    aps = []
    for line in out.splitlines():
        f = _split(line)
        if len(f) < 7:
            continue
        try:
            freq = int(f[4].split()[0])
            aps.append({"in_use": f[0].strip() == "*", "ssid": f[1] or "(hidden)", "bssid": f[2].lower(),
                        "chan": int(f[3]), "freq": freq, "band": band_of(freq),
                        "signal": int(f[5]), "security": f[6] or "open"})
        except (ValueError, IndexError):
            continue
    return aps


def mark_mine(aps):
    """Your router broadcasts several BSSIDs that differ only in the last
    digit or two (2.4 GHz, 5 GHz, guest networks), so match on the gateway's MAC prefix."""
    gw = _default_gateway()
    mac = _gateway_mac(gw) if gw else None
    prefix = mac[:14] if mac else None          # first five octets
    for ap in aps:
        ap["router"] = ap["in_use"] or bool(prefix and ap["bssid"].startswith(prefix))   # the gateway itself
        ap["mine"] = ap["router"]
    # Range extenders / mesh nodes broadcast your SSID from other hardware.
    my_ssids = {ap["ssid"] for ap in aps if ap["mine"] and ap["ssid"] != "(hidden)"}
    for ap in aps:
        if any(ap["ssid"] == m or ap["ssid"].startswith(m + "-") or ap["ssid"].startswith(m + "_") for m in my_ssids):
            ap["mine"] = True
    return aps


def overlaps(a_chan, b_chan, band):
    # 2.4 GHz channels are 5 MHz apart but ~20 MHz wide, so +/-4 interfere. 5/6 GHz: same channel only.
    return abs(a_chan - b_chan) <= 4 if band == "2.4" else a_chan == b_chan


def congestion(aps, band, chan):
    return round(sum(a["signal"] / 100 for a in aps
                     if not a["mine"] and a["band"] == band and overlaps(a["chan"], chan, band)), 2)


def analyse(aps):
    result = {"mine_channels": {}, "overlapping": {}, "recommendation": None}
    for band in ("2.4", "5", "6"):
        # Prefer the router's own radio; extenders are "mine" but not where the router sits.
        mine = [a for a in aps if a["router"] and a["band"] == band] or [a for a in aps if a["mine"] and a["band"] == band]
        if mine:
            strongest = max(mine, key=lambda a: a["signal"])
            result["mine_channels"][band] = strongest["chan"]
            result["overlapping"][band] = sum(1 for a in aps if not a["mine"] and a["band"] == band
                                              and a["signal"] >= 30 and overlaps(a["chan"], strongest["chan"], band))
    cur = result["mine_channels"].get("2.4")
    if cur is not None:
        scores = {c: congestion(aps, "2.4", c) for c in (1, 6, 11)}
        best = min(scores, key=scores.get)
        result["scores_24"] = scores
        if best != cur and scores[best] <= 0.7 * congestion(aps, "2.4", cur):
            result["recommendation"] = {"current": cur, "suggested": best,
                                        "current_score": congestion(aps, "2.4", cur), "suggested_score": scores[best]}
    return result


def link_stats(dev):
    """Signal/bitrate if this Pi is itself associated to an AP."""
    try:
        out = subprocess.check_output(["iw", "dev", dev, "link"], text=True, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.CalledProcessError):
        return None
    if "Not connected" in out:
        return None
    sig = re.search(r"signal:\s*(-?\d+) dBm", out)
    rate = re.search(r"tx bitrate:\s*([\d.]+) MBit/s", out)
    ssid = re.search(r"SSID:\s*(.+)", out)
    return {"ssid": ssid.group(1).strip() if ssid else None,
            "signal_dbm": int(sig.group(1)) if sig else None,
            "bitrate_mbps": float(rate.group(1)) if rate else None}


def main():
    dev = wifi_device()
    if not dev:
        print("No Wi-Fi interface (or nmcli) available; nothing to do.")
        return
    aps = mark_mine(scan_aps(dev))
    info = analyse(aps)
    link = link_stats(dev)
    nid = get_network_id()
    try:
        with open(SNAPSHOT) as f:
            old = json.load(f)
        before = (old.get("mine_channels") or {}) if old.get("network_id") in (None, nid) else {}   # a new location isn't a "channel change"
    except (OSError, ValueError):
        before = {}
    for band, chan in info["mine_channels"].items():
        if band in before and before[band] != chan:
            events.record("wifi_change", f"Router moved to a new {band} GHz channel", f"Channel {before[band]} -> {chan}.", "info")
    snapshot = {"network_id": nid, "time": time.time(), "iface": dev, "link": link, "aps": aps, **info}
    tmp = str(SNAPSHOT) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(snapshot, f)
    os.replace(tmp, SNAPSHOT)

    base = f"host={config.HOSTNAME},network_id={nid}"
    lines = []
    for band in ("2.4", "5", "6"):
        n = sum(1 for a in aps if a["band"] == band and not a["mine"])
        if n or info["mine_channels"].get(band):
            lines.append(f"wifi_nearby_aps,{base},band={band} value={n}")
        if band in info["overlapping"]:
            lines.append(f"wifi_overlapping_aps,{base},band={band} value={info['overlapping'][band]}")
    if link and link["signal_dbm"] is not None:
        lines.append(f"wifi_signal_dbm,{base} value={link['signal_dbm']}")
    if link and link["bitrate_mbps"] is not None:
        lines.append(f"wifi_bitrate_mbps,{base} value={link['bitrate_mbps']}")
    if lines:
        try:
            requests.post(influx_url, data="\n".join(lines), timeout=5)
        except Exception as e:
            logging.error("Failed to write Wi-Fi metrics: %s", e)
    print(f"{len(aps)} access points; your router: {info['mine_channels'] or 'not found'}; "
          f"overlapping: {info['overlapping']}; recommendation: {info['recommendation']}")


if __name__ == "__main__":
    main()
