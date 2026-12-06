
import json
import subprocess
import statistics
import threading
import time
import requests
import config
from network_id import get_network_id

hostname = config.HOSTNAME
influx_url = config.INFLUX_WRITE_URL
BUFFERBLOAT_PING_TARGET = config.PING_TARGET
_network_id = None

def report(metric, value):
    global _network_id
    if _network_id is None:
        _network_id = get_network_id()
    data = f"{metric},host={hostname},network_id={_network_id} value={value}"
    requests.post(influx_url, data=data)

def ping_once(target=BUFFERBLOAT_PING_TARGET, timeout=1):
    try:
        out = subprocess.run(
            ["ping", "-c", "1", "-W", str(timeout), target],
            capture_output=True, text=True, timeout=timeout + 1,
        )
        line = [l for l in out.stdout.split("\n") if "time=" in l]
        return float(line[0].split("time=")[1].split(" ms")[0]) if line else None
    except Exception:
        return None

def sample_baseline(n=5):
    samples = [rtt for rtt in (ping_once() for _ in range(n)) if rtt is not None]
    return statistics.mean(samples) if samples else None

def sample_during(stop_event, results, interval=0.5):
    # Runs in a background thread while the speedtest subprocess saturates
    # the connection, so "loaded" latency samples overlap with real load
    # instead of needing a second, separate saturating test.
    while not stop_event.is_set():
        rtt = ping_once(timeout=1)
        if rtt is not None:
            results.append(rtt)
        time.sleep(interval)

def run_speedtest():
    idle_ms = sample_baseline()

    loaded_samples = []
    stop_event = threading.Event()
    sampler = threading.Thread(target=sample_during, args=(stop_event, loaded_samples))
    sampler.start()

    try:
        result = subprocess.run(
            [config.SPEEDTEST_BIN, "--accept-license", "--accept-gdpr", "-f", "json"],
            capture_output=True,
            text=True,
            timeout=60
        )
        data = json.loads(result.stdout)

        ping = round(data["ping"]["latency"], 2)
        download = round(data["download"]["bandwidth"] / 125000, 2)
        upload = round(data["upload"]["bandwidth"] / 125000, 2)

        report("speedtest_ping_ms", ping)
        report("speedtest_download_mbps", download)
        report("speedtest_upload_mbps", upload)

        print(f"Ping: {ping} ms | Download: {download} Mbps | Upload: {upload} Mbps")

    except Exception as e:
        print(f"Speedtest error: {e}")
    finally:
        stop_event.set()
        sampler.join(timeout=5)

    if idle_ms is not None:
        report("bufferbloat_idle_ms", round(idle_ms, 2))
    if loaded_samples:
        loaded_ms = statistics.mean(loaded_samples)
        report("bufferbloat_loaded_ms", round(loaded_ms, 2))
        if idle_ms is not None:
            report("bufferbloat_increase_ms", round(loaded_ms - idle_ms, 2))
        print(f"Bufferbloat: idle {idle_ms and round(idle_ms, 1)} ms -> loaded {round(loaded_ms, 1)} ms")

if __name__ == "__main__":
    run_speedtest()
