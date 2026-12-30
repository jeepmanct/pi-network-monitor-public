#!/usr/bin/env python3
"""What the noise recorder (noisemon.py) stores and the Line Noise page reads, all under data/noise:

  YYYY-MM-DD.jsonl  one line per minute and range: {"t", "r": "low"|"wide", "s": setup id, "n": sweeps, "typ": [...], "max": [...], "b", "bm"}
                    typ = the median and max = the highest level (dBm) seen in each slice of the range during that minute; b, bm = the same per band
  setups.json       where the antenna or loop was and the input settings; a new entry each time it is moved. Levels taken in
                    different places cannot be compared, so the page only ever shows one setup.
  marks.json        moments to compare before and after ("wind generator off")
  latest.json       the last minute in full detail;  status.json  what the recorder is doing
"""
import fcntl
import json
import math
import os
import secrets
import time
from contextlib import contextmanager
from datetime import datetime, timedelta

import config

MHZ = 1_000_000
# start and stop in MHz, points per sweep, resolution bandwidth in kHz (at least the step, so nothing falls between points), slices
RANGES = {"low": {"start": 5, "stop": 85, "points": 800, "rbw": 100, "slices": 80},
          "wide": {"start": 85, "stop": 800, "points": 858, "rbw": 850, "slices": 143}}
BANDS = {"low": ((5, 15), (15, 30), (30, 42), (42, 85)), "wide": ((85, 110), (110, 470), (470, 700), (700, 800))}                    # MHz
KEEP_DAYS = 365
ATTENUATIONS = (0, 10, 20, 30)
FIRST = {"id": "first", "place": "Place not noted yet", "attenuation": 0, "lna": False, "t": 0}


def folder():
    d = config.DATA_DIR / "noise"
    d.mkdir(parents=True, exist_ok=True)
    return d


def read(name, default):
    try:
        with open(folder() / name) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write(name, value):
    tmp = folder() / f"{name}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(value, f, separators=(",", ":"))
    os.replace(tmp, folder() / name)


@contextmanager
def _locked():
    with open(folder() / ".lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def _text(value, what):
    text = " ".join(str(value or "").split())[:120]
    if not text:
        raise ValueError(f"give {what}")
    return text


def setups():
    return read("setups.json", []) or [FIRST]


def add_setup(place, attenuation=0, lna=False, now=None):
    try:
        attenuation = int(attenuation)
    except (TypeError, ValueError):
        attenuation = -1
    if attenuation not in ATTENUATIONS:
        raise ValueError(f"attenuation must be one of {', '.join(map(str, ATTENUATIONS))} dB")
    entry = {"id": secrets.token_hex(3), "place": _text(place, "the place"), "attenuation": attenuation, "lna": lna is True, "t": int(now or time.time())}
    with _locked():
        write("setups.json", [*setups(), entry])
    return entry


def marks():
    return read("marks.json", [])


def add_mark(text, now=None):
    entry = {"id": secrets.token_hex(3), "t": int(now or time.time()), "text": _text(text, "a note")}
    with _locked():
        write("marks.json", [*marks(), entry])
    return entry


def remove_mark(mid):
    with _locked():
        kept = [m for m in marks() if m["id"] != mid]
        found = len(kept) != len(marks())
        if found:
            write("marks.json", kept)
    return found


def power_mean(levels):
    return 10 * math.log10(sum(10 ** (v / 10) for v in levels) / len(levels))


def band_levels(kind, levels):
    r = RANGES[kind]
    width = (r["stop"] - r["start"]) / r["slices"]
    return [round(power_mean(levels[round((a - r["start"]) / width):round((b - r["start"]) / width)]), 1) for a, b in BANDS[kind]]


def _day(t):
    return datetime.fromtimestamp(t).strftime("%Y-%m-%d")


def append(row):
    row = {**row, "b": band_levels(row["r"], row["typ"]), "bm": band_levels(row["r"], row["max"])}
    with open(folder() / f"{_day(row['t'])}.jsonl", "a") as f:
        f.write(json.dumps(row, separators=(",", ":")) + "\n")


def load(since, until, kind="low", setup=None):
    """Stored minutes of one range (and setup), oldest first."""
    out, need = [], f'"r":"{kind}"'
    for path in sorted(folder().glob("????-??-??.jsonl")):
        if not _day(since) <= path.stem <= _day(until):
            continue
        with open(path) as f:
            for line in f:
                if need not in line:
                    continue
                try:
                    r = json.loads(line)
                    if since <= r["t"] <= until and (setup is None or r["s"] == setup) and len(r["typ"]) == len(r["max"]) == RANGES[kind]["slices"] and "bm" in r:
                        out.append(r)
                except (ValueError, KeyError, TypeError):
                    continue                             # a line cut short by a power cut
    return sorted(out, key=lambda r: r["t"])


def prune(now=None):
    oldest = (datetime.fromtimestamp(now or time.time()) - timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    for path in folder().glob("????-??-??.jsonl"):
        if path.stem < oldest:
            path.unlink(missing_ok=True)
