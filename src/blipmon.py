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
default 1.1.1.1) also lost packets for at least half of the drop (entry "confirm_lost" keeps its count). A drop that only one
destination saw is probably that server rate-limiting ping and is kept but marked unconfirmed (and left out of reports).
A packet whose reply takes over a second counts as lost; if the reply turns up later it is counted as "late" (per drop and per
minute) rather than as a second packet, and it does not end the drop. While a drop is in progress a real TCP connection to
port 443 is also tried: "felt" means that failed too, so ordinary traffic would have stalled, not just ping.

Per minute it writes blip_loss_percent / blip_rtt_ms / blip_jitter_ms /
blip_count / blip_seconds / blip_longest_s{target}; every drop goes to
data/blips.json, and drops of 10 s or more also go to the Timeline.

If the provider's hop alone stops answering, a burst is taken too, so the packets from that minute are kept.

More points are watched once a second, so each drop records what else failed with it (entry "also": lost packets per point,
"points": which address each point was):

  isp2      a router deeper inside the provider's network (the farthest hop named like the provider's own routers)
  isp_dns   the provider's own DNS server (found by asking whoami.akamai.net through the modem); it answers pings
  ipv6      an IPv6 address on the internet, only when the line has IPv6
  tcp       an ordinary TCP connection to the ping target's port 443 (not ping)
  dns       an ordinary DNS lookup at the second target (not ping)

tcp and dns matter because the provider's usual answer to ping loss is that routers give ping low priority: when a real
connection and a real lookup fail during the same seconds, that answer does not hold. These points never start drops of their
own; they only add to the internet drops.

The provider hops are kept once chosen (so every drop compares against the same router) while they stay on the route, and are
only given up when they stop answering pings while the internet beyond them keeps answering (they ignore pings, the line is fine).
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

import archive
import config
import dnsprobe
import drop_probe
import events
import gateway_check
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
CORE_MAX_TTL = 8                  # the deeper provider router is looked for no farther out than this
PROBE_TIMEOUT_S = 1.0             # a TCP connection or DNS lookup slower than this counts as failed
DNS_NAME = "google.com"           # looked up once a second: always cached at the resolver, so this times the path, not the resolver
RESOLVER_RECHECK_S = 3600         # how often the provider's DNS server is looked up again
RESOLVER_RETRY_S = 300            # ... and how soon after a lookup that found nothing (the modem can be slow to answer)
NOT_PROVIDER_DOMAINS = {"1e100.net", "google.com", "cloudflare.com", "cloudflare.net", "quad9.net", "opendns.com"}
EXTRA_POINTS = ("isp2", "isp_dns", "ipv6", "tcp", "dns")     # watched to describe internet drops, never logged as drops themselves
POINTS_KEPT = ("isp", "isp2", "isp_dns", "ipv6", "tcp", "dns")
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
        self.recent_late = deque(maxlen=LOSSES_KEPT)      # ... of those, the ones whose reply turned up after all, too late
        self.finished = []             # blips closed since the last flush: (start, seconds)
        self.tcp = {}                  # run start -> True if a real TCP connection failed during the drop

    def reset_bucket(self):
        self.replies = 0
        self.lost = 0
        self.late = 0
        self.rtts = []
        self.blip_seconds = 0
        self.longest = 0

    def reply(self, ts, rtt):
        self.replies += 1
        self.rtts.append(rtt)
        self._close_run()

    def late_reply(self, ts, rtt):
        """A reply to a packet already counted as lost (it took over a second). It stays lost, since a second-long stall is a break
        for calls and games, and does not end the drop; it is counted so reports can say how many lost packets were only late."""
        self.late += 1
        self.recent_late.append(ts)

    def late_between(self, start, end, slack=1.5):
        return sum(start - slack <= t <= end + slack for t in self.recent_late)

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
                 "blips": len(self.finished), "blip_seconds": self.blip_seconds, "longest": self.longest, "late": self.late}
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


def confirm_lost(trackers, start, seconds):
    """Packets the second internet target lost during a drop, or None when there is no second target."""
    other = trackers.get("internet2")
    return None if other is None else other.losses_between(start, start + seconds)


def confirm(trackers, start, seconds):
    """True if a second internet target also lost packets for at least half of the drop (the same rule that puts a drop down to the
    router or the provider's hop), False if not, None when there is no second target. One stray lost ping during a long drop is
    not agreement."""
    lost = confirm_lost(trackers, start, seconds)
    return None if lost is None else lost >= math.ceil(min(seconds, LOSSES_KEPT) * BLAME_SHARE)


