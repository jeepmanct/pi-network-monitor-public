#!/usr/bin/env python3
"""Receives the router's remote system log (syslog over UDP) and keeps the raw lines.

Point the router's "Remote Log Server" at this Pi. Only datagrams from the router (the default gateway, or
ROUTERLOG_FROM) are kept. Each line is stamped with the Pi's clock, because a router's clock is wrong just
after it restarts. Apart from removing the key values the router writes, nothing is interpreted here:
router_analysis.py reads the files for the Router Log page.

The lines hold device addresses, so the files are readable only by their owner, stay on the Pi, and are not
part of any report. Two limits protect the SD card: total size (ROUTERLOG_MAX_MB) and age (ROUTERLOG_KEEP_DAYS).
UDP is not reliable and a sender address can be forged from inside the LAN, so treat this as supporting detail.

    router_log.py                 run the receiver
    router_log.py show [lines]    what has arrived, and the newest lines
"""
import json
import logging
import os
import re
import signal
import socket
import sys
import time
from collections import deque
from datetime import datetime

import config
from blipmon import default_gateway
from network_id import get_network_id

PORT = config.get_int("ROUTERLOG_PORT", 5514)             # below 1024 would need root
MAX_BYTES = max(1, config.get_int("ROUTERLOG_MAX_MB", 50)) * 1024 * 1024
KEEP_DAYS = max(1, config.get_int("ROUTERLOG_KEEP_DAYS", 30))
FROM = config.get("ROUTERLOG_FROM", "")
LOG_DIR = config.DATA_DIR / "router_log"
STATUS_FILE = config.state_file("router_log_status.json")
SEGMENTS = 10                   # the size limit is enforced by dropping whole files, oldest first
LINE_MAX = 2000                 # characters
PER_MINUTE = 600                # a flood must not push weeks of history out in minutes
REFRESH_S = 60
NAME_RE = re.compile(r"^router-(\d{8})-(\d{4})\.log$")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
KEY_VALUE_RE = re.compile(r"(random key value:\s*)\S.*", re.I)      # the router writes key material; it is not saved


def clean(data):
    """One datagram as one printable line (empty if there is nothing in it)."""
    line = CONTROL_RE.sub(" ", data.decode("utf-8", "replace")).strip()
    return KEY_VALUE_RE.sub(r"\1[hidden]", line)[:LINE_MAX]


def segments(directory):
    """Log files, oldest first."""
    try:
        return sorted(p for p in directory.iterdir() if NAME_RE.match(p.name))
    except FileNotFoundError:
        return []


class Store:
    """Lines are "<Pi time>\\t<network id>\\t<router line>" in router-YYYYMMDD-NNNN.log files."""

    def __init__(self, directory=None, max_bytes=MAX_BYTES, keep_days=KEEP_DAYS):
        self.directory = directory or LOG_DIR
        self.max_bytes, self.keep_days = max_bytes, keep_days

    def _current(self, day, adding):
        today = [p for p in segments(self.directory) if NAME_RE.match(p.name).group(1) == day]
        if today and today[-1].stat().st_size + adding <= self.max_bytes // SEGMENTS:
            return today[-1]
        n = int(NAME_RE.match(today[-1].name).group(2)) + 1 if today else 0
        return self.directory / f"router-{day}-{n:04d}.log"

    def add(self, line, net_id, now=None):
        now = now or time.time()
        when = datetime.fromtimestamp(now).astimezone()
        row = f"{when.isoformat(timespec='seconds')}\t{net_id}\t{line}\n".encode()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self._current(when.strftime("%Y%m%d"), len(row))
        new = not path.exists()
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), "ab") as f:
            f.write(row)
        if new:
            self.prune(now)

    def prune(self, now=None):
        oldest = datetime.fromtimestamp((now or time.time()) - self.keep_days * 86400).strftime("%Y%m%d")
        files = segments(self.directory)
        for p in [p for p in files if NAME_RE.match(p.name).group(1) < oldest]:
            p.unlink()
            files.remove(p)
        # leave room for the newest file to grow to its full size
        limit = self.max_bytes - self.max_bytes // SEGMENTS
        total = sum(p.stat().st_size for p in files)
        while len(files) > 1 and total > limit:
            p = files.pop(0)
            total -= p.stat().st_size
            p.unlink()

    def tail(self, count):
        out = deque()
        for p in reversed(segments(self.directory)):
            lines = p.read_text(errors="replace").split("\n")[:-1]
            out.extendleft(reversed(lines[-(count - len(out)):]))
            if len(out) >= count:
                break
        return list(out)


