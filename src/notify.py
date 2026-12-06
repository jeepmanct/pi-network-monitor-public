#!/usr/bin/env python3
"""Push notifications through ntfy (https://ntfy.sh), alongside email.

Settings (netmon.conf):
  NTFY_SERVER   default https://ntfy.sh   (or your own ntfy server)
  NTFY_TOPIC    the topic your phone subscribes to; anyone who knows it can read
                AND post to it, so use a long random one (netmon notify-setup makes one)
  NTFY_TOKEN    optional access token, for a protected topic or server
  NTFY_EVENTS   comma list of events to push; default "outage,new_device"

Notifications pass through the ntfy server and contain the network name and
short descriptions of the event (never passwords).
"""
import sys

import requests

import config

SERVER = config.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
TOPIC = config.get("NTFY_TOPIC", "")
TOKEN = config.get("NTFY_TOKEN", "")
ACTION_URL = config.get("ACTION_URL", "").rstrip("/")          # the API as your phone reaches it (e.g. over Tailscale); enables buttons
DASHBOARD_URL = config.get("DASHBOARD_URL", "").rstrip("/")
EVENTS = {e.strip() for e in config.get("NTFY_EVENTS", "outage,new_device").split(",") if e.strip()}


def configured():
    return bool(TOPIC)


def wants(event):
    return configured() and event in EVENTS


def action_buttons(rule_id=None, base=None, dashboard=None):
    """ntfy action buttons: snooze, acknowledge and open the dashboard. Empty unless ACTION_URL is set, because the phone has to be
    able to reach the API (over Tailscale no login is needed; on a plain LAN the buttons would be refused)."""
    base, dashboard = (ACTION_URL if base is None else base), (DASHBOARD_URL if dashboard is None else dashboard)
    if not base:
        return []
    from urllib.parse import quote
    post = {"action": "http", "method": "POST", "headers": {"Content-Type": "application/json"}, "clear": True}
    out = [dict(post, label="Snooze 1 h", url=f"{base}/alerts/snooze", body='{"minutes": 60}')]
    if rule_id:
        out.append(dict(post, label="Acknowledge", url=f"{base}/alerts/ack/{quote(rule_id, safe='')}", body="{}"))
    if dashboard:
        out.append({"action": "view", "label": "Open dashboard", "url": dashboard})
    return out[:3]


def send(title, message, priority=3, tags=None, actions=None):
    """priority 1-5 (3 = default, 4 = high, 5 = urgent). Raises on failure."""
    if not configured():
        raise RuntimeError("ntfy is not set up (no NTFY_TOPIC). Run: netmon notify-setup")
    try:
        import mailer
        tag = mailer.location_tag()
    except Exception:
        tag = None
    headers = {"Authorization": f"Bearer {TOKEN}"} if TOKEN else {}
    payload = {"topic": TOPIC, "title": f"[{tag}] {title}" if tag else title,
               "message": message, "priority": priority, "tags": tags or []}
    if actions:
        payload["actions"] = actions
    r = requests.post(SERVER + "/", headers=headers, timeout=10, json=payload)
    r.raise_for_status()


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "test":
        send("Test notification", "If you can read this on your phone, push alerts are working.", 3, ["white_check_mark"])
        print(f"sent to {SERVER}/{TOPIC}")
    else:
        print(__doc__)
