#!/usr/bin/env python3
"""Periods with a known cause that is not a fault on the line: the owner moving equipment, a provider technician restarting the
gateway during a support call, a power cut. Reports leave the outages and drops in these periods out of their counts and list
them openly instead, with the reason, so nobody can say a self-inflicted drop was passed off as the provider's.

Kept in data/known_causes.json: [{"id", "start", "end", "reason", "added"}] (epoch seconds).

  known_causes.py list
  known_causes.py add "2026-12-12 08:55" "2026-12-12 09:04" "Moved the modem and router to a filtered power strip"
  known_causes.py remove ID
"""
import json
import os
import secrets
import sys
import time
from datetime import datetime

import config

SLACK_S = 60          # an outage noticed up to a minute after the period ends still belongs to it


def _file():
    return config.DATA_DIR / "known_causes.json"


def load(since=None, until=None):
    try:
        with open(_file()) as f:
            periods = json.load(f)
    except (OSError, ValueError):
        return []
    return sorted((p for p in periods if (since is None or p["end"] >= since) and (until is None or p["start"] <= until)),
                  key=lambda p: p["start"])


def _write(periods):
    tmp = f"{_file()}.tmp"
    with open(tmp, "w") as f:
        json.dump(periods, f, indent=1)
    os.replace(tmp, _file())


def parse_time(text):
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(str(text).strip(), fmt).timestamp()
        except ValueError:
            continue
    raise ValueError(f"not a time: {text!r} (use YYYY-MM-DD HH:MM)")


def add(start, end, reason, now=None):
    start = start if isinstance(start, (int, float)) else parse_time(start)
    end = end if isinstance(end, (int, float)) else parse_time(end)
    reason = " ".join(str(reason or "").split())[:200]
    if end <= start:
        raise ValueError("the end must be after the start")
    if end - start > 86400:
        raise ValueError("a known-cause period can be at most a day long")
    if not reason:
        raise ValueError("give a reason")
    entry = {"id": secrets.token_hex(3), "start": start, "end": end, "reason": reason, "added": now or time.time()}
    _write(load() + [entry])
    return entry


def remove(pid):
    periods = load()
    kept = [p for p in periods if p["id"] != pid]
    if len(kept) == len(periods):
        return False
    _write(kept)
    return True


def match(periods, start, end=None):
    """The period that [start, end] overlaps (allowing SLACK_S), or None."""
    end = start if end is None else end
    return next((p for p in periods if start <= p["end"] + SLACK_S and end >= p["start"]), None)


def split(periods, outages, drops):
    """(kept outages, kept drops, left_out) where left_out is [{"period", "outages", "drops"}] for periods that held any.
    Outages are {"start", "end"} datetimes; drops {"t", "seconds"}."""
    if not periods:
        return outages, drops, []
    found = {p["id"]: {"period": p, "outages": [], "drops": []} for p in periods}
    kept_o, kept_d = [], []
    for o in outages:
        p = match(periods, o["start"].timestamp(), o["end"].timestamp())
        (found[p["id"]]["outages"] if p else kept_o).append(o)
    for b in drops:
        p = match(periods, b["t"], b["t"] + b["seconds"])
        (found[p["id"]]["drops"] if p else kept_d).append(b)
    return kept_o, kept_d, [v for v in found.values() if v["outages"] or v["drops"]]


def covered(periods):
    """A test for epoch times inside any period (with slack)."""
    return lambda t: match(periods, t) is not None


def outage_row_filter(periods):
    """For rows of network_outage_duration (stamped at recovery, value = seconds): keep the row unless it falls in a period."""
    def keep(row):
        try:
            end = row["time"] if isinstance(row["time"], (int, float)) else datetime.fromisoformat(str(row["time"]).replace("Z", "+00:00")).timestamp()
        except (KeyError, ValueError):
            return True
        return match(periods, end - (row.get("value") or 0), end) is None
    return keep


def main(argv):
    when = lambda t: datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M")
    if len(argv) >= 2 and argv[1] == "list":
        for p in load():
            print(f"{p['id']}  {when(p['start'])} to {when(p['end'])}  {p['reason']}")
        return 0
    if len(argv) == 5 and argv[1] == "add":
        try:
            p = add(argv[2], argv[3], argv[4])
        except ValueError as e:
            print(e, file=sys.stderr)
            return 1
        print(f"added {p['id']}: {when(p['start'])} to {when(p['end'])}  {p['reason']}")
        return 0
    if len(argv) == 3 and argv[1] == "remove":
        print("removed" if remove(argv[2]) else "no such id")
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