def trusted(blip):
    """Drops to count in reports: confirmed ones, and older entries made before confirmation existed (no field)."""
    return blip.get("confirmed") is not False


def also_failed(blip, point):
    """For one internet drop: True if `point` (isp, isp2, tcp, ...) also failed for at least half of it, False if it did not,
    None when that point was not being watched (or the drop is older than these records)."""
    lost = (blip.get("also") or {}).get(point)
    if lost is None:
        return None
    return lost >= math.ceil(min(blip["seconds"], LOSSES_KEPT) * BLAME_SHARE)


def tcp_ms(ip, port=443, timeout=PROBE_TIMEOUT_S):
    """Milliseconds to open (and at once close) a TCP connection, or None if it failed."""
    t0 = time.monotonic()
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return round((time.monotonic() - t0) * 1000, 2)
    except OSError:
        return None


def dns_ms(server, name=DNS_NAME, timeout=PROBE_TIMEOUT_S):
    """Milliseconds for one DNS lookup at `server`, or None if it failed or gave no address."""
    try:
        ms, addrs = dnsprobe.query(server, name, timeout)
        return ms if addrs else None
    except (OSError, ValueError):
        return None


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

    def __init__(self, name, ip, tracker, lock, probe_ips=None, tcp=tcp_ok, internet=None, info=None):
        super().__init__(daemon=True)
        self.name, self.ip, self.tracker, self.lock = name, ip, tracker, lock
        self.info = info or {"ip": ip}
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
                if int(m.group(2)) in self.lost_seqs:                 # already counted as lost: a late reply, not a second packet
                    self.tracker.late_reply(float(m.group(1)), float(m.group(3)))
                else:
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
        # the fast burst starts at once, alongside the connection test, so it sees the drop itself and not its tail
        threading.Thread(target=drop_probe.run_safely, args=(start,), daemon=True).start()
        failed = not any(self.tcp(ip) for ip in self.probe_ips)
        with self.lock:
            self.tracker.tcp[start] = failed
            for k in sorted(self.tracker.tcp)[:-50]:
                del self.tracker.tcp[k]

    def stop(self):
        self.stopping = True
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()


class ProbeLoop(threading.Thread):
    """Once a second, one attempt of `attempt(ip)` (milliseconds, or None on failure) recorded into a Tracker like a ping.
    Used for the TCP connection and the DNS lookup."""

    proc = None                                   # looks like a Stream to sync_streams

    def __init__(self, name, ip, tracker, lock, attempt, info=None, interval=1.0, clock=time.time, sleep=None):
        super().__init__(daemon=True)
        self.name, self.ip, self.tracker, self.lock, self.attempt = name, ip, tracker, lock, attempt
        self.info = info or {"ip": ip}
        self.interval, self.clock = interval, clock
        self._halt = threading.Event()
        self._sleep = sleep or self._halt.wait

    def once(self):
        ts = self.clock()
        ms = self.attempt(self.ip)
        with self.lock:
            if ms is None:
                self.tracker.loss(ts)
            else:
                self.tracker.reply(ts, ms)

    def run(self):
        due = self.clock()
        while not self._halt.is_set():
            try:
                self.once()
            except Exception as e:                # never let one odd failure end the loop
                logging.error("%s probe failed: %s", self.name, e)
            due += self.interval
            now = self.clock()
            if due < now - self.interval:         # fell behind (slow attempt or a stall): start again from now
                due = now
            self._sleep(max(0.0, due - now))

    def stop(self):
        self._halt.set()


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


def load_snapshot(net_id):
    """This location's latest route scan, or None."""
    try:
        with open(config.DATA_DIR / "path_snapshot.json") as f:
            snap = json.load(f)
    except (OSError, ValueError):
        return None
    return snap if snap.get("network_id") in (None, net_id) else None


def _route_hop(snap, ip):
    """The route scan's hop that `ip` answered for (also among a hop's alternative addresses), or None."""
    for h in (snap or {}).get("hops", []):
        if ip and (h.get("ip") == ip or ip in (h.get("ips") or [])):
            return h
    return None


