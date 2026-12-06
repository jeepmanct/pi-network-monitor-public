#!/usr/bin/env python3
"""Tamper-evident ledger of every report this monitor produces.

Each generated PDF (evidence report, incident case file, monthly report) is
fingerprinted with SHA-256 and appended to data/report_ledger.json as a hash
chain: every entry includes the hash of the one before it, so an entry can't be
altered, removed or reordered later without breaking every entry after it.
Anyone holding a report can check that this monitor really produced exactly that
file, and when:

    netmon verify some-report.pdf

The monthly report email also carries the ledger head hash; the email's own
timestamp from your mail provider is an independent record of "the ledger said
this on that date".

What this does NOT prove: that the measurements are right, only that a given
file was produced by this monitor at that time and hasn't changed since.
"""
import fcntl
import hashlib
import json
import os
import sys
import time
from contextlib import contextmanager

import config

FILE = config.DATA_DIR / "report_ledger.json"
GENESIS = "0" * 64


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


def _entry_hash(seq, t, kind, name, sha, prev):
    return hashlib.sha256(f"{seq}|{t}|{kind}|{name}|{sha}|{prev}".encode()).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def next_id():
    """The id the next report will get; printed on the report itself so it can be matched to its entry."""
    log = _load()
    return f"R{len(log) + 1}-{(log[-1]['hash'] if log else GENESIS)[:8]}"


def add(kind, name, sha, meta=None, now=None):
    with _locked():
        log = _load()
        seq = len(log) + 1
        prev = log[-1]["hash"] if log else GENESIS
        t = now if now is not None else time.time()
        entry = {"seq": seq, "t": t, "kind": kind, "name": name, "sha256": sha, "prev": prev,
                 "hash": _entry_hash(seq, t, kind, name, sha, prev), "meta": meta or {}}
        log.append(entry)
        tmp = f"{FILE}.tmp"
        with open(tmp, "w") as f:
            json.dump(log, f, indent=1)
        os.replace(tmp, FILE)
        return entry


def record_file(path, kind, name=None, meta=None):
    return add(kind, name or os.path.basename(str(path)), sha256_file(path), meta)


def verify_chain(log=None):
    """(ok, first_bad_seq|None): recomputes every link."""
    log = _load() if log is None else log
    prev = GENESIS
    for i, e in enumerate(log, 1):
        if e["seq"] != i or e["prev"] != prev or e["hash"] != _entry_hash(e["seq"], e["t"], e["kind"], e["name"], e["sha256"], e["prev"]):
            return False, e.get("seq", i)
        prev = e["hash"]
    return True, None


def find(sha):
    return next((e for e in _load() if e["sha256"] == sha.lower()), None)


def head():
    log = _load()
    return {"seq": log[-1]["seq"], "hash": log[-1]["hash"]} if log else None


def verify_file(path):
    """Human-readable verdict for a report file: (ok, message)."""
    ok, bad = verify_chain()
    entry = find(sha256_file(path))
    if not ok:
        return False, f"The ledger itself has been altered (first bad entry: {bad}); results can't be trusted."
    if entry is None:
        return False, "This file is NOT in the ledger: it was not produced by this monitor, or it has been modified since."
    when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(entry["t"]))
    return True, f"Genuine: produced by this monitor as report #{entry['seq']} ({entry['kind']}) on {when}, unchanged since. Ledger chain intact."


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "verify":
        ok, msg = verify_file(sys.argv[2])
        print(msg)
        sys.exit(0 if ok else 1)
    ok, bad = verify_chain()
    print(f"{len(_load())} reports in the ledger; chain {'intact' if ok else 'BROKEN at entry ' + str(bad)}; head {head()}")
