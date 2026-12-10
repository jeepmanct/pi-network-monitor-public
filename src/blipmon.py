#!/usr/bin/env python3
"""Short-drop ("blip") monitor. The once-a-minute checks can't see a 5-second
drop; this daemon pings once a SECOND at three points and logs every run of
lost packets with its start time, length and where it happened:

  gateway   your router                      (loss here = your LAN / router)
  isp       your provider's first hop        (taken from the route scan)
  internet  the ping target (8.8.8.8 ...)    (loss only here = beyond the provider's edge)

A drop on `internet` is attributed by checking whether the other two were also
losing packets at that moment. "37 drops of 2 to 20 seconds, 30 of them starting
at your provider's first router" is the sort of evidence support can't brush off.

Trust: a drop is only counted as real when it is CONFIRMED, that is, a second, unrelated internet target (PING_TARGET_2,
default 1.1.1.1) lost packets at the same moment. A drop that only one destination saw is probably that server rate-limiting
ping and is kept but marked unconfirmed (and left out of reports). While a drop is in progress a real TCP connection to
port 443 is also tried: "felt" means that failed too, so ordinary traffic would have stalled, not just ping.

Per minute it writes blip_loss_percent / blip_rtt_ms / blip_jitter_ms /
blip_count / blip_seconds / blip_longest_s{target}; every drop goes to
data/blips.json, and drops of 10 s or more also go to the Timeline.

If the provider's hop alone stops answering, a burst is taken too, so the packets from that minute are kept.
"""
import json
import logging
import math
import os
import re
import signal
import socket
import statistics
import subprocess
import threading
import time
from collections import deque

import requests

import config
import drop_probe
import events
from network_id import as_ids, get_network_id

BLIPS_FILE = config.DATA_DIR / "blips.json"
BLIPS_MAX = 60000                 # months of history even on a bad line (about 7 MB when full)
HOP_RECHECK_S = 600               # how often the provider's first hop is re-tested
MIN_BLIP = 2                      # consecutive lost packets (seconds) that count as a drop
LOSSES_KEPT = 3600                # lost-ping times remembered per target, for attribution
HOP_WAIT_S = 1.5                   # time for the internet ping to report its own loss before a drop is called hop-only
SEQS_KEPT = 100                   # recently lost packet numbers remembered per ping process, so none is counted twice
BLAME_SHARE = 0.5                 # share of a drop a nearer point must also miss before the drop is put down to it
TIMELINE_MIN_SECONDS = 10
BUCKET_SECONDS = config.get_int("BLIP_BUCKET_SECONDS", 60)
REPLY_RE = re.compile(r"^\[(\d+\.\d+)\] \d+ bytes from \S+: icmp_seq=(\d+) .*time=([\d.]+) ms")
MISS_RE = re.compile(r"^\[(\d+\.\d+)\] no answer yet for icmp_seq=(\d+)")
FAIL_RE = re.compile(r"icmp_seq=(\d+) (Destination|Time to live|.*[Uu]nreachable)")
NOROUTE_RE = re.compile(r"(Network is unreachable|Destination Net Unreachable|sendmsg:)")


class Tracker:
    """Per-target packet bookkeeping. Pure logic (no I/O) so it can be tested with synthetic input."""

    def __init__(self, name):
        self.name = name
        self.reset_bucket()
        self.run_start = None          # start time of the loss run in progress
        self.run_len = 0
        self.recent_losses = deque(maxlen=LOSSES_KEPT)    # timestamps of recent lost packets (for attribution)
        self.finished = []             # blips closed since the last flush: (start, seconds)
        self.tcp = {}                  # run start -> True if a real TCP connection failed during the drop

    def reset_bucket(self):
        self.replies = 0
        self.lost = 0
        self.rtts = []
        self.blip_seconds = 0
        self.longest = 0

    def reply(self, ts, rtt):
        self.replies += 1
        self.rtts.append(rtt)
        self._close_run()

    def loss(self, ts):
        self.lost += 1
        self.recent_losses.append(ts)
        if self.run_start is None:
            self.run_start = ts
        self.run_len += 1

    def _close_run(self):
        if self.run_start is not None and self.run_len >= MIN_BLIP:
            self.finished.append((self.run_start, self.run_len))
            self.blip_seconds += self.run_len
            self.longest = max(self.longest, self.run_len)
        self.run_start, self.run_len = None, 0

    def losses_between(self, start, end, slack=1.5):
        return sum(start - slack <= t <= end + slack for t in self.recent_losses)

    def lost_between(self, start, end, slack=1.5):
        return self.losses_between(start, end, slack) > 0

    def flush(self):
        """Statistics for the bucket just ended; clears it. Blips still in progress carry over."""
        sent = self.replies + self.lost
        stats = {"sent": sent, "loss": round(100 * self.lost / sent, 2) if sent else None,
                 "rtt": round(statistics.mean(self.rtts), 2) if self.rtts else None,
                 "jitter": round(statistics.stdev(self.rtts), 2) if len(self.rtts) > 1 else None,
                 "blips": len(self.finished), "blip_seconds": self.blip_seconds, "longest": self.longest}
        blips = self.finished
        self.finished = []
        self.reset_bucket()
        return stats, blips


