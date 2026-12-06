#!/usr/bin/env python3
"""LAN device discovery. Sweeps the local /24 with pings (which also forces an
ARP exchange with every live host, even ones that ignore ICMP), reads the
kernel neighbour table, and records who is present in the device registry.
Needs no root. Writes devices_online / devices_unknown / devices_total."""
import ipaddress
import logging
import re
import socket
import subprocess
import time
import threading
from concurrent.futures import ThreadPoolExecutor

import requests

import config
import arp_watch
import devices
import events
import mailer
import notify
import snooze
from network_id import get_network_id

influx_url = config.INFLUX_WRITE_URL
config.setup_logging("device_scan")


def local_network():
    """(our IPv4 address, the /24-or-smaller network containing it) on the monitored interface."""
    out = subprocess.check_output(["ip", "-4", "-o", "addr", "show", "dev", config.NET_IFACE]).decode()
    m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)/(\d+)", out)
    if not m:
        raise RuntimeError(f"no IPv4 address on {config.NET_IFACE}")
    ip, prefix = m.group(1), max(int(m.group(2)), 24)   # never sweep more than a /24
    return ip, ipaddress.ip_network(f"{ip}/{prefix}", strict=False)


def ping_host(ip):
    r = subprocess.run(["ping", "-c", "1", "-W", "1", str(ip)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return r.returncode == 0


def sweep(network, own_ip):
    hosts = [str(h) for h in network.hosts() if str(h) != own_ip]
    with ThreadPoolExecutor(max_workers=64) as pool:
        replied = {h for h, ok in zip(hosts, pool.map(ping_host, hosts)) if ok}
    return replied


def read_neighbours(network):
    """{mac: ip} for hosts the kernel currently believes are alive."""
    out = subprocess.check_output(["ip", "-4", "neigh", "show", "dev", config.NET_IFACE]).decode()
    neigh = {}
    for line in out.splitlines():
        m = re.match(r"(\d+\.\d+\.\d+\.\d+)\s+lladdr\s+([0-9a-f:]{17})\s+(\w+)", line)
        if not m:
            continue
        ip, mac, state = m.groups()
        if ipaddress.ip_address(ip) in network:
            neigh[ip] = (mac.lower(), state)
    return neigh


def reverse_dns(ips, timeout=2.0):
    """Best-effort hostnames; the router's DNS often knows DHCP clients by name."""
    names = {}

    def lookup(ip):
        try:
            names[ip] = socket.gethostbyaddr(ip)[0].split(".")[0]
        except OSError:
            pass
    threads = [threading.Thread(target=lookup, args=(ip,), daemon=True) for ip in ips]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout)
    return names


def default_gateway():
    try:
        out = subprocess.check_output(["ip", "route", "show", "default", "dev", config.NET_IFACE]).decode()
        return re.search(r"default via (\S+)", out).group(1)
    except Exception:
        return None


def own_mac():
    try:
        with open(f"/sys/class/net/{config.NET_IFACE}/address") as f:
            return f.read().strip().lower()
    except OSError:
        return None


def scan():
    return scan_full()[0]


def scan_full():
    """(found, neighbour table {ip: mac}, gateway ip): the devices seen, plus the raw ARP view for arp_watch."""
    own_ip, network = local_network()
    replied = sweep(network, own_ip)
    neigh = read_neighbours(network)
    gateway = default_gateway()

    found = {}
    for ip, (mac, state) in neigh.items():
        # REACHABLE = answered ARP just now; also trust anything that answered the ping.
        if state in ("REACHABLE", "DELAY", "PROBE") or ip in replied:
            found[mac] = {"ip": ip, "is_gateway": ip == gateway}
    me = own_mac()
    if me:
        found[me] = {"ip": own_ip, "is_self": True}

    known_names = {d["mac"]: d for d in devices.list_devices(get_network_id())}
    need_names = [i["ip"] for m, i in found.items() if not i.get("is_self") and not (known_names.get(m) or {}).get("hostname")]
    names = reverse_dns(need_names)
    for info in found.values():
        if info["ip"] in names:
            info["hostname"] = names[info["ip"]]
    if me:
        found[me]["hostname"] = socket.gethostname()
    live = {ip: mac for ip, (mac, state) in neigh.items() if state in ("REACHABLE", "DELAY", "PROBE") or ip in replied}
    return found, live, gateway


def post_metrics(network_id, summary):
    for metric, value in summary.items():
        data = f"{metric},host={config.HOSTNAME},network_id={network_id} value={value}"
        try:
            requests.post(influx_url, data=data, timeout=3)
        except Exception as e:
            logging.error("Failed to send %s: %s", metric, e)


def announce(evs):
    """Log events; email about unfamiliar devices if the user enabled it."""
    cfg = None
    held = snooze.active()
    for ev in evs:
        d = ev["device"]
        label = devices.display_name(d)
        logging.info("%s: %s (%s, %s)", ev["type"], label, d.get("ip"), d["mac"])
        if ev["type"] != "new_device":
            continue
        events.record("new_device", "New device on the network", f"{label} ({d.get('vendor') or 'unknown maker'}) at {d.get('ip')}", "warning",
                      key=f"newdev-{d['mac']}-{int(d['first_seen'])}")
        if held:
            logging.info("New-device alert held back (snoozed).")
            continue
        try:
            if notify.wants("new_device"):
                notify.send("New device on your network",
                            f"{label} ({d.get('vendor') or 'unknown maker'}) at {d.get('ip')}. Approve it on the Devices page if it's yours.",
                            4, ["warning"])
        except Exception as e:
            logging.error("New-device push failed: %s", e)
        try:
            cfg = cfg or mailer.load_config()
            if cfg.get("new_device_alerts_enabled") and mailer.is_configured(cfg):
                mailer.send_email(
                    f"Pi Network Monitor: new device on your network ({label})",
                    f"A device you haven't approved just joined your network.\n\n"
                    f"Name:   {label}\nIP:     {d.get('ip')}\nMAC:    {d['mac']}\nVendor: {d.get('vendor') or 'unknown'}\n\n"
                    f"If it's yours, mark it as known in the Devices page.", cfg)
        except Exception as e:
            logging.error("New-device email failed: %s", e)


def watch_arp(network_id, neigh_ips, gateway, now=None):
    """Feed the ARP table to arp_watch; record and announce anything suspicious (never raises)."""
    try:
        import snooze
        names = {d["mac"]: devices.display_name(d) for d in devices.list_devices(network_id)}
        findings, state = arp_watch.analyse(neigh_ips, gateway, arp_watch.load_state(network_id), now, names)
        arp_watch.save_state(network_id, state)
        for f in findings:
            events.record("arp", f["title"], f["detail"], f["severity"], key=f"{f['key']}-{int((now or time.time()) // 3600)}", network_id=network_id)
            logging.warning("arp_watch: %s - %s", f["title"], f["detail"])
            if f["severity"] == "critical" or not snooze.active():
                import alerts
                alerts.deliver(f["title"], f["detail"], f["severity"])
    except Exception as e:
        logging.error("arp_watch failed: %s", e)


def main():
    network_id = get_network_id()
    found, neigh_ips, gateway = scan_full()
    evs, summary = devices.merge_scan(network_id, found)
    post_metrics(network_id, summary)
    announce(evs)
    watch_arp(network_id, neigh_ips, gateway)
    logging.info("scan: %s", summary)
    print(f"{summary['devices_online']} online, {summary['devices_unknown']} unknown, {summary['devices_total']} known to registry")


if __name__ == "__main__":
    main()