class Receiver:
    def __init__(self, store, gateway=default_gateway, network=get_network_id, fixed=FROM):
        self.store, self._gateway, self._network, self.fixed = store, gateway, network, fixed
        self.router, self.net_id, self.refreshed = fixed or None, "unknown", None
        self.minute, self.in_minute = None, 0
        self.status = {"started": time.time(), "last_line": None, "kept": 0, "other_sender": 0, "over_limit": 0, "write_errors": 0}

    def refresh(self, now):
        """Which address is the router, and which location is this. A gateway that cannot be read (router
        restarting) keeps the last one, so its first messages after coming back are not turned away."""
        if self.refreshed is not None and 0 <= now - self.refreshed < REFRESH_S:
            return False
        self.refreshed = now
        self.router = self.fixed or self._gateway() or self.router
        self.net_id = self._network()
        self.store.prune(now)                   # age limit applies even when the router is quiet
        return True

    def handle(self, data, sender, now=None):
        now = now or time.time()
        self.refresh(now)
        if sender != self.router:
            self.status["other_sender"] += 1
            return False
        line = clean(data)
        if not line:
            return False
        if int(now // 60) != self.minute:
            self.minute, self.in_minute = int(now // 60), 0
        if self.in_minute >= PER_MINUTE:
            self.status["over_limit"] += 1
            return False
        self.in_minute += 1
        try:
            self.store.add(line, self.net_id, now)
        except OSError as e:
            if not self.status["write_errors"]:
                logging.error("Cannot save router log lines: %s", e)
            self.status["write_errors"] += 1
            return False
        self.status["kept"] += 1
        self.status["last_line"] = now
        return True

    def save_status(self):
        tmp = STATUS_FILE + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump({**self.status, "router": self.router, "port": PORT, "saved": time.time()}, f)
            os.replace(tmp, STATUS_FILE)
        except OSError as e:
            logging.error("Cannot save router log status: %s", e)


def serve(sock, receiver, running=lambda: True):
    sock.settimeout(1.0)
    saved = 0
    while running():
        try:
            data, address = sock.recvfrom(8192)
            receiver.handle(data, address[0])
        except socket.timeout:
            receiver.refresh(time.time())
        if time.time() - saved >= REFRESH_S:
            receiver.save_status()
            saved = time.time()
    receiver.save_status()


def show(count=20):
    try:
        with open(STATUS_FILE) as f:
            s = json.load(f)
        last = datetime.fromtimestamp(s["last_line"]).strftime("%Y-%m-%d %H:%M:%S") if s.get("last_line") else "none since it started"
        print(f"Listening on UDP {s['port']} for {s.get('router') or 'an unknown router'} (status saved "
              f"{(time.time() - s['saved']) / 60:.0f} min ago)")
        print(f"Last line: {last}. Kept {s['kept']}, from other senders {s['other_sender']}, over the rate limit "
              f"{s['over_limit']}, not saved {s['write_errors']}.")
    except (OSError, ValueError, KeyError):
        print("The receiver has not reported yet.")
    files = segments(LOG_DIR)
    print(f"{len(files)} file(s), {sum(p.stat().st_size for p in files) / 1024:.0f} KB in {LOG_DIR}\n")
    for line in Store().tail(count):
        print(line)


def main():
    if sys.argv[1:2] == ["show"]:
        show(max(1, int(sys.argv[2])) if len(sys.argv) > 2 else 20)
        return
    config.setup_logging("router_log")
    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(True))
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("0.0.0.0", PORT))
    logging.info("Router log receiver listening on UDP %s", PORT)
    serve(sock, Receiver(Store()), running=lambda: not stop)


if __name__ == "__main__":
    main()
