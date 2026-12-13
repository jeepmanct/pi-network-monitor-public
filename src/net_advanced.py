#!/usr/bin/env python3
import json
import subprocess, requests, socket, time, logging
import config
import events
import pingutil
from network_id import get_network_id

influx_url = config.INFLUX_WRITE_URL
hostname = config.HOSTNAME

_network_id = None

def report(metric, value):
    global _network_id
    try:
        if _network_id is None:
            _network_id = get_network_id()
        if isinstance(value, str) and not (value.startswith('"') and value.endswith('"')):
            value = f'"{value}"'
        data = f"{metric},host={hostname},network_id={_network_id} value={value}"
        requests.post(influx_url, data=data, timeout=2)
        logging.info("Logged metric: %s = %s", metric, value)
    except Exception as e:
        logging.error("Failed to report %s: %s", metric, e)

def traceroute_hops():
    try:
        output = subprocess.check_output(["traceroute", "-m", "30", "-q", "1", "google.com"], stderr=subprocess.DEVNULL)
        hops = len(output.decode().strip().split("\n")) - 1
        report("traceroute_hops", hops)
    except Exception as e:
        logging.error("Traceroute error: %s", e)

PING_SAMPLES = 20      # packets per run; 5% loss granularity, so one stray drop can't look like a problem


def parse_ping_summary(text):
    """(loss_percent, jitter_ms|None) from `ping -q` output (kept for the collector and its tests)."""
    loss, _avg, jitter = pingutil.parse_ping_summary(text)
    return loss, jitter


def ping_jitter_and_loss():
    try:
        out = subprocess.run(["ping", "-c", str(PING_SAMPLES), "-i", "0.2", "-W", "1", "-q", config.PING_TARGET],
                             capture_output=True, text=True, timeout=PING_SAMPLES + 15).stdout
        loss, jitter = parse_ping_summary(out)
        if jitter is not None:
            report("ping_jitter_ms", round(jitter, 2))
        report("packet_loss_percent", round(loss, 1))
    except Exception as e:
        logging.error("Jitter/Loss error: %s", e)

def dns_response_ip():
    try:
        output = subprocess.check_output(["dig", "+short", "google.com"], stderr=subprocess.DEVNULL)
        ip = output.decode().strip().split("\n")[0]
        report("dns_response_ip", ip)
    except Exception as e:
        logging.error("DNS lookup error: %s", e)

def dns_resolution_ms():
    try:
        t1 = time.time()
        socket.gethostbyname("google.com")
        elapsed = (time.time() - t1) * 1000
        report("dns_resolution_ms", round(elapsed, 2))
    except Exception as e:
        logging.error("DNS resolution timing error: %s", e)

def gateway_reachable():
    try:
        gw = subprocess.check_output("ip route | grep default | awk '{print $3}'", shell=True).decode().strip()
        output = subprocess.check_output(["ping", "-c", "1", "-W", "1", gw], stderr=subprocess.DEVNULL)
        report("gateway_reachable", 1 if "1 received" in output.decode() else 0)
    except Exception as e:
        logging.error("Gateway reachability error: %s", e)
        report("gateway_reachable", 0)

def multi_ping():
    targets = {
        "ping_gateway_ms": subprocess.getoutput("ip route | grep default | awk '{print $3}'").strip(),
        "ping_google_ms": "8.8.8.8",
        "ping_cloudflare_ms": "1.1.1.1"
    }
    for metric, host in targets.items():
        try:
            # a few packets, so one lost reply doesn't leave a hole in the chart; no reply at all still does
            out = subprocess.check_output(["ping", "-c", "3", "-i", "0.2", "-W", "1", "-q", host], stderr=subprocess.DEVNULL)
            ms = pingutil.parse_ping_summary(out.decode())[1]
            if ms is not None:
                report(metric, round(ms, 2))
        except Exception as e:
            logging.error("Ping %s error: %s", host, e)

def public_ip_location():
    try:
        response = requests.get("https://ipinfo.io/json", timeout=3)
        data = response.json()
        loc = f'{data.get("city", "")}, {data.get("region", "")}, {data.get("country", "")}'
        report("public_ip_location", loc)
        if data.get("org"):
            report("isp_org", data["org"].replace('"', ''))
    except Exception as e:
        logging.error("IP location error: %s", e)

def get_public_ip():
    try:
        ip = requests.get("https://api.ipify.org", timeout=3).text.strip()
        report("public_ip", ip)
        state_path = config.state_file("public_ip.json")
        try:
            with open(state_path) as f:
                previous = json.load(f).get(get_network_id())
        except (OSError, ValueError):
            previous = None
        if previous and previous != ip:
            events.record("ip_change", "Public IP address changed", f"{previous} -> {ip}", "info")
        if previous != ip:
            try:
                with open(state_path) as f:
                    allips = json.load(f)
            except (OSError, ValueError):
                allips = {}
            allips[get_network_id()] = ip
            with open(state_path, "w") as f:
                json.dump(allips, f)
    except Exception as e:
        logging.error("Public IP fetch error: %s", e)

def http_check():
    # App-layer reachability: ICMP ping can succeed while actual HTTP traffic
    # is broken or deprioritized by the ISP, so this checks a real request too.
    try:
        t1 = time.time()
        resp = requests.get("https://www.google.com/generate_204", timeout=5)
        elapsed = (time.time() - t1) * 1000
        report("http_check_up", 1 if resp.status_code in (200, 204) else 0)
        report("http_check_ms", round(elapsed, 2))
    except Exception as e:
        logging.error("HTTP check error: %s", e)
        report("http_check_up", 0)

def main():
    config.setup_logging("net_advanced")
    get_public_ip()
    dns_response_ip()
    dns_resolution_ms()
    traceroute_hops()
    ping_jitter_and_loss()
    multi_ping()
    gateway_reachable()
    public_ip_location()
    http_check()

if __name__ == "__main__":
    main()
