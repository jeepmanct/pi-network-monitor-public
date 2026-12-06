#!/usr/bin/env python3
"""Notices when the Pi lands on a different network (you moved it) and deals with it:

  * records a "network_change" event on the Timeline
  * tells you (push/email): a brand-new location asks you to name it, a known one says welcome back
  * clears per-location transient state (an outage in progress, alerts firing at the old place)

Called every minute from netcheck.py; does nothing unless the network id changed.
"""
import json
import logging
import os
import time

import config
import events
from network_id import get_network_id, list_networks

STATE = config.state_file("network_change.json")
NEW_WITHIN_SECONDS = 15 * 60          # registered this recently = first time this location is seen


def _read():
    try:
        with open(STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _write(data):
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, STATE)


def describe(net_id):
    nets = {n["id"]: n for n in list_networks()}
    return nets.get(net_id, {}).get("label") or net_id


def is_new_location(net_id, now=None):
    now = now or time.time()
    info = next((n for n in list_networks() if n["id"] == net_id), None)
    return bool(info) and now - (info.get("first_seen") or 0) < NEW_WITHIN_SECONDS


def check(now=None, announce=True):
    """Returns the change as a dict, or None if the Pi is still on the same network."""
    now = now or time.time()
    nid = get_network_id()
    if nid == "unknown":
        return None                    # can't tell where we are right now; don't guess
    st = _read()
    prev = st.get("id")
    if prev == nid:
        return None
    _write({"id": nid, "since": now, "previous": prev})
    if prev is None:
        return None                    # first run on this install: nothing changed, just learn where we are
    new = is_new_location(nid, now)
    label = describe(nid)
    unnamed = label == nid
    if new:
        title = "Moved to a new network"
        body = (f"The monitor is now on a network it hasn't seen before ({nid}). Name this location on the Locations page "
                f"so alerts, reports and email subjects say where it is. Plan speed, LAN test and other settings are separate "
                f"here and start empty; history for your other locations is kept apart.")
    else:
        title = f"Back on {label}" if not unnamed else "Moved to a known network"
        body = f"The monitor is now on '{label}' (previously {describe(prev)}). Its own history and settings apply again."
    try:
        import weather
        body += " " + weather.new_location_note(nid)
    except Exception as e:
        logging.error("Could not set up the weather log for the new location: %s", e)
    events.record("network_change", title, body, "warning" if new else "info", network_id=nid, key=f"netchange-{nid}-{int(now // 60)}")
    # per-location transient state must not leak across locations
    for path in (config.state_file("outage_diag.json"), config.state_file("net_down_start.txt")):
        try:
            os.remove(path)
        except OSError:
            pass
    if announce:
        try:
            import alerts
            alerts.deliver(title, body, "warning" if new else "info")
        except Exception as e:
            logging.error("Could not announce the network change: %s", e)
    return {"from": prev, "to": nid, "new": new, "label": label}


if __name__ == "__main__":
    config.setup_logging("network_change")
    print(check() or f"still on {describe(get_network_id())}")
