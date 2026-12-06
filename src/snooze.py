#!/usr/bin/env python3
"""Snooze: mute notifications for a while (e.g. while you reboot the router).

While snoozed, warnings and outage/new-device messages are held back;
critical alerts (SD-card failure, monitor stopped reporting) always come
through. Alerts still firing when the snooze ends are announced then.

    snooze.py 2h | 90m | off | status
"""
import json
import os
import re
import sys
import time

import config
import events

FILE = config.DATA_DIR / "snooze.json"
MAX_MINUTES = 7 * 24 * 60


def until(now=None):
    """Epoch seconds the snooze ends, or None if not snoozed."""
    try:
        with open(FILE) as f:
            t = float(json.load(f).get("until", 0))
    except (OSError, ValueError, TypeError):
        return None
    return t if t > (now or time.time()) else None


def active(now=None):
    return until(now) is not None


def set_minutes(minutes, now=None):
    """Snooze for `minutes` (0 cancels). Returns the end time or None."""
    minutes = max(0, min(float(minutes), MAX_MINUTES))
    if minutes == 0:
        if until():
            events.record("snooze", "Snooze cancelled", "", "info", influx=False)
        try:
            os.remove(FILE)
        except OSError:
            pass
        return None
    end = (now or time.time()) + minutes * 60
    events.record("snooze", "Notifications snoozed", f"For {minutes:.0f} minutes.", "info", influx=False)
    tmp = f"{FILE}.tmp"
    with open(tmp, "w") as f:
        json.dump({"until": end}, f)
    os.replace(tmp, FILE)
    return end


def parse_duration(text):
    """'90m', '2h', '1d', '45' (minutes) -> minutes."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([mhd]?)\s*", text.lower())
    if not m:
        raise ValueError("use a duration like 30m, 2h or 1d")
    return float(m.group(1)) * {"": 1, "m": 1, "h": 60, "d": 1440}[m.group(2)]


if __name__ == "__main__":
    arg = sys.argv[1] if len(sys.argv) > 1 else "status"
    if arg == "status":
        u = until()
        print(f"snoozed until {time.strftime('%Y-%m-%d %H:%M', time.localtime(u))}" if u else "not snoozed")
    elif arg in ("off", "cancel", "0"):
        set_minutes(0)
        print("snooze cancelled")
    else:
        end = set_minutes(parse_duration(arg))
        print(f"snoozed until {time.strftime('%Y-%m-%d %H:%M', time.localtime(end))} (critical alerts still come through)")
