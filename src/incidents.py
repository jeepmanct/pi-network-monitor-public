#!/usr/bin/env python3
"""Incidents and the ticket log. An incident is a period when your service was
bad ("Tuesday evening: constant drops"). Attach the provider contacts you make
(rep, ticket number, what they promised, when to follow up) and notes, then
export a case file (case.py) with everything the monitor measured in that window.

Stored in data/incidents.json. Long outages create an incident automatically
(AUTO_OUTAGE_SECONDS) so the evidence is captured while it is fresh.
"""
import fcntl
import json
import os
import time
from contextlib import contextmanager
from datetime import datetime

import config
from network_id import as_ids, get_network_id

FILE = config.DATA_DIR / "incidents.json"
AUTO_OUTAGE_SECONDS = 600
CHANNELS = ("phone", "chat", "email", "in person", "other")


@contextmanager
def _locked():
    with open(f"{FILE}.lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _load():
    try:
        with open(FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def _save(items):
    tmp = f"{FILE}.tmp"
    with open(tmp, "w") as f:
        json.dump(items, f, indent=1)
    os.replace(tmp, FILE)


def parse_time(value):
    """Epoch seconds from an epoch number or an ISO string (local time unless it ends in Z / has an offset)."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    try:
        return float(s)
    except ValueError:
        pass
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return (dt if dt.tzinfo else dt.astimezone()).timestamp() if dt.tzinfo is None else dt.timestamp()


def _clean(text, limit):
    return str(text or "").strip()[:limit]


def create(title, start, end=None, network_id=None, source="manual", key=None, note=""):
    title, start, end = _clean(title, 200), parse_time(start), parse_time(end)
    if not title:
        raise ValueError("an incident needs a title")
    if start is None:
        raise ValueError("an incident needs a start time")
    if end is not None and end < start:
        raise ValueError("the end must be after the start")
    with _locked():
        items = _load()
        if key and any(i.get("key") == key for i in items):
            return next(i for i in items if i.get("key") == key)
        inc = {"id": f"inc-{int(time.time())}-{len(items) + 1}", "network_id": network_id or get_network_id(), "title": title,
               "created": time.time(), "start": start, "end": end, "status": "open", "source": source, "notes": [], "contacts": []}
        if key:
            inc["key"] = key
        if note:
            inc["notes"].append({"t": time.time(), "text": _clean(note, 4000)})
        items.append(inc)
        _save(items)
        return inc


def get(incident_id):
    return next((i for i in _load() if i["id"] == incident_id), None)


def list_all(network_id=None):
    items = [i for i in _load() if network_id is None or i.get("network_id") in (None, *as_ids(network_id))]
    items.sort(key=lambda i: (i["status"] != "open", -i["start"]))
    return items


def _mutate(incident_id, fn):
    with _locked():
        items = _load()
        inc = next((i for i in items if i["id"] == incident_id), None)
        if inc is None:
            raise KeyError(incident_id)
        fn(inc)
        _save(items)
        return inc


def update(incident_id, title=None, status=None, start=None, end=None, clear_end=False):
    def apply(inc):
        if title is not None:
            inc["title"] = _clean(title, 200) or inc["title"]
        if status is not None:
            if status not in ("open", "resolved"):
                raise ValueError("status must be open or resolved")
            inc["status"] = status
        if start is not None:
            inc["start"] = parse_time(start)
        if end is not None:
            inc["end"] = parse_time(end)
        if clear_end:
            inc["end"] = None
        if inc["end"] is not None and inc["end"] < inc["start"]:
            raise ValueError("the end must be after the start")
    return _mutate(incident_id, apply)


def add_note(incident_id, text):
    text = _clean(text, 4000)
    if not text:
        raise ValueError("note is empty")
    return _mutate(incident_id, lambda inc: inc["notes"].append({"t": time.time(), "text": text}))


def add_contact(incident_id, channel="phone", rep="", ticket="", outcome="", followup=None, when=None):
    """Log one contact with the provider. `followup` (epoch/ISO) schedules a reminder."""
    channel = channel if channel in CHANNELS else "other"
    follow = parse_time(followup)

    def apply(inc):
        inc["contacts"].append({"t": parse_time(when) or time.time(), "channel": channel, "rep": _clean(rep, 100), "ticket": _clean(ticket, 100),
                                "outcome": _clean(outcome, 2000), "followup": follow, "followup_done": False, "reminded": False})
    return _mutate(incident_id, apply)


def mark_followup_done(incident_id, index, done=True):
    def apply(inc):
        inc["contacts"][index]["followup_done"] = bool(done)
    return _mutate(incident_id, apply)


def delete(incident_id):
    with _locked():
        items = _load()
        kept = [i for i in items if i["id"] != incident_id]
        if len(kept) == len(items):
            raise KeyError(incident_id)
        _save(kept)


def due_followups(now=None):
    """[(incident, contact_index)] whose follow-up date has passed, not done and not yet reminded."""
    now = now or time.time()
    out = []
    for inc in _load():
        if inc["status"] != "open":
            continue
        for idx, c in enumerate(inc["contacts"]):
            if c.get("followup") and c["followup"] <= now and not c.get("followup_done") and not c.get("reminded"):
                out.append((inc, idx))
    return out


def mark_reminded(incident_id, index):
    return _mutate(incident_id, lambda inc: inc["contacts"][index].__setitem__("reminded", True))


def tickets(incident):
    """Distinct ticket numbers logged on an incident."""
    return sorted({c["ticket"] for c in incident["contacts"] if c.get("ticket")})