def hop_meta(snap, ip, owner=None):
    """What a report needs to name a watched address: {"ip", "ttl", "name", "asn", "owner"} (each only when known)."""
    h = _route_hop(snap, ip)
    info = {"ip": ip}
    if h:
        info["ttl"] = h.get("ttl")
        if h.get("name"):
            info["name"] = h["name"]
    o = (owner or owner_of)(ip)
    if o:
        info.update(o)
    return info


def _domain(name):
    parts = (name or "").rstrip(".").lower().split(".")
    return ".".join(parts[-2:]) if len(parts) >= 3 else None


PRIVATE_NETS = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16", "127.0.0.0/8")


def private_ip(ip):
    """Home, provider-internal (RFC 1918, carrier NAT), link-local and loopback IPv4 addresses. Not Python's is_private, which
    also counts the documentation ranges and other reserved blocks."""
    import ipaddress
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return a.version == 4 and any(a in ipaddress.ip_network(n) for n in PRIVATE_NETS)


def _public(ip):
    import ipaddress
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return not (private_ip(ip) or a.is_loopback or a.is_link_local or a.is_multicast or a.is_unspecified)


def provider_domain(snap):
    """The provider's router naming domain (such as cv.net): PROVIDER_DOMAIN in netmon.conf, otherwise the domain of the first
    named router after the modem, unless that is a well-known content network's."""
    given = (config.get("PROVIDER_DOMAIN", "") or "").strip().lower()
    if given:
        return None if given == "off" else given
    final = (snap or {}).get("target")
    for h in (snap or {}).get("hops", []):
        if h.get("ttl", 0) > 1 and h.get("name") and h.get("ip") != final:
            d = _domain(h["name"])
            return d if d and d not in NOT_PROVIDER_DOMAINS else None
    return None


_owners = {}                     # ip -> (when looked up, {"asn", "owner"} or None)
OWNER_RECHECK_S = 86400


def owner_of(ip, now=None, look=dnsprobe.network_owner):
    """The network that announces `ip` ({"asn", "owner"}), cached for a day; None if unannounced, unknown or ASN_LOOKUP=off."""
    if (config.get("ASN_LOOKUP", "on") or "").strip().lower() == "off" or not ip or not _public(ip) or ":" in ip:
        return None
    now = now or time.time()
    if ip not in _owners or now - _owners[ip][0] >= (OWNER_RECHECK_S if _owners[ip][1] else HOP_RECHECK_S):
        _owners[ip] = (now, look(ip))
    return _owners[ip][1]


def core_hop(snap, after_ip, answers=None, owner=None, provider_ip=None):
    """A router deeper inside the provider's network than the watched provider hop `after_ip`, up to CORE_MAX_TTL. It must answer
    pings. Chosen, in order of preference:
      * the farthest hop whose router name is in the provider's domain (such as ...cv.net)
      * the farthest hop before the route enters another network (by who announces each address: the provider's network is the
        one announcing `provider_ip`, the provider's DNS server, or else the first hop with a known owner)
      * the hop two further on
    None if there is no such hop."""
    owner = owner or owner_of
    start = _route_hop(snap, after_ip)
    if not start:
        return None
    final = snap.get("target")
    cands = [h for h in snap.get("hops", []) if start["ttl"] < h.get("ttl", 0) <= CORE_MAX_TTL and h.get("ip") and h["ip"] != final
             and _public(h["ip"]) and h.get("loss") is not None and h["loss"] < 50]
    domain = provider_domain(snap)
    ordered = []
    if domain:
        ordered = sorted((h for h in cands if (h.get("name") or "").rstrip(".").lower().endswith("." + domain)), key=lambda h: -h["ttl"])
    if not ordered:
        mine = (owner(provider_ip) if provider_ip else None) or next(
            (o for o in (owner(h["ip"]) for h in snap.get("hops", []) if h.get("ip") and _public(h["ip"])) if o), None)
        if mine:
            handoff = next((h["ttl"] for h in snap.get("hops", []) if h.get("ttl", 0) > start["ttl"] and h.get("ip") and _public(h["ip"])
                            and (owner(h["ip"]) or {}).get("asn") not in (None, mine["asn"])), None)
            if handoff:
                ordered = sorted((h for h in cands if h["ttl"] < handoff), key=lambda h: -h["ttl"])
    if not ordered and not domain:
        ordered = sorted((h for h in cands if h["ttl"] >= start["ttl"] + 2), key=lambda h: h["ttl"])
    for h in ordered:
        if (answers or hop_answers)(h["ip"]):
            return h["ip"]
    return None


