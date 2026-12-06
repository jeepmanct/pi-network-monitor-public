#!/usr/bin/env python3
"""Tells "the Pi lost power" apart from "the internet went down".

When the Pi is unplugged, netcheck simply stops running: nothing is logged, and
the gap used to look like nothing happened. Worse, if the internet was already
down at that moment, the "down since" marker survived the power cut, so the
outage was later credited with all the time the Pi was switched off.

netcheck calls beat() every run. On the first run after a reboot, startup_check()
compares the last heartbeat with the new boot time and returns how long the Pi
was off, so netcheck can

  * record a "power" event and a pi_power_off_seconds metric (power cut vs. restart), and
  * close any outage that was open at the last heartbeat instead of stretching it.

Honest limit: the Pi can't tell a power cut from a deliberate shutdown, so the
event says "power loss or shutdown". Restarts shorter than MIN_OFF_SECONDS are
treated as ordinary reboots (pi_health already records those).
"""
import json
import os
import subprocess
import time

import config

HEARTBEAT = config.state_file("netcheck_heartbeat.json")
MIN_OFF_SECONDS = 180        # shorter than this is a reboot, not a power loss
BOOT_TOLERANCE = 60          # boot_time() wobbles by a few seconds when the clock is stepped


def _boot_time():
    import psutil
    return float(psutil.boot_time())


def clock_synced():
    """False while the clock is still the stale value restored at boot (a Pi has no battery clock).
    Measuring the off-time before NTP has synced would give nonsense, so callers wait."""
    try:
        out = subprocess.check_output(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                                      stderr=subprocess.DEVNULL, timeout=5).decode().strip()
        return out != "no"
    except Exception:
        return True              # no timedatectl: assume the clock is fine rather than never reporting


def _read():
    try:
        with open(HEARTBEAT) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def beat(now=None, boot=None):
    now = now or time.time()
    boot = _boot_time() if boot is None else boot
    tmp = HEARTBEAT + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"t": now, "boot": boot}, f)
    os.replace(tmp, HEARTBEAT)


def assess(heartbeat, boot):
    """Pure logic. `heartbeat` is the last saved {"t", "boot"} (or None), `boot` the current boot time.
    Returns None if the Pi has not rebooted since the heartbeat, otherwise
    {"last_seen", "boot", "off_seconds", "power_loss"}."""
    if not heartbeat or "t" not in heartbeat:
        return None
    if abs(boot - heartbeat.get("boot", boot)) <= BOOT_TOLERANCE:
        return None
    off = max(0.0, boot - heartbeat["t"])
    return {"last_seen": heartbeat["t"], "boot": boot, "off_seconds": off, "power_loss": off >= MIN_OFF_SECONDS}


def startup_check(now=None):
    """Call at the start of every netcheck run. Returns assess()'s result once, on the first run
    after a reboot (None otherwise, and None while the clock hasn't synced yet), and saves a heartbeat."""
    if not clock_synced():
        return None              # keep the old heartbeat so the gap is measured once the clock is right
    now = now or time.time()
    boot = _boot_time()
    result = assess(_read(), boot)
    beat(now, boot)
    return result


def describe(off_seconds):
    mins = off_seconds / 60
    span = f"{mins:.0f} minutes" if mins >= 2 else f"{off_seconds:.0f} seconds"
    if mins >= 120:
        span = f"{mins / 60:.1f} hours"
    return span
