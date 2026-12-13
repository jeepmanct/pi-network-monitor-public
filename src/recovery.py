#!/usr/bin/env python3
"""Automatic router restart through a smart plug. OFF by default.

When an outage has lasted `after_min` minutes and the diagnosis says the router (or the provider side, where restarting the
router/modem is the usual fix) is stuck, switch the plug off, wait, and switch it on again. Guarded by a cool-down and a daily
limit so it can never loop, and only plug addresses on your own network are accepted.

Plug commands are plain URLs, e.g. for a Tasmota plug:
    off_url  http://192.168.1.60/cm?cmnd=Power%20Off
    on_url   http://192.168.1.60/cm?cmnd=Power%20On
"""
import ipaddress
import json
import logging
import os
import time
from urllib.parse import urlparse

import requests

import config
import events
import outage_diag
import netsetup

FILE = config.DATA_DIR / "recovery.json"
DEFAULTS = {"enabled": False, "after_min": 10, "on_provider": True, "off_url": "", "on_url": "", "off_seconds": 10,
            "cooldown_min": 30, "max_per_day": 3}


def _read():
    try:
        with open(FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _write(data):
    tmp = f"{FILE}.tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, FILE)


def url_ok(url):
    """http(s) to a device on your own network: a private/link-local address or a short local hostname. Blocks pointing it at the internet."""
    if not url:
        return True
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        return False
    try:
        ip = ipaddress.ip_address(p.hostname)
        return ip.is_private or ip.is_link_local
    except ValueError:
        h = p.hostname.lower()
        return "." not in h or h.endswith((".local", ".lan", ".home", ".internal"))


def get():
    data = _read()
    s = dict(DEFAULTS, **{k: v for k, v in data.items() if k in DEFAULTS})
    s["log"] = data.get("log", [])[-10:]
    s["configured"] = bool(s["off_url"] and s["on_url"])
    return s


def save(changes):
    data = _read()
    for k in ("off_url", "on_url"):
        if k in changes:
            if not url_ok(str(changes[k]).strip()):
                raise ValueError(f"{k} must be an http(s) address of a device on your own network")
            data[k] = str(changes[k]).strip()
    for k, lo, hi in (("after_min", 3, 240), ("off_seconds", 3, 120), ("cooldown_min", 5, 1440), ("max_per_day", 1, 10)):
        if k in changes:
            data[k] = max(lo, min(hi, int(float(changes[k]))))
    for k in ("enabled", "on_provider"):
        if k in changes:
            data[k] = bool(changes[k])
    _write(data)
    return get()


def power_cycle(reason="manual", now=None, http=requests.get, sleep=time.sleep):
    s = get()
    if not s["configured"]:
        raise RuntimeError("set the plug's off and on addresses first")
    now = now or time.time()
    http(s["off_url"], timeout=8).raise_for_status()
    sleep(s["off_seconds"])
    http(s["on_url"], timeout=8).raise_for_status()
    data = _read()
    data["log"] = (data.get("log") or [])[-49:] + [{"t": now, "reason": reason}]
    _write(data)
    events.record("recovery", f"{netsetup.words().Gw} restarted", f"Power-cycled through the smart plug ({reason}).", "warning", influx=False)
    logging.info("%s power-cycled (%s)", netsetup.words().gw, reason)
    return {"status": "success", "output": f"{netsetup.words().Gw} power was cycled."}


def maybe_cycle(now=None, **kw):
    """Called every minute. Returns True if it restarted the router."""
    s = get()
    if not (s["enabled"] and s["configured"]):
        return False
    now = now or time.time()
    out = outage_diag.current_outage()
    if not out or now - out["since"] < s["after_min"] * 60:
        return False
    if out["cause"] not in (("router", "provider") if s["on_provider"] else ("router",)):
        return False
    full = _read().get("log", [])
    if full and now - full[-1]["t"] < s["cooldown_min"] * 60:
        return False
    if sum(1 for e in full if now - e["t"] < 86400) >= s["max_per_day"]:
        return False
    power_cycle(reason=f"outage lasted {int((now - out['since']) // 60)} min, cause: {out['cause']}", now=now, **kw)
    return True
