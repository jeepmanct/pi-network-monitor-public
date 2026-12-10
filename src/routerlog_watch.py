#!/usr/bin/env python3
"""Watches the router log link, once a minute.

When the Router Wi-Fi setup is on (see wifilog.py) this checks that the Pi is joined and the router answers over Wi-Fi,
reconnects when it is not, and puts the drop and the recovery on the Timeline. The phone alerts are ordinary alert
rules that read what is measured here: `link_down_minutes` and `silent_minutes`.
"""
import json
import logging
import os
import subprocess
import time
from datetime import datetime

import config
import events
import router_log
import wifilog

STATE = config.state_file("router_wifi_watch.json")
FAILS_BEFORE_ACTION = 2          # one missed check is routine on Wi-Fi
RETRY_S = 300
STALE_S = 600                    # a watcher that stopped running must not leave "down" standing


def _load():
    try:
        with open(STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save(state):
    tmp = f"{STATE}.tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE)


def reaches(device, address):
    try:
        return subprocess.run(["ping", "-c", "3", "-i", "0.5", "-W", "2", "-I", device, address],
                              capture_output=True, timeout=15).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def healthy(status, ping=reaches):
    address = status["router"] or status["gateway"]
    return status["connected"] and (not address or ping(status["device"], address))


def check(now=None, ping=reaches):
    now = now or time.time()
    if wifilog.busy():                       # the page is changing the Wi-Fi; do not get in its way
        return
    status, state = wifilog.status(), _load()
    watched = bool(status["device"] and status["ssid"] and not status["internet_on_wifi"] and wifilog.enabled())
    if watched and not healthy(status, ping):
        state.setdefault("down_since", now)
        state["fails"] = state.get("fails", 0) + 1
        if state["fails"] == FAILS_BEFORE_ACTION:
            events.record("router_wifi", "Router Wi-Fi link lost", "Router log lines are not arriving. Trying to reconnect.", "warning")
        if state["fails"] >= FAILS_BEFORE_ACTION and now - state.get("last_try", 0) >= RETRY_S:
            state["last_try"] = now
            try:
                if healthy(wifilog.reconnect(only_if_enabled=True), ping):
                    _recovered(state, now)
            except wifilog.WifiError as e:
                logging.warning("Router Wi-Fi reconnect failed: %s", e)
    elif watched:
        _recovered(state, now)
    else:
        _clear(state)
    off_at = _load().get("off_at")          # a Turn off may have happened while this check was pinging
    if off_at:
        state["off_at"] = off_at
    state["saved"] = now
    _save(state)


def _clear(state):
    for key in ("down_since", "fails", "last_try"):
        state.pop(key, None)


def _recovered(state, now):
    if state.get("fails", 0) >= FAILS_BEFORE_ACTION:
        minutes = max(1, round((now - state["down_since"]) / 60))
        events.record("router_wifi", "Router Wi-Fi link restored",
                      f"The link was down for about {minutes} min. Router log lines from that time are missing.", "info")
    _clear(state)


def link_down_minutes(now=None):
    now = now or time.time()
    state = _load()
    if state.get("fails", 0) < FAILS_BEFORE_ACTION or now - state.get("saved", 0) > STALE_S:
        return 0
    return int((now - state["down_since"]) / 60)


def silent_minutes(net_id, now=None):
    """Minutes since the router last sent a line here. 0 when that says nothing: no lines at this location yet, the
    Wi-Fi link is down (its own alert), or the link was turned off on purpose and nothing has arrived since."""
    now = now or time.time()
    tail = router_log.Store().tail(1)
    if not tail or link_down_minutes(now):
        return 0
    try:
        when, line_net = tail[0].split("\t")[:2]
        last = datetime.fromisoformat(when).timestamp()
    except ValueError:
        return 0
    if line_net != net_id or last <= _load().get("off_at", 0):
        return 0
    return int((now - last) / 60)


def turned_off(now=None):
    """Remember a deliberate Turn off, so the quiet that follows raises no alert."""
    _save({**_load(), "off_at": now or time.time()})


if __name__ == "__main__":
    config.setup_logging("routerlog_watch")
    check()
