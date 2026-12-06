#!/usr/bin/env python3
import os, psutil, requests, logging, time, json
import config
from network_id import get_network_id

NET_IFACE = config.NET_IFACE
NET_STATE_FILE = config.state_file("net_io_state.json")

influx_url = config.INFLUX_WRITE_URL
hostname = config.HOSTNAME
_network_id = None

config.setup_logging("sys_monitor")

def report(metric, value):
    global _network_id
    if _network_id is None:
        _network_id = get_network_id()
    data = f"{metric},host={hostname},network_id={_network_id} value={value}"
    try:
        requests.post(influx_url, data=data, timeout=3)
        logging.info("Logged metric: %s = %s", metric, value)
    except Exception as e:
        logging.error("Failed to send metric %s: %s", metric, e)

def get_cpu_temp():
    try:
        with open("/sys/class/thermal/thermal_zone0/temp", "r") as f:
            temp_c = int(f.read()) / 1000.0
            report("cpu_temp_c", round(temp_c, 2))
    except Exception as e:
        logging.error("CPU temp read failed: %s", e)

def get_cpu_load():
    try:
        load = os.getloadavg()[0] / os.cpu_count() * 100
        report("cpu_load_percent", round(load, 1))
    except Exception as e:
        logging.error("CPU load read failed: %s", e)

def get_ram_usage():
    try:
        ram = psutil.virtual_memory()
        report("ram_usage_percent", round(ram.percent, 1))
    except Exception as e:
        logging.error("RAM usage read failed: %s", e)

def get_disk_free():
    try:
        usage = psutil.disk_usage('/')
        report("disk_free_percent", round(usage.free / usage.total * 100, 1))
        report("disk_free_gb", round(usage.free / (1024 ** 3), 2))
    except Exception as e:
        logging.error("Disk usage read failed: %s", e)

def get_swap_usage():
    try:
        swap = psutil.swap_memory()
        report("swap_usage_percent", round(swap.percent, 1))
    except Exception as e:
        logging.error("Swap usage read failed: %s", e)

def get_uptime():
    try:
        report("uptime_seconds", round(time.time() - psutil.boot_time()))
    except Exception as e:
        logging.error("Uptime read failed: %s", e)

def get_network_throughput():
    # Interface byte counters are cumulative since boot, so this derives a
    # rate by diffing against the previous sample rather than reporting a
    # running total. First run after boot/state-loss just seeds the file.
    try:
        counters = psutil.net_io_counters(pernic=True).get(NET_IFACE)
        if not counters:
            return
        now = time.time()
        sample = {"time": now, "bytes_sent": counters.bytes_sent, "bytes_recv": counters.bytes_recv}
        if os.path.exists(NET_STATE_FILE):
            with open(NET_STATE_FILE) as f:
                prev = json.load(f)
            dt = now - prev["time"]
            if dt > 0 and sample["bytes_sent"] >= prev["bytes_sent"] and sample["bytes_recv"] >= prev["bytes_recv"]:
                tx_mbps = (sample["bytes_sent"] - prev["bytes_sent"]) * 8 / dt / 1_000_000
                rx_mbps = (sample["bytes_recv"] - prev["bytes_recv"]) * 8 / dt / 1_000_000
                report("net_tx_mbps", round(tx_mbps, 3))
                report("net_rx_mbps", round(rx_mbps, 3))
        with open(NET_STATE_FILE, "w") as f:
            json.dump(sample, f)
    except Exception as e:
        logging.error("Network throughput read failed: %s", e)

def main():
    get_cpu_temp()
    get_cpu_load()
    get_ram_usage()
    get_disk_free()
    get_swap_usage()
    get_uptime()
    get_network_throughput()

if __name__ == "__main__":
    main()
