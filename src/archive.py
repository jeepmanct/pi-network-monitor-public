#!/usr/bin/env python3
"""Old records are moved to monthly archive files instead of being thrown away.

The drop log (blips.json), the drop bursts (drop_probes.json) and the hop log (hop_log.json) each keep a fixed number of the newest
entries, so they stay quick to read. Entries pushed out are appended to data/archive/<name>-YYYY-MM.jsonl (one JSON object per line,
by the month of the entry's own time), so a dispute that runs for many months still has every record. read() gives them back; the
loaders use it when asked for a period that starts before their oldest live entry.
"""
import fcntl
import json
import logging
import os
import tempfile
import time
from contextlib import contextmanager, suppress
from datetime import datetime

import config


def folder():
    return config.DATA_DIR / "archive"


def _month(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m")


def spill(name, entries):
    """Append `entries` (each with a "t" in epoch seconds) to the archive files for `name`. Never raises."""
    if not entries:
        return
    by_month = {}
    for e in entries:
        by_month.setdefault(_month(e.get("t", 0)), []).append(e)
    try:
        folder().mkdir(parents=True, exist_ok=True)
        for month, rows in by_month.items():
            with open(folder() / f"{name}-{month}.jsonl", "a") as f:
                f.writelines(json.dumps(r, separators=(",", ":")) + "\n" for r in rows)
    except OSError as e:
        logging.error("could not archive %d %s entries: %s", len(entries), name, e)


def read(name, since=0, until=None):
    """Archived entries of `name` with since <= t < until (until None: no end), oldest first."""
    first, last = _month(since), _month(until) if until is not None else "9999-99"
    out = []
    for path in sorted(folder().glob(f"{name}-*.jsonl")):
        month = path.stem[len(name) + 1:]
        if not first <= month <= last:
            continue
        try:
            with open(path) as f:
                for line in f:
                    try:
                        e = json.loads(line)
                    except ValueError:
                        continue                        # a line cut short by a power cut: skip it, keep the rest
                    if e.get("t", 0) >= since and (until is None or e["t"] < until):
                        out.append(e)
        except OSError as e:
            logging.error("could not read %s: %s", path, e)
    return sorted(out, key=lambda e: e.get("t", 0))


@contextmanager
def locked(path):
    """Hold an exclusive lock on `path` (via `path`.lock) for a read-change-write. Works across threads and processes: each
    drop starts its own probe thread, and two drops close together used to write the same file at once and damage it."""
    with open(f"{path}.lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def write_log(path, entries):
    """Write the JSON list `entries` to `path` whole or not at all: through a temporary file of its own, then a rename."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.fspath(path)) or ".", prefix=f"{os.path.basename(os.fspath(path))}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(entries, f)
        os.replace(tmp, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp)
        raise


def read_log(path):
    """The JSON list in `path`; [] if it does not exist. A damaged file is renamed aside (kept for hand recovery) rather than
    being overwritten by the next save as if the history were empty."""
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return []
    except ValueError:
        bad = f"{path}.damaged-{int(time.time())}"
        try:
            os.replace(path, bad)
            logging.error("%s could not be read; kept as %s and started afresh", path, bad)
        except OSError:
            pass
        return []
    except OSError as e:
        logging.error("could not read %s: %s", path, e)
        raise


def with_archive(name, log, since):
    """`log` (the live entries, oldest first) preceded by archived ones from `since`, when `since` is a real start (above 0) that
    falls before the oldest live entry. Callers asking for everything (since 0) get only the live log, to stay quick."""
    if since and (not log or since < log[0].get("t", 0)):
        return read(name, since, log[0]["t"] if log else None) + log
    return log