_resolver = {"t": 0, "ip": None, "via": None}


def provider_dns(gateway, now=None, find=dnsprobe.provider_resolver, answers=None):
    """The provider's DNS server, found through the modem and re-checked hourly (PROVIDER_DNS in netmon.conf: an address, or off).
    Only kept if it answers pings."""
    given = (config.get("PROVIDER_DNS", "") or "").strip()
    if given:
        return None if given.lower() == "off" else given
    now = now or time.time()
    if _resolver["via"] != gateway or now - _resolver["t"] >= (RESOLVER_RECHECK_S if _resolver["ip"] else RESOLVER_RETRY_S):
        ip = find(gateway)
        _resolver.update(t=now, via=gateway, ip=ip if ip and _public(ip) and (answers or hop_answers)(ip) else None)
    return _resolver["ip"]


def ipv6_target(run=subprocess.run):
    """PING_TARGET_V6 (default Google's 2001:4860:4860::8888) when the Pi has an IPv6 default route; None otherwise or if off."""
    target = (config.get("PING_TARGET_V6", "2001:4860:4860::8888") or "").strip()
    if not target or target.lower() == "off":
        return None
    try:
        out = run(["ip", "-6", "route", "show", "default"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return target if out.strip() else None


def wanted_targets(net_id, current=None, drop=()):
    """{point: address} to watch. `current` is what is watched now: the provider hops in it are kept while they are still on the
    route, so drops are always compared against the same router, unless named in `drop` (they stopped answering pings)."""
    current = current or {}
    gw = default_gateway()
    t = {"internet": config.PING_TARGET}
    second = config.get("PING_TARGET_2", "1.1.1.1")
    if second and second.lower() != "off":
        t["internet2"] = second if second != config.PING_TARGET else "9.9.9.9"
    if gw:
        t["gateway"] = gw
        snap = load_snapshot(net_id)
        keep = lambda name: current.get(name) if name not in drop and _route_hop(snap, current.get(name)) else None
        if "isp_dns" in drop:
            _resolver["t"] = 0
        resolver = provider_dns(gw)
        isp = keep("isp") or isp_hop(net_id, gw)
        if isp:
            t["isp"] = isp
            core = keep("isp2") or core_hop(snap, isp, provider_ip=resolver)
            if core and core != isp:
                t["isp2"] = core
        if resolver and resolver not in t.values():
            t["isp_dns"] = resolver
    v6 = ipv6_target()
    if v6:
        t["ipv6"] = v6
    if (config.get("TRAFFIC_PROBES", "on") or "").strip().lower() != "off":
        t["tcp"] = config.PING_TARGET
        t["dns"] = t.get("internet2", "1.1.1.1")
    return t


# ----------------------------------------------------------------------- storage
def _points_file():
    return config.DATA_DIR / "watched_points.json"


def remember_point(name, info, now=None):
    """Note a provider address being watched, with its hop number and router name, so reports can name it later
    (data/watched_points.json, keyed by address)."""
    now = now or time.time()
    try:
        known = known_points()
        old = known.get(info["ip"], {})
        known[info["ip"]] = {**old, **info, "point": name, "first": old.get("first", now), "last": now}
        tmp = f"{_points_file()}.tmp"
        with open(tmp, "w") as f:
            json.dump(known, f)
        os.replace(tmp, _points_file())
    except OSError as e:
        logging.error("could not save watched points: %s", e)


def known_points():
    """{address: {"ip", "point", "ttl", "name", "first", "last"}} for every provider address ever watched."""
    try:
        with open(_points_file()) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def log_blips(entries):
    if not entries:
        return
    try:
        log = archive.read_log(BLIPS_FILE)
        log.extend(entries)
        archive.spill("blips", log[:-BLIPS_MAX])
        tmp = f"{BLIPS_FILE}.tmp"
        with open(tmp, "w") as f:
            json.dump(log[-BLIPS_MAX:], f)
        os.replace(tmp, BLIPS_FILE)
    except OSError as e:
        logging.error("could not save blips: %s", e)


def load_blips(network_id=None, since=0):
    """Drops since `since`, from the live log and, for a start older than it, from the monthly archive."""
    try:
        with open(BLIPS_FILE) as f:
            log = json.load(f)
    except (OSError, ValueError):
        log = []
    log = archive.with_archive("blips", log, since)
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
                  f"blip_longest_s,{tag} value={st['longest']}", f"blip_late_count,{tag} value={st.get('late', 0)}"]
    if "internet" in results:                       # drops the second destination agreed with: what the "short drops" alert counts
        lines.append(f"blip_confirmed_count,{base},target=internet value={confirmed}")
    if lines:
        try:
            requests.post(config.INFLUX_WRITE_URL, data="\n".join(lines), timeout=5)
        except Exception as e:
            logging.error("could not write blip metrics: %s", e)


def build_entries(trackers, all_blips, net_id, points=None):
    """The drop records for one bucket. `all_blips` is [(point, [(start, seconds)])]; `points` is {point: {"ip", ...}} for the
    watched provider hops and extra points. Internet drops get "also": packets each other point lost during the drop."""
    entries = []
    for name, blips in all_blips:
        if name == "internet2" or name in EXTRA_POINTS:
            continue                    # only used to describe the primary target's drops
        for start, seconds in blips:
            where = attribute(trackers, start, seconds) if name == "internet" else name
            entry = {"t": start, "seconds": seconds, "target": name, "where": where, "network_id": net_id}
            if name == "internet":
                entry["confirmed"] = confirm(trackers, start, seconds)
                entry["confirm_lost"] = confirm_lost(trackers, start, seconds)
                entry["late"] = trackers["internet"].late_between(start, start + seconds)
                felt = trackers["internet"].tcp.pop(start, None)
                if felt is not None:
                    entry["felt"] = felt
                entry["also"] = {n: tr.losses_between(start, start + seconds) for n, tr in trackers.items() if n != "internet"}
                if points:
                    entry["points"] = {n: p["ip"] for n, p in points.items()}
            elif name == "isp" and points and "isp" in points:
                entry["ip"] = points["isp"]["ip"]
            entries.append(entry)
    return entries


def ignoring(results):
    """Provider points to give up: in the bucket just ended they lost nearly every ping while the internet mostly answered,
    so they are ignoring pings (a real break would have taken the internet down too)."""
    internet = (results.get("internet") or {}).get("loss")
    return tuple(n for n in ("isp", "isp2", "isp_dns")
                 if (results.get(n) or {}).get("sent", 0) >= 10 and not credible_loss(results[n]["loss"], internet))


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

    def sync_streams(drop=()):
        want = wanted_targets(net_id, {n: s.ip for n, s in streams.items()}, drop)
        snap = load_snapshot(net_id)
        for name in list(streams):
            dead = streams[name].proc is not None and streams[name].proc.poll() is not None
            if want.get(name) != streams[name].ip or dead:
                streams[name].stop()
                del streams[name]
        for name, ip in want.items():
            if name not in streams:
                trackers[name] = Tracker(name) if name not in trackers or name in drop else trackers[name]
                info = hop_meta(snap, ip) if name.startswith("isp") else {"ip": ip}
                if name.startswith("isp"):
                    remember_point(name, info)
                if name in ("tcp", "dns"):
                    s = ProbeLoop(name, ip, trackers[name], lock, tcp_ms if name == "tcp" else dns_ms, info=info)
                else:
                    probes = [want["internet"], want["internet2"]] if name == "internet" and "internet2" in want else ([ip] if name == "internet" else [])
                    s = Stream(name, ip, trackers[name], lock, probe_ips=probes,
                               internet=trackers.setdefault("internet", Tracker("internet")) if name == "isp" else None, info=info)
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
            points = {n: s.info for n, s in streams.items() if n in POINTS_KEPT}
            entries = build_entries(trackers, all_blips, net_id, points)
        drop = ignoring(results)
        if drop:
            logging.info("%s stopped answering pings while the internet answered; choosing again", ", ".join(drop))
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
                              gateway_check.blip_wording(WHERE_TEXT.get(e["where"], ""), e["t"], net_id) + ("." if e.get("confirmed") or e.get("felt") else "") + (" Confirmed by a second destination." if e.get("confirmed") else "") + (" A real connection failed too." if e.get("felt") else ""), "warning",
                              ts=e["t"], key=f"blip-{int(e['t'])}", network_id=net_id)
        sync_streams(drop)
    for s in streams.values():
        s.stop()
    logging.info("blip monitor stopped")


if __name__ == "__main__":
    main()
