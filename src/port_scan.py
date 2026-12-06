#!/usr/bin/env python3
"""Open-port scan of the devices on YOUR OWN network (plain TCP connects, no root).

Every few hours it checks each online device for a curated list of services that
are commonly dangerous when reachable on a LAN: telnet, FTP, remote desktop, VNC,
databases, Docker's API and so on. The first scan of a device is its baseline;
after that a NEW risky port raises an event and an alert. Ports you've looked at
and are happy with can be accepted on the Devices page.

Metrics: ports_open_total, ports_risky_unaccepted.   Data: data/ports.json
"""
import json
import logging
import os
import socket
import time
from concurrent.futures import ThreadPoolExecutor

import requests

import config
import devices
import events
from network_id import get_network_id

FILE = config.DATA_DIR / "ports.json"
TIMEOUT = 0.6

# port: (service, risk, why it matters)
PORTS = {
    21: ("FTP", "high", "sends passwords and files unencrypted"),
    22: ("SSH", "info", "remote login (fine if you use it)"),
    23: ("Telnet", "high", "unencrypted remote login, a favourite of botnets"),
    25: ("SMTP", "medium", "mail server reachable on the LAN"),
    53: ("DNS", "info", "name server"),
    80: ("HTTP", "low", "web interface without encryption"),
    111: ("RPC portmapper", "medium", "exposes NFS and other RPC services"),
    135: ("Windows RPC", "medium", "Windows remote procedure calls"),
    139: ("NetBIOS", "medium", "Windows file sharing (legacy)"),
    443: ("HTTPS", "info", "encrypted web interface"),
    445: ("SMB", "medium", "Windows file sharing"),
    515: ("Printer (LPD)", "low", "network printing"),
    548: ("Apple file sharing", "low", "file sharing"),
    554: ("RTSP camera stream", "medium", "video stream, often with default passwords"),
    631: ("Printer (IPP)", "low", "network printing"),
    873: ("rsync", "medium", "file sync, sometimes without a password"),
    1433: ("MS SQL Server", "high", "database reachable on the LAN"),
    1723: ("PPTP VPN", "medium", "obsolete VPN"),
    1883: ("MQTT", "medium", "IoT message broker, often without a password"),
    2049: ("NFS", "medium", "network file system"),
    2375: ("Docker API", "high", "unauthenticated control of the machine"),
    3000: ("Grafana", "info", "dashboards"),
    3306: ("MySQL", "medium", "database reachable on the LAN"),
    3389: ("Remote Desktop", "high", "Windows remote control, heavily attacked"),
    5000: ("UPnP / NAS web", "low", "device web interface"),
    5050: ("Pi monitor API", "info", "this monitor's control API"),
    5432: ("PostgreSQL", "medium", "database reachable on the LAN"),
    5555: ("Android Debug Bridge", "high", "full control of an Android device"),
    5900: ("VNC", "high", "remote screen control, often weakly protected"),
    5901: ("VNC", "high", "remote screen control, often weakly protected"),
    6379: ("Redis", "high", "database with no password by default"),
    7547: ("TR-069", "medium", "ISP remote management of a router"),
    8080: ("HTTP (alt)", "low", "web interface without encryption"),
    8086: ("InfluxDB", "high", "this monitor's database should only listen on localhost"),
    8443: ("HTTPS (alt)", "info", "encrypted web interface"),
    8883: ("MQTT over TLS", "info", "encrypted message broker"),
    9100: ("Printer (JetDirect)", "low", "raw printing"),
    9200: ("Elasticsearch", "high", "database with no authentication by default"),
    11211: ("Memcached", "high", "cache server with no authentication"),
    27017: ("MongoDB", "high", "database, historically exposed without a password"),
}
RISKY = ("high", "medium")


# --------------------------------------------------------------------- scanning
def check_port(ip, port, timeout=TIMEOUT):
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def scan_host(ip, ports=PORTS, check=check_port):
    return sorted(p for p in ports if check(ip, p))


