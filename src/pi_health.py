#!/usr/bin/env python3
"""Health of the Pi running the monitor - the thing most likely to take the
monitor itself down. Records:

  pi_undervoltage_now / _since_boot     power supply sagging below ~4.63 V
  pi_freq_capped_now / _since_boot      CPU clock capped (usually power or heat)
  pi_throttled_now / _since_boot        CPU actually throttled
  pi_soft_temp_limit_now / _since_boot  soft temperature limit active
  cpu_freq_mhz                          current CPU clock
  sd_written_mb_per_hour                write volume to the SD card (wear indicator)
  sd_io_errors_24h                      kernel-logged SD/filesystem errors, last 24 h
  rootfs_readonly                       1 if Linux remounted / read-only (SD failing)

Power and throttle flags come from the Raspberry Pi firmware (`vcgencmd`) and
are skipped on other hardware. Needs no root.
"""
import json
import logging
import re
import subprocess
import time

import psutil
import requests

import config
import events
from network_id import get_network_id

influx_url = config.INFLUX_WRITE_URL
STATE = config.state_file("pi_health.json")
BLOCK_DEV = config.get("SD_DEVICE", "mmcblk0")

THROTTLE_BITS = {
    "pi_undervoltage_now": 0, "pi_freq_capped_now": 1, "pi_throttled_now": 2, "pi_soft_temp_limit_now": 3,
    "pi_undervoltage_since_boot": 16, "pi_freq_capped_since_boot": 17,
    "pi_throttled_since_boot": 18, "pi_soft_temp_since_boot": 19,
}


def throttle_flags():
    try:
        out = subprocess.check_output(["vcgencmd", "get_throttled"], text=True, timeout=5)
        raw = int(re.search(r"0x([0-9a-fA-F]+)", out).group(1), 16)
    except Exception:
        return {}
    return {name: (raw >> bit) & 1 for name, bit in THROTTLE_BITS.items()}


def sd_written_bytes():
    try:
        with open(f"/sys/block/{BLOCK_DEV}/stat") as f:
            return int(f.read().split()[6]) * 512
    except (OSError, IndexError, ValueError):
        return None


def sd_write_rate(now):
    """MB/hour since the previous sample (None on first run or after a reboot)."""
    written = sd_written_bytes()
    if written is None:
        return None
    try:
        with open(STATE) as f:
            prev = json.load(f)
    except (OSError, ValueError):
        prev = None
    with open(STATE, "w") as f:
        json.dump({"time": now, "written": written}, f)
    if not prev or written < prev["written"] or now <= prev["time"]:
        return None
    return round((written - prev["written"]) / 1e6 / ((now - prev["time"]) / 3600), 1)


def io_errors_24h():
    try:
        out = subprocess.run(["journalctl", "-k", "--since", "24 hours ago", "--no-pager", "-q"],
                             capture_output=True, text=True, timeout=20).stdout
    except Exception:
        return None
    pat = re.compile(r"(mmc\S*:.*(error|timeout|fail|retry))|(I/O error)|(EXT4-fs.*error)|(Buffer I/O error)", re.I)
    return sum(1 for line in out.splitlines() if pat.search(line))


def rootfs_readonly():
    try:
        with open("/proc/mounts") as f:
            for line in f:
                dev, mnt, _, opts = line.split()[:4]
                if mnt == "/":
                    return 1 if "ro" in opts.split(",") else 0
    except OSError:
        pass
    return None


def check_reboot():
    """Record an event when the Pi has restarted since the last run."""
    boot = int(psutil.boot_time())
    path = config.state_file("boot_time.json")
    try:
        with open(path) as f:
            previous = json.load(f).get("boot")
    except (OSError, ValueError):
        previous = None
    if previous is not None and abs(boot - previous) > 60:
        events.record("reboot", "The Pi restarted", f"Booted at {time.strftime('%Y-%m-%d %H:%M', time.localtime(boot))}.", "info",
                      key=f"boot-{boot}")
    with open(path, "w") as f:
        json.dump({"boot": boot}, f)


def main():
    config.setup_logging("pi_health")
    now = time.time()
    check_reboot()
    metrics = dict(throttle_flags())
    freq = psutil.cpu_freq()
    if freq:
        metrics["cpu_freq_mhz"] = round(freq.current)
    for name, value in (("sd_written_mb_per_hour", sd_write_rate(now)),
                        ("sd_io_errors_24h", io_errors_24h()),
                        ("rootfs_readonly", rootfs_readonly())):
        if value is not None:
            metrics[name] = value
    base = f"host={config.HOSTNAME},network_id={get_network_id()}"
    try:
        requests.post(influx_url, data="\n".join(f"{k},{base} value={v}" for k, v in metrics.items()), timeout=5)
    except Exception as e:
        logging.error("Failed to write health metrics: %s", e)
    problems = [k for k, v in metrics.items() if v and (k.endswith("_now") or k in ("rootfs_readonly",) or (k == "sd_io_errors_24h"))]
    logging.info("health: %s", metrics)
    print(metrics)
    if problems:
        print("ATTENTION:", ", ".join(problems))


if __name__ == "__main__":
    main()