def attribute(trackers, start, seconds):
    """Where a drop on the internet target was also seen: 'your router', 'provider's first hop' or 'beyond the provider'.
    A nearer point is only blamed if it missed much of the drop too: one stray lost ping during a long drop says nothing."""
    end = start + seconds
    gw, isp = trackers.get("gateway"), trackers.get("isp")
    need = math.ceil(min(seconds, LOSSES_KEPT) * BLAME_SHARE)
    if gw and gw.losses_between(start, end) >= need:
        return "gateway"
    if isp and isp.losses_between(start, end) >= need:
        return "isp"
    if isp:
        return "beyond"
    return "upstream" if gw else "unknown"          # upstream: the router answered, and no provider hop could be measured


def credible_loss(isp_pct, internet_pct):
    """False for first-hop loss figures that cannot be real: the hop lost nearly everything while the internet beyond it
    mostly answered, so it was ignoring pings."""
    return not (isp_pct is not None and isp_pct >= 90 and internet_pct is not None and internet_pct < 50)


def segment_clause(target):
    """Extra query filter for one measurement point. data/isp_valid_since (epoch seconds), if present, marks when the first-hop
    readings became trustworthy: earlier ones came from an address that ignored pings. They stay stored but are not reported."""
    if target != "isp":
        return ""
    try:
        return f" AND time >= {int((config.DATA_DIR / 'isp_valid_since').read_text())}s"
    except (OSError, ValueError):
        return ""


def confirm(trackers, start, seconds):
    """True if a second internet target lost packets at the same time, False if it did not, None when there is no second target."""
    other = trackers.get("internet2")
    return None if other is None else other.lost_between(start, start + seconds)


def trusted(blip):
    """Drops to count in reports: confirmed ones, and older entries made before confirmation existed (no field)."""
    return blip.get("confirmed") is not False


def tcp_ok(ip, port=443, timeout=1.5):
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


WHERE_TEXT = {"gateway": "your router also stopped answering (local problem)",
              "isp": "your provider's first hop also stopped answering",
              "beyond": "your router and the provider's first hop kept answering; the loss was further upstream",
              "upstream": "your router kept answering; the provider's first hop could not be measured",
              "unknown": "no other measurement point to compare with"}