# ---------------------------------------------------------------------- storage
def _load():
    try:
        with open(FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save(data):
    tmp = f"{FILE}.tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, FILE)


def merge(net_id, results, now=None):
    """Fold scan results ({mac: [open ports]}) into the store. Returns (new_risky, first_time_macs):
    ports newly seen on devices that were scanned before, and devices scanned for the first time."""
    now = now or time.time()
    data = _load()
    net = data.setdefault(net_id, {})
    new_risky, first = [], []
    for mac, open_ports in results.items():
        dev = net.get(mac)
        is_first = dev is None
        if is_first:
            dev = net[mac] = {"ports": {}, "first_scan": now}
            first.append(mac)
        for p in open_ports:
            entry = dev["ports"].get(str(p))
            if entry is None:
                dev["ports"][str(p)] = {"first": now, "last": now, "accepted": False}
                if not is_first and PORTS[p][1] in RISKY:
                    new_risky.append((mac, p))
            else:
                entry["last"] = now
        for p in [p for p in dev["ports"] if int(p) not in open_ports]:
            dev["ports"][p].setdefault("closed", now)       # remembered, but no longer open
        for p in open_ports:
            dev["ports"][str(p)].pop("closed", None)
        dev["scanned"] = now
    _save(data)
    return new_risky, first


def accept(net_id, mac, port, accepted=True):
    data = _load()
    entry = data.get(net_id, {}).get(mac, {}).get("ports", {}).get(str(port))
    if entry is None:
        raise KeyError(f"{mac}:{port}")
    entry["accepted"] = bool(accepted)
    _save(data)


def summary(net_id):
    """Per device: open ports with service, risk and whether accepted. Devices without open ports are omitted."""
    names = {d["mac"]: d for d in devices.list_devices(net_id)}
    out = []
    for mac, dev in _load().get(net_id, {}).items():
        ports = [{"port": int(p), "service": PORTS.get(int(p), ("?", "info", ""))[0], "risk": PORTS.get(int(p), ("?", "info", ""))[1],
                  "why": PORTS.get(int(p), ("?", "info", ""))[2], "accepted": e.get("accepted", False), "first": e["first"]}
                 for p, e in dev["ports"].items() if "closed" not in e]
        if ports and mac in names:
            d = names[mac]
            out.append({"mac": mac, "name": devices.display_name(d), "ip": d.get("ip"), "online": d.get("online"),
                        "ports": sorted(ports, key=lambda x: (x["risk"] not in RISKY, x["port"])), "scanned": dev.get("scanned")})
    out.sort(key=lambda x: (-sum(1 for p in x["ports"] if p["risk"] in RISKY and not p["accepted"]), x["name"].lower()))
    return out


def risky_unaccepted(net_id):
    return [(d, p) for d in summary(net_id) for p in d["ports"] if p["risk"] in RISKY and not p["accepted"]]


def detail_text():
    """Sentence for the risky-ports alert: the worst offenders."""
    items = risky_unaccepted(get_network_id())
    if not items:
        return ""
    items.sort(key=lambda dp: (dp[1]["risk"] != "high", dp[0]["name"]))
    top = [f"{d['name']} ({d['ip']}) port {p['port']} {p['service']}: {p['why']}" for d, p in items[:3]]
    more = f" and {len(items) - 3} more" if len(items) > 3 else ""
    return "; ".join(top) + more + ". Review them on the Devices page and accept the ones you want."


# ------------------------------------------------------------------------- main
def main():
    config.setup_logging("port_scan")
    nid = get_network_id()
    targets = [d for d in devices.list_devices(nid) if d.get("online") and d.get("ip")]
    if not targets:
        print("No online devices to scan yet.")
        return
    with ThreadPoolExecutor(max_workers=24) as pool:
        opened = list(pool.map(lambda d: scan_host(d["ip"]), targets))
    results = {d["mac"]: o for d, o in zip(targets, opened)}
    new_risky, first = merge(nid, results)
    names = {d["mac"]: devices.display_name(d) for d in targets}
    ips = {d["mac"]: d["ip"] for d in targets}
    for mac, port in new_risky:
        svc, risk, why = PORTS[port]
        events.record("ports", f"New open port {port} ({svc}) on {names[mac]}", f"{names[mac]} ({ips[mac]}) now accepts connections on {port}: {why}.",
                      "warning" if risk == "high" else "info", key=f"port-{mac}-{port}-{int(time.time() // 86400)}", network_id=nid)
    risky = risky_unaccepted(nid)
    base = f"host={config.HOSTNAME},network_id={nid}"
    try:
        requests.post(config.INFLUX_WRITE_URL, timeout=5, data=f"ports_open_total,{base} value={sum(len(o) for o in opened)}\n"
                                                                f"ports_risky_unaccepted,{base} value={len(risky)}")
    except Exception as e:
        logging.error("could not write port metrics: %s", e)
    print(f"{len(targets)} devices scanned, {sum(len(o) for o in opened)} open ports, {len(risky)} risky and not yet accepted; "
          f"{len(new_risky)} new risky, {len(first)} scanned for the first time")


if __name__ == "__main__":
    main()