# ----------------------------------------------------------------- ping process
class Stream(threading.Thread):
    """One long-running `ping -i 1`, parsed line by line into a Tracker."""

    def __init__(self, name, ip, tracker, lock, probe_ips=None, tcp=tcp_ok, internet=None):
        super().__init__(daemon=True)
        self.name, self.ip, self.tracker, self.lock = name, ip, tracker, lock
        self.probe_ips, self.tcp = probe_ips or [], tcp
        self.internet = internet                      # given to the provider's hop stream only: the internet Tracker
        self.proc = None
        self.stopping = False
        self.lost_seqs = deque(maxlen=SEQS_KEPT)

    def run(self):
        try:
            self.proc = subprocess.Popen(["ping", "-n", "-O", "-D", "-i", "1", "-W", "1", self.ip],
                                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
            for line in self.proc.stdout:
                self.handle(line.strip())
        except Exception as e:
            logging.error("ping stream %s failed: %s", self.name, e)

    def handle(self, line):
        with self.lock:
            m = REPLY_RE.match(line)
            if m:
                self.tracker.reply(float(m.group(1)), float(m.group(3)))
                return
            m = MISS_RE.match(line)
            if m:
                self._lost(float(m.group(1)), int(m.group(2)))
                return
            m = FAIL_RE.search(line)
            if m:
                self._lost(time.time(), int(m.group(1)))
            elif NOROUTE_RE.search(line):
                self._lost(time.time())

    def _lost(self, ts, seq=None):
        """Count one lost packet (lock is held by the caller). ping can report the same packet twice, as "no answer yet"
        and as "Destination Host Unreachable", in either order."""
        if seq is not None:
            if seq in self.lost_seqs:
                return
            self.lost_seqs.append(seq)
        self.tracker.loss(ts)
        self._maybe_probe()

    def _maybe_probe(self):
        """The moment a loss run becomes a drop, try a real connection in the background (lock is held by the caller)."""
        if self.tracker.run_len != MIN_BLIP:
            return
        if self.probe_ips:
            threading.Thread(target=self._probe, args=(self.tracker.run_start,), daemon=True).start()
        elif self.internet:
            threading.Thread(target=self._probe_hop, args=(self.tracker.run_start,), daemon=True).start()

    def _probe_hop(self, start, wait=HOP_WAIT_S):
        time.sleep(wait)
        with self.lock:
            if self.internet.losses_between(start, time.time()) >= MIN_BLIP:
                return                                    # the internet dropped too: its own burst covers it
        drop_probe.run_safely(start, "hop")

    def _probe(self, start):
        failed = not any(self.tcp(ip) for ip in self.probe_ips)
        with self.lock:
            self.tracker.tcp[start] = failed
            for k in sorted(self.tracker.tcp)[:-50]:
                del self.tracker.tcp[k]
        drop_probe.run_safely(start)                  # still on the background thread: a fast burst to the modem, hops and destinations

    def stop(self):
        self.stopping = True
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()


def default_gateway():
    try:
        return re.search(r"default via (\S+)", subprocess.check_output(["ip", "route", "show", "default"], text=True)).group(1)
    except Exception:
        return None


_hop_cache = {}                  # ip -> (when tested, answered)


def hop_answers(ip, now=None, run=subprocess.run):
    """True if the address replies to direct pings. Many provider routers show up in a route scan yet ignore pings sent to
    them; watching one of those would make every drop look as if it started there. At least 4 of 5 must be answered."""
    now = now or time.time()
    if ip in _hop_cache and now - _hop_cache[ip][0] < HOP_RECHECK_S:
        return _hop_cache[ip][1]
    try:
        out = run(["ping", "-n", "-q", "-c", "5", "-i", "0.2", "-W", "1", ip], capture_output=True, text=True, timeout=15).stdout
        m = re.search(r"(\d+) received", out)
        ok = bool(m) and int(m.group(1)) >= 4
    except (OSError, subprocess.SubprocessError):
        ok = False
    _hop_cache[ip] = (now, ok)
    return ok


def isp_hop(net_id, gateway, answers=None):
    """The provider's first hop: the first address after the router on this location's route scan that answers pings."""
    try:
        with open(config.DATA_DIR / "path_snapshot.json") as f:
            snap = json.load(f)
        if snap.get("network_id") not in (None, net_id):
            return None
        for hop in snap.get("hops", [])[1:4]:
            if hop.get("ip") and hop["ip"] != gateway and hop.get("loss") is not None and hop["loss"] < 50 and (answers or hop_answers)(hop["ip"]):
                return hop["ip"]
    except (OSError, ValueError):
        pass
    return None


def wanted_targets(net_id):
    gw = default_gateway()
    t = {"internet": config.PING_TARGET}
    second = config.get("PING_TARGET_2", "1.1.1.1")
    if second and second.lower() != "off":
        t["internet2"] = second if second != config.PING_TARGET else "9.9.9.9"
    if gw:
        t["gateway"] = gw
        isp = isp_hop(net_id, gw)
        if isp:
            t["isp"] = isp
    return t


# ----------------------------------------------------------------------- storage
def log_blips(entries):
    if not entries:
        return
    try:
        try:
            with open(BLIPS_FILE) as f:
                log = json.load(f)
        except (OSError, ValueError):
            log = []
        log.extend(entries)
        tmp = f"{BLIPS_FILE}.tmp"
        with open(tmp, "w") as f:
            json.dump(log[-BLIPS_MAX:], f)
        os.replace(tmp, BLIPS_FILE)
    except OSError as e:
        logging.error("could not save blips: %s", e)


def load_blips(network_id=None, since=0):
    try:
        with open(BLIPS_FILE) as f:
            log = json.load(f)
    except (OSError, ValueError):
        return []
    return [b for b in log if b["t"] >= since and (network_id is None or b.get("network_id") in (None, *as_ids(network_id)))]


def write_metrics(net_id, results, confirmed=0):
    base = f"host={config.HOSTNAME},network_id={net_id}"
    lines = []
    for name, st in results.items():
        tag = f"{base},target={name}"
        if st["loss"] is not None:
            lines.append(f"blip_loss_percent,{tag} value={st['loss']}")
        if st["rtt"] is not None:
            lines.append(f"blip_rtt_ms,{tag} value={st['rtt']}")
        if st["jitter"] is not None:
            lines.append(f"blip_jitter_ms,{tag} value={st['jitter']}")
        lines += [f"blip_count,{tag} value={st['blips']}", f"blip_seconds,{tag} value={st['blip_seconds']}",
                  f"blip_longest_s,{tag} value={st['longest']}"]
    if "internet" in results:                       # drops the second destination agreed with: what the "short drops" alert counts
        lines.append(f"blip_confirmed_count,{base},target=internet value={confirmed}")
    if lines:
        try:
            requests.post(config.INFLUX_WRITE_URL, data="\n".join(lines), timeout=5)
        except Exception as e:
            logging.error("could not write blip metrics: %s", e)


# -------------------------------------------------------------------------- main
def main():
    config.setup_logging("blipmon")
    lock = threading.Lock()
    trackers, streams = {}, {}
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    net_id = get_network_id()
    next_flush = time.time() + BUCKET_SECONDS
    logging.info("blip monitor started")

    def sync_streams():
        want = wanted_targets(net_id)
        for name in list(streams):
            dead = streams[name].proc is not None and streams[name].proc.poll() is not None
            if want.get(name) != streams[name].ip or dead:
                streams[name].stop()
                del streams[name]
        for name, ip in want.items():
            if name not in streams:
                trackers.setdefault(name, Tracker(name))
                probes = [want["internet"], want["internet2"]] if name == "internet" and "internet2" in want else ([ip] if name == "internet" else [])
                s = Stream(name, ip, trackers[name], lock, probe_ips=probes,
                           internet=trackers.setdefault("internet", Tracker("internet")) if name == "isp" else None)
                streams[name] = s
                s.start()
                logging.info("watching %s at %s", name, ip)
        for name in [n for n in trackers if n not in want]:
            del trackers[name]            # target went away (e.g. moved networks)

    sync_streams()
    while not stop.wait(1.0):
        if time.time() < next_flush:
            continue
        next_flush += BUCKET_SECONDS
        new_id = get_network_id()
        with lock:
            results, all_blips = {}, []
            for name, tr in trackers.items():
                results[name], blips = tr.flush()
                all_blips.append((name, blips))
            entries = []
            for name, blips in all_blips:
                if name == "internet2":
                    continue                    # only used to confirm the primary target's drops
                for start, seconds in blips:
                    where = attribute(trackers, start, seconds) if name == "internet" else name
                    entry = {"t": start, "seconds": seconds, "target": name, "where": where, "network_id": net_id}
                    if name == "internet":
                        entry["confirmed"] = confirm(trackers, start, seconds)
                        felt = trackers["internet"].tcp.pop(start, None)
                        if felt is not None:
                            entry["felt"] = felt
                    entries.append(entry)
        if new_id != net_id and new_id != "unknown":
            logging.info("network changed %s -> %s; restarting streams", net_id, new_id)
            net_id = new_id
            for s in streams.values():
                s.stop()
            streams.clear()
            trackers.clear()
        write_metrics(net_id, results, confirmed=sum(1 for e in entries if e["target"] == "internet" and e.get("confirmed") is not False))
        log_blips(entries)
        for e in entries:
            if e["target"] == "internet" and e["seconds"] >= TIMELINE_MIN_SECONDS and trusted(e):
                events.record("blip", f"Connection dropped for {e['seconds']} s",
                              WHERE_TEXT.get(e["where"], "") + (" Confirmed by a second destination." if e.get("confirmed") else "") + (" A real connection failed too." if e.get("felt") else ""), "warning",
                              ts=e["t"], key=f"blip-{int(e['t'])}", network_id=net_id)
        sync_streams()
    for s in streams.values():
        s.stop()
    logging.info("blip monitor stopped")


if __name__ == "__main__":
    main()
