#!/usr/bin/env python3
"""Reads the lines router_log.py keeps and works out what is in them, for the Router Log page (web/router_log.html).

Lines are text that people outside the home can influence (a device chooses its own name; anyone who can reach the router's
login causes a line). They are only ever read as data: every pattern is anchored to the start of the message after the
process name, so a name inside one line cannot pass itself off as another kind of line. Key values the router writes into
its log are hidden before anything leaves this module.

Light on the Pi: each log file is summarised once into 10-minute steps and the summary kept in memory; a file that has grown
is only read from where it was left.
"""
import ipaddress
import json
import re
import threading
import time
from array import array
from bisect import bisect_left, bisect_right
from collections import Counter
from functools import lru_cache
from datetime import datetime, timedelta

import router_log
from network_id import as_ids

STEP = 600                      # seconds; the finest step of any chart, and how finely a time range is cut
SHAPES_MAX = 300                # sorts of message remembered per file (an outsider must not be able to grow this without end)
OTHER_SHAPES = "(too many different sorts of line to list separately)"
NEAR_S = 60                     # "close to" an outage or drop, for the message-type comparison
LONG_DROP_S = 10
WIFI_MERGE_S = 3                # the router writes several lines for one join or leave
MATCH_BEFORE_S, MATCH_AFTER_S = 60, 180      # a WAN line this close to a logged outage is shown beside it
DROP_BEFORE_S, DROP_AFTER_S = 180, 30        # and drops this close before it
BUSY_LEAVES = 6

KINDS = {"login": "Router login", "wan": "WAN (internet link)", "wifi": "Wi-Fi", "dhcp": "DHCP (addresses)", "dns": "DNS",
         "kernel": "Router system", "unrecognised": "Unrecognised"}

MAC = r"[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}"
HEADER_RE = re.compile(r"^<(\d{1,3})>[A-Z][a-z]{2} [ \d]\d \d\d:\d\d:\d\d (\S+) (.*)$")
PROCESS_RE = re.compile(r"^([A-Za-z][\w./-]{0,31}?)(?:\[\d+\])?:")
WAN_RE = re.compile(r"^WAN\((\d+)\) Connection: (.*)$")
WAN_BAD_RE = re.compile(r"lost|unplug|disconnect|fail|down|did not|could not|problem|exhaust", re.I)
HTTPD_RE = re.compile(r"^HTTPD(?:\[\d+\])?: \[LOGIN\]\[(\w+)\]\[(\w+)\] ([\w ]{1,40}?) \(([0-9A-Fa-f:.]{2,45})\)$", re.I)
SSH_FAIL_RE = re.compile(r"^dropbear(?:\[\d+\])?: (?:Bad password attempt for .*|Login attempt for nonexistent user) from <?([0-9A-Fa-f:.]+):\d+>?$")
SSH_OK_RE = re.compile(r"^dropbear(?:\[\d+\])?: (?:Password|Pubkey) auth succeeded for .* from <?([0-9A-Fa-f:.]+):\d+>?$")
EVENTD_RE = re.compile(rf"^wlceventd: wlceventd_proc_event\(\d+\): (\S+): (Auth|Assoc|ReAssoc|Disassoc|Disassoc_ind|Deauth|Deauth_ind) ({MAC}), "
                       r"status: ([^,]*)(?:, reason: (.*?))?, rssi:(-?\d+)$")
HOSTAPD_RE = re.compile(rf"^hostapd: (\S+): STA ({MAC}) (IEEE 802\.11|WPA|RADIUS): (.*)$")
DHCP_RE = re.compile(rf"^dnsmasq-dhcp(?:\[\d+\])?: DHCP([A-Z]+)\([^)]*\) (?:(\d{{1,3}}(?:\.\d{{1,3}}){{3}}) )?({MAC})(?: (.*))?$")
DNS_RE = re.compile(r"^dnsmasq(?:\[\d+\])?: (?:using nameserver |read /etc/hosts|reading /etc/resolv|started, version|exiting on receipt)")
KEY_LINE_RE = re.compile(r"^kernel: wl\d+: random key value: ")
LOGSTART_RE = re.compile(r"^kernel: klogd started:")
SECRET_WORDS = ("random key value", "passphrase", "password", "passwd", "psk", "pmk", "gtk", "ptk", "secret", "token")
SECRET_RE = re.compile(r"((?:" + "|".join(SECRET_WORDS) + r")\s*[:=]\s*)(\S+)", re.I)
LONG_HEX_RE = re.compile(r"\b[0-9A-Fa-f]{32,}\b")
HOME_NETS = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "169.254.0.0/16",
                                              "::1/128", "fc00::/7", "fe80::/10")]


def redact(text):
    low = text.lower()
    if any(w in low for w in SECRET_WORDS):                  # most lines have none, and this is much quicker than the pattern
        text = SECRET_RE.sub(r"\1[hidden]", text)
    return LONG_HEX_RE.sub("[hidden]", text) if len(text) >= 32 else text


def where(address):
    """'home' for a private address, 'outside' for any other, 'unknown' if it is not an address."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return "unknown"
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return "home" if any(ip in n for n in HOME_NETS) else "outside"


@lru_cache(maxsize=8192)                                      # routers repeat themselves
def shape(message):
    """A message with its secrets and changing parts taken out, so lines of one sort are counted together."""
    s = re.sub(MAC, "<mac>", redact(message))
    s = re.sub(r"\d{1,3}(?:\.\d{1,3}){3}", "<ip>", s)
    s = re.sub(r"\b(?=[0-9A-Fa-f]*\d)[0-9A-Fa-f]{6,}\b", "<hex>", s)
    return re.sub(r"\d+", "N", s)[:200]


def message_type(entry):
    """The sort of message a parsed line is. A DHCP line's trailing device name is left off, so one sort stays one sort."""
    message = entry["message"].rstrip()
    name = entry.get("hostname") if entry["kind"] == "dhcp" else None
    if name and message.endswith(name):
        message = message[:-len(name)].rstrip()
    return shape(message)


def classify(message):
    """(kind, process, details) for the part of a router line after its date and name."""
    m = WAN_RE.match(message)
    if m:
        text = m.group(2)
        state = "restored" if "restored" in text.lower() else "lost" if WAN_BAD_RE.search(text) else "other"
        return "wan", "WAN", {"state": state, "text": redact(text)[:200]}
    p = PROCESS_RE.match(message)
    process = p.group(1) if p else "other"
    m = HTTPD_RE.match(message)
    if m:
        said = m.group(3).lower()
        outcome = ("failed" if "fail" in said else "rejected" if "captcha" in said else
                   "success" if re.match(r"(succe|ok\b|pass)", said) else "other")
        return "login", process, {"ip": m.group(4), "via": f"{m.group(1)} {m.group(2)}", "outcome": outcome}
    m = SSH_FAIL_RE.match(message) or SSH_OK_RE.match(message)
    if m:
        return "login", process, {"ip": m.group(1), "via": "ssh", "outcome": "success" if "succeeded" in message else "failed"}
    m = EVENTD_RE.match(message)
    if m:
        iface, event, mac, status, reason, rssi = m.groups()
        if event.startswith(("Disassoc", "Deauth")):
            action = "leave"
        elif not (status.startswith("Successful") or status.strip() == "0"):
            action, reason = "failed", f"{event}: {status}"
        else:
            action = "join" if event in ("Assoc", "ReAssoc") else None
        return "wifi", process, {"mac": mac.lower(), "iface": iface, "action": action, "rssi": int(rssi) or None,
                                 "reason": redact(reason)[:160] if reason else None}
    m = HOSTAPD_RE.match(message)
    if m:
        iface, mac, layer, text = m.groups()
        low = text.lower()
        action = ("failed" if "fail" in low or "mismatch" in low else
                  "join" if layer == "IEEE 802.11" and low == "associated" else
                  "leave" if layer == "IEEE 802.11" and low in ("disassociated", "deauthenticated") else None)
        return "wifi", process, {"mac": mac.lower(), "iface": iface, "action": action, "rssi": None,
                                 "reason": redact(text)[:160] if action == "failed" else None}
    m = DHCP_RE.match(message)
    if m:
        kind, ip, mac, extra = m.groups()
        return "dhcp", process, {"type": kind[:12], "ip": ip, "mac": mac.lower(),
                                 "hostname": extra.strip()[:64] if extra and kind == "ACK" else None}
    if DNS_RE.match(message):
        return "dns", process, {}
    if KEY_LINE_RE.match(message):
        return "kernel", process, {"key": True}
    if LOGSTART_RE.match(message):
        return "kernel", process, {"logstart": True}
    return "unrecognised", process, {}


def parse(row):
    """One stored row ("<Pi time>\\t<network id>\\t<router line>"), or None if it is not one."""
    parts = row.split("\t", 2)
    if len(parts) != 3:
        return None
    try:
        t = datetime.fromisoformat(parts[0]).timestamp()
    except ValueError:
        return None
    line = parts[2]
    m = HEADER_RE.match(line)
    message = m.group(3) if m else re.sub(r"^<\d{1,3}>", "", line)
    kind, process, details = classify(message.rstrip())
    return {"t": t, "net": parts[1], "kind": kind, "process": process, "message": message, "line": line, **details}


# ----------------------------------------------------------------- summaries, one per log file
class Summary:
    def __init__(self):
        self.offset, self.inode = 0, None
        self.counts = Counter()          # (step, net, kind, process) -> lines
        self.first, self.last = {}, {}   # net -> time
        self.logins = []                 # (t, net, ip, via, outcome)
        self.wan = []                    # (t, net, state, text)
        self.logstarts = []              # (t, net)
        self.keys = Counter()            # (step, net) -> key lines
        self.wifi = {}                   # (step, net, mac) -> dict
        self.dhcp = {}                   # (step, net, mac) -> dict
        self.types = {}                  # (net, kind, shape) -> {"times": every line's time, "example": the newest line}
        self._recent = {}

    def add(self, row):
        e = parse(row)
        if not e:
            return
        t, net, kind = e["t"], e["net"], e["kind"]
        step = int(t // STEP)
        self.counts[(step, net, kind, e["process"])] += 1
        self.first[net] = min(t, self.first.get(net, t))
        self.last[net] = max(t, self.last.get(net, t))
        sort = (net, kind, message_type(e))
        if sort not in self.types and len(self.types) >= SHAPES_MAX:
            sort = (net, kind, OTHER_SHAPES)
        o = self.types.setdefault(sort, {"times": array("d"), "example": ""})
        o["times"].append(t)
        o["example"] = e["line"]                  # hidden parts are taken out when it is shown
        if kind == "login":
            self.logins.append((t, net, e["ip"], e["via"], e["outcome"]))
        elif kind == "wan":
            self.wan.append((t, net, e["state"], e["text"]))
        elif kind == "kernel":
            if e.get("key"):
                self.keys[(step, net)] += 1
            else:
                self.logstarts.append((t, net))
        elif kind == "wifi":
            w = self.wifi.setdefault((step, net, e["mac"]), {"join": 0, "leave": 0, "failed": 0, "last": t, "rssi": None,
                                                             "reason": None, "ifaces": set(), "joined": []})
            w["last"] = max(w["last"], t)
            w["ifaces"].add(e["iface"][:16])
            if e["rssi"]:
                w["rssi"] = e["rssi"]
            if e["reason"]:
                w["reason"] = e["reason"]
            if e["action"]:
                seen = self._recent.get((net, e["mac"], e["action"]))
                if seen is None or t - seen > WIFI_MERGE_S:
                    w[e["action"]] += 1
                    if e["action"] == "join":
                        w["joined"].append(t)
                self._recent[(net, e["mac"], e["action"])] = t
        elif kind == "dhcp":
            d = self.dhcp.setdefault((step, net, e["mac"]), {"types": Counter(), "ip": None, "hostname": None, "first": t, "last": t})
            d["types"][e["type"]] += 1
            d["last"] = max(d["last"], t)
            d["ip"] = e["ip"] or d["ip"]
            d["hostname"] = e["hostname"] or d["hostname"]


_cache, _lock = {}, threading.Lock()


def _day_of(path):
    return router_log.NAME_RE.match(path.name).group(1)


def _wanted(directory, since):
    oldest = (datetime.fromtimestamp(since) - timedelta(days=1)).strftime("%Y%m%d")
    return [p for p in router_log.segments(directory) if _day_of(p) >= oldest]


def summaries(directory, since):
    """Summaries of the files that can hold lines from `since` on, oldest first. Call with _lock held."""
    for path in [p for p in _cache if not p.exists()]:
        del _cache[path]
    out = []
    for path in _wanted(directory, since):
        try:
            info = path.stat()
            s = _cache.get(path)
            if s is None or s.inode != info.st_ino or info.st_size < s.offset:
                s = _cache[path] = Summary()
                s.inode = info.st_ino
            if info.st_size > s.offset:
                with open(path, "rb") as f:
                    f.seek(s.offset)
                    data = f.read(info.st_size - s.offset)
                end = data.rfind(b"\n") + 1              # a line still being written waits for next time
                for row in data[:end].decode("utf-8", "replace").split("\n")[:-1]:
                    s.add(row)
                s.offset += end
        except FileNotFoundError:
            continue                                      # removed by the size or age limit just now
        out.append(s)
    return out


# ----------------------------------------------------------------- the report
def chart_step(span):
    return STEP if span <= 86400 * 1.05 else 3600 if span <= 86400 * 7.05 else 21600


def _inventory(net_id):
    import devices
    from network_id import list_networks
    found = {}
    for net in [net_id] if net_id else [n["id"] for n in list_networks()]:
        for d in devices.list_devices(net):
            found[d["mac"]] = d
    return found


def _device(mac, inventory):
    """What this monitor already knows about an address: known (approved), unapproved (seen by a scan) or unlisted."""
    import devices
    d = inventory.get(mac)
    name = (d.get("name") or d.get("hostname") or d.get("vendor")) if d else None
    return {"mac": mac, "name": name, "familiar": ("known" if d.get("known") else "unapproved") if d else "unlisted",
            "private_address": devices.is_randomized(mac)}


def merge(intervals):
    """Overlapping (start, end) pairs joined, in order."""
    out = []
    for a, b in sorted(intervals):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        elif b > a:
            out.append([a, b])
    return out


def count_in(times, intervals):
    """How many of the sorted `times` fall inside the merged `intervals`."""
    return sum(bisect_right(times, b) - bisect_left(times, a) for a, b in intervals)


def logged_outages(log, start, end):
    """Logged outages that overlap start..end, as numbers."""
    spans = []
    for e in log:
        try:
            a, b = (datetime.fromisoformat(e[k].replace("Z", "+00:00")).timestamp() for k in ("start", "end"))
        except (KeyError, ValueError, AttributeError):
            continue
        if b >= start and a <= end:
            spans.append({"start": a, "end": b, "seconds": e.get("seconds") or round(b - a), "cause": e.get("cause_label") or e.get("cause")})
    return sorted(spans, key=lambda o: o["start"])


def internet_drops(blips, start, end):
    """Confirmed (or never checked) drops of the internet target that overlap start..end."""
    return sorted(({"t": b["t"], "s": b["seconds"]} for b in blips
                   if b.get("target") == "internet" and b.get("confirmed") is not False
                   and b["t"] <= end and b["t"] + b["seconds"] >= start), key=lambda d: d["t"])


def near_trouble(types, outages, drops, start, end):
    """For each sort of message: how many of its lines came close to an outage, and to a drop of LONG_DROP_S or more, beside
    the number expected if it had no connection with them (its lines spread evenly over the time covered)."""
    out = {}
    for name, found in (("outage", [(o["start"], o["end"]) for o in outages]),
                        ("drop", [(d["t"], d["t"] + d["s"]) for d in drops if d["s"] >= LONG_DROP_S])):
        windows = merge([(max(start, a - NEAR_S), min(end, b + NEAR_S)) for a, b in found])
        share = sum(b - a for a, b in windows) / (end - start) if end > start else 0
        out[name] = {"times": len(found), "share_percent": round(100 * share, 1),
                     "types": [{"near": count_in(r["times"], windows), "expected": round(len(r["times"]) * share, 1)} for r in types]}
    return out


def usual_gap(times):
    """The middle gap between successive events (bursts within a few seconds count as one), or None with too few to say."""
    times = sorted(times)
    gaps = sorted(b - a for a, b in zip(times, times[1:]) if b - a > WIFI_MERGE_S)
    return round(gaps[len(gaps) // 2]) if len(gaps) >= 3 else None


def compare_wan(events, outages, blips, start, end):
    """Each WAN line beside the outage and drops the monitor recorded around it, and the outages with no WAN line.
    Only the time the router's lines cover (start to end) is compared. `chance_percent` is how much of that time lies close
    enough to an outage to count: with many outages, some lines fall near one by coincidence alone."""
    spans = logged_outages(outages, start, end)
    drops = internet_drops(blips, start - DROP_BEFORE_S, end + DROP_AFTER_S)
    used, rows = set(), []
    for t, state, text in events:
        near = [i for i, o in enumerate(spans) if o["start"] - MATCH_BEFORE_S <= t <= o["end"] + MATCH_AFTER_S]
        used.update(near)
        best = min(near, key=lambda i: abs(t - spans[i]["end"])) if near else None
        found = [d["s"] for d in drops if d["t"] < t + DROP_AFTER_S and d["t"] + d["s"] > t - DROP_BEFORE_S]
        rows.append({"t": t, "state": state, "text": text, "outage": spans[best] if near else None,
                     "drops": len(found), "longest_drop": max(found, default=0)})
    covered = sum(b - a for a, b in merge([(max(start, o["start"] - MATCH_BEFORE_S), min(end, o["end"] + MATCH_AFTER_S)) for o in spans]))
    return {"events": rows, "outages": len(spans), "outages_without_line": [o for i, o in enumerate(spans) if i not in used],
            "lines_near_outage": sum(1 for r in rows if r["outage"]),
            "chance_percent": round(100 * covered / (end - start)) if end > start else None}


def key_events(days=7, net_id=None, now=None, directory=None):
    """The router lines worth setting beside outages: internet link (WAN) changes and successful logins, oldest first.
    Failed logins are left to the Router Log page: outsiders can cause enough of them to bury everything else."""
    now = now or time.time()
    since = now - days * 86400
    mine = lambda net: net_id is None or net in as_ids(net_id)
    out = []
    with _lock:
        for s in summaries(directory or router_log.LOG_DIR, since):
            out += [{"t": t, "net": net, "type": "wan", "state": state, "text": text}
                    for t, net, state, text in s.wan if t >= since and mine(net)]
            out += [{"t": t, "net": net, "type": "login", "state": where(ip), "text": f"Successful router login from {ip} ({via})"}
                    for t, net, ip, via, outcome in s.logins if outcome == "success" and t >= since and mine(net)]
    return sorted(out, key=lambda e: e["t"])


def outside_logins(seconds, net_id=None, now=None, directory=None):
    """Login lines from an internet address in the last `seconds` that report neither a failure nor a rejection. A success has
    not yet been seen from a real router here, so a wording this module does not know ("other") counts too."""
    now = now or time.time()
    with _lock:
        return [x for s in summaries(directory or router_log.LOG_DIR, now - seconds) for x in s.logins
                if x[0] >= now - seconds and (net_id is None or x[1] == net_id) and x[4] not in ("failed", "rejected") and where(x[2]) == "outside"]


def timeline_events(found):
    """key_events() in the Timeline's shape. WAN lines arriving within a minute of each other become one entry."""
    out, group = [], []

    def close():
        if not group:
            return
        lost, restored = (sum(1 for e in group if e["state"] == s) for s in ("lost", "restored"))
        title = "Router: internet link lost" if lost else "Router: internet link restored" if restored else "Router: internet link message"
        texts = list(dict.fromkeys(e["text"] for e in group))
        out.append({"t": group[0]["t"], "kind": "router", "title": title, "severity": "warning" if lost else "info",
                    "detail": "; ".join(texts[:4]) + (f" ({len(group)} lines)" if len(group) > 1 else ""), "network_id": group[0]["net"]})
        group.clear()

    for e in found:
        if e["type"] == "login":
            out.append({"t": e["t"], "kind": "router", "title": "Router: successful login", "detail": e["text"],
                        "severity": "critical" if e["state"] != "home" else "info", "network_id": e["net"]})
            continue
        if group and (e["t"] - group[-1]["t"] > NEAR_S or e["net"] != group[-1]["net"]):
            close()
        group.append(e)
    close()
    return sorted(out, key=lambda e: e["t"])


def _receiver(now):
    try:
        with open(router_log.STATUS_FILE) as f:
            s = json.load(f)
        return {k: s.get(k) for k in ("saved", "last_line", "kept", "other_sender", "over_limit", "write_errors", "started")}
    except (OSError, ValueError):
        return None


def report(days=1, net_id=None, now=None, directory=None, outages=None, blips=None, inventory=None):
    """Everything the page shows apart from the line list, for the last `days` days. net_id None: every location."""
    import blipmon
    import outage_diag
    now = now or time.time()
    first_step = int((now - days * 86400) // STEP)
    since = first_step * STEP
    mine = lambda net: net_id is None or net == net_id
    with _lock:
        found = summaries(directory or router_log.LOG_DIR, since)
        counts, keys, wifi, dhcp, sorts, moves = Counter(), 0, {}, {}, {}, {}
        logins, wan, logstarts, firsts, lasts = [], [], [], [], []
        for s in found:
            firsts += [t for n, t in s.first.items() if mine(n)]
            lasts += [t for n, t in s.last.items() if mine(n)]
            for (step, net, kind, process), n in s.counts.items():
                if step >= first_step and mine(net):
                    counts[(step, kind, process)] += n
            logins += [x for x in s.logins if x[0] >= since and mine(x[1])]
            wan += [(x[0], x[2], x[3]) for x in s.wan if x[0] >= since and mine(x[1])]
            logstarts += [x[0] for x in s.logstarts if x[0] >= since and mine(x[1])]
            keys += sum(n for (step, net), n in s.keys.items() if step >= first_step and mine(net))
            for (step, net, mac), w in s.wifi.items():
                if step >= first_step and mine(net):
                    t = wifi.setdefault(mac, {"join": 0, "leave": 0, "failed": 0, "last": 0, "rssi": None, "reason": None, "ifaces": set(), "joined": []})
                    t["joined"] += w["joined"]
                    for k in ("join", "leave", "failed"):
                        t[k] += w[k]
                    if w["last"] >= t["last"]:
                        t["last"], t["rssi"], t["reason"] = w["last"], w["rssi"] or t["rssi"], w["reason"] or t["reason"]
                    t["ifaces"] |= w["ifaces"]
                    m = moves.setdefault(mac, Counter())
                    m[step * STEP] += w["join"] + w["leave"] + w["failed"]
            for (step, net, mac), d in sorted(s.dhcp.items(), key=lambda kv: kv[0][0]):
                if step >= first_step and mine(net):
                    t = dhcp.setdefault(mac, {"types": Counter(), "ip": None, "hostname": None, "first": d["first"], "last": 0})
                    t["types"].update(d["types"])
                    t["first"], t["last"] = min(t["first"], d["first"]), max(t["last"], d["last"])
                    t["ip"], t["hostname"] = d["ip"] or t["ip"], d["hostname"] or t["hostname"]
            for (net, kind, text), o in s.types.items():
                if mine(net):
                    recent = array("d", (t for t in o["times"] if t >= since))
                    if recent:
                        row = sorts.setdefault((kind, text), {"kind": kind, "shape": text, "times": array("d"), "example": ""})
                        row["times"].extend(recent)
                        row["example"] = o["example"]                      # files are oldest first

    total = sum(counts.values())
    in_range = [s for s, _, _ in counts]
    # the charts begin where the lines do: time before logging started must not look like quiet
    start = max(since, min(firsts)) if firsts else since
    if in_range:
        start = max(start, min(in_range) * STEP)
    step = chart_step(now - start)
    times = list(range(int(start // step) * step, int(now // step) * step + 1, step)) if total else []
    slot = {t: i for i, t in enumerate(times)}
    at = lambda t: slot.get(int(t // step) * step)
    volume, kinds, processes = [0] * len(times), Counter(), Counter()
    for (s, kind, process), n in counts.items():
        i = at(s * STEP)
        if i is not None:
            volume[i] += n
        kinds[kind] += n
        processes[(process, kind)] += n
    by_process = Counter()
    for (process, _), n in processes.items():
        by_process[process] += n

    sources, outside, home = {}, [0] * len(times), [0] * len(times)
    outcomes = Counter()
    for t, _, ip, via, outcome in sorted(logins):
        place = where(ip)
        row = sources.setdefault(ip, {"ip": ip, "where": place, "failed": 0, "rejected": 0, "success": 0, "other": 0,
                                      "first": t, "last": t, "via": set()})
        row[outcome] += 1
        row["last"] = t
        row["via"].add(via)
        outcomes[(place, outcome)] += 1
        i = at(t)
        if i is not None and outcome in ("failed", "rejected"):
            (home if place == "home" else outside)[i] += 1
    tried = {}
    for t, _, ip, _, outcome in sorted(logins):
        if outcome in ("failed", "rejected"):
            tried.setdefault(ip, []).append(t)
    for ip, row in sources.items():                    # the middle gap between attempts: a steady one suggests a program
        row["usual_gap_s"] = usual_gap(tried.get(ip, []))
    bad = lambda r: r["failed"] + r["rejected"]
    rows = sorted(sources.values(), key=lambda r: (-r["success"], -bad(r), -r["last"]))
    login = {"failed": sum(map(bad, rows)), "success": sum(r["success"] for r in rows), "other": sum(r["other"] for r in rows),
             "addresses": len(rows),
             "outside": {"failed": sum(bad(r) for r in rows if r["where"] != "home"), "addresses": sum(1 for r in rows if r["where"] != "home" and bad(r)),
                         "success": sum(r["success"] for r in rows if r["where"] != "home"),
                         "last": max((r["last"] for r in rows if r["where"] != "home" and bad(r)), default=None)},
             "home": {"failed": sum(bad(r) for r in rows if r["where"] == "home"), "addresses": sum(1 for r in rows if r["where"] == "home" and bad(r)),
                      "success": sum(r["success"] for r in rows if r["where"] == "home")},
             "series": {"outside": outside, "home": home},
             "sources": [{**r, "via": sorted(r["via"])} for r in rows[:100]],
             "recent": [{"t": t, "ip": ip, "via": via, "outcome": outcome, "where": where(ip)}
                        for t, _, ip, via, outcome in sorted(logins, reverse=True)[:100]]}

    outage_log = outage_diag.load_log(net_id) if outages is None else outages
    drops = blipmon.load_blips(net_id, since - DROP_BEFORE_S) if blips is None else blips
    covered_from = start if total else now
    link = compare_wan(sorted(wan), outage_log, drops, covered_from, now)
    outage_spans = logged_outages(outage_log, covered_from, now) if total else []
    drop_spans = internet_drops(drops, covered_from, now) if total else []
    types = list(sorts.values())
    for row in types:
        row["times"] = array("d", sorted(row["times"]))
    types.sort(key=lambda r: (-len(r["times"]), r["shape"]))
    trouble = near_trouble(types, outage_spans, drop_spans, covered_from, now)
    listed = []
    for i, row in enumerate(types):
        spread = [0] * len(times)
        for t in row["times"]:
            j = at(t)
            if j is not None:
                spread[j] += 1
        listed.append({"kind": row["kind"], "shape": row["shape"], "n": len(row["times"]), "first": row["times"][0], "last": row["times"][-1],
                       "example": redact(row["example"])[:500], "series": spread,
                       "near_outage": trouble["outage"]["types"][i], "near_drop": trouble["drop"]["types"][i]})
    unknown = [r for r in listed if r["kind"] == "unrecognised"]
    kind_series = {k: [0] * len(times) for k in KINDS if kinds[k]}
    for (s, kind, _), n in counts.items():
        i = at(s * STEP)
        if i is not None:
            kind_series[kind][i] += n
    link.update({s: sum(1 for e in wan if e[1] == s) for s in ("restored", "lost", "other")})
    link["events"] = link["events"][::-1][:200]
    link["outages_without_line"] = link["outages_without_line"][::-1][:100]

    inventory = _inventory(net_id) if inventory is None else inventory
    def spread(mac):
        out = [0] * len(times)
        for t, n in moves.get(mac, {}).items():
            i = at(t)
            if i is not None:
                out[i] += n
        return out

    wireless = [{**_device(mac, inventory), "series": spread(mac), "hostname": dhcp.get(mac, {}).get("hostname"), "joins": w["join"], "leaves": w["leave"], "usual_rejoin_s": usual_gap(w["joined"]),
                 "failed": w["failed"], "last": w["last"], "rssi": w["rssi"], "reason": w["reason"], "interfaces": sorted(w["ifaces"])}
                for mac, w in wifi.items()]
    wireless.sort(key=lambda r: (-(r["leaves"] + r["failed"]), -r["joins"], r["mac"]))
    leases = [{**_device(mac, inventory), "ip": d["ip"], "hostname": d["hostname"], "messages": sum(d["types"].values()),
               "types": dict(d["types"]), "first": d["first"], "last": d["last"]} for mac, d in dhcp.items()]
    leases.sort(key=lambda r: (r["familiar"] == "known", -r["last"]))
    asked = Counter()
    for d in dhcp.values():
        asked.update(d["types"])
    strangers = {}
    for r in wireless + leases:
        if r["familiar"] != "known":
            s = strangers.setdefault(r["mac"], {k: r[k] for k in ("mac", "name", "familiar", "private_address")} | {"hostname": None, "ip": None, "last": 0})
            s["hostname"], s["ip"], s["last"] = r.get("hostname") or s["hostname"], r.get("ip") or s["ip"], max(s["last"], r["last"])

    out = {"now": now, "days": days, "from": start, "step": step, "times": times, "total": total, "volume": volume,
           "kinds": [{"kind": k, "label": KINDS[k], "lines": kinds[k], "series": kind_series[k]} for k in KINDS if kinds[k]],
           "processes": [{"name": p, "lines": n} for p, n in by_process.most_common(30)],
           "logins": login, "wan": link, "wifi": wireless[:200],
           "dhcp": {"types": dict(asked), "devices": leases[:200]},
           "types": listed[:150], "types_total": len(listed),
           "near": {k: {"times": v["times"], "share_percent": v["share_percent"]} for k, v in trouble.items()},
           "timeline": {"outages": outage_spans[-1000:], "drops": drop_spans[-3000:], "wan": [{"t": t, "state": s} for t, s, _ in sorted(wan)][-1000:],
                        "logins": [t for t, _, _, _, o in sorted(logins) if o != "other"][-3000:]},
           "unfamiliar": sorted(strangers.values(), key=lambda s: -s["last"])[:100],
           "unrecognised": unknown[:60], "unrecognised_sorts": len(unknown),
           "keys_hidden": keys, "log_starts": sorted(logstarts)[-20:],
           "last_line": max(lasts, default=None), "receiver": _receiver(now)}
    out["notes"] = notes(out)
    return out


def _n(count, word, words=None):
    return f"{count} {word if count == 1 else words or word + 's'}"


def notes(r):
    """Plain-language points, most pressing first. Each says only what the lines support. Times are given as numbers
    ("at") for the page to show in the viewer's own format."""
    out = []

    def add(level, title, text, section, at=None):
        out.append({"level": level, "title": title, "text": text, "section": section, "at": at})

    if not r["total"]:
        add("warn", "No router lines in this period",
            "Nothing from the router is stored for this time range and location. This does not mean nothing happened.", "volume", r["last_line"])
        return out
    if r["now"] - r["last_line"] > 3600:
        add("warn", "The router has gone quiet",
            "No line has been stored for over an hour. Check the router's remote log setting and `netmon router-log`. Latest line:", "volume", r["last_line"])
    login = r["logins"]
    if login["success"]:
        add("bad" if login["outside"]["success"] else "warn", "Successful logins reported",
            f"{_n(login['success'], 'line reports', 'lines report')} a successful login, {login['outside']['success']} of them from outside the home network. "
            "Check that each one was you.", "logins")
    if login["outside"]["failed"]:
        add("bad", "Login attempts from outside your network",
            f"{_n(login['outside']['failed'], 'failed or rejected login line')} from {_n(login['outside']['addresses'], 'internet address', 'internet addresses')}. "
            "For these to be logged, the router's login must be reachable from the internet. If you do not need that, turn off web "
            "access from WAN (and remote app access) in the router's settings, and use a strong router password. Latest:",
            "logins", login["outside"]["last"])
    if login["home"]["failed"]:
        add("warn", "Failed logins from inside your network",
            f"{_n(login['home']['failed'], 'failed or rejected login line')} from {_n(login['home']['addresses'], 'private address', 'private addresses')}. "
            "A mistyped or out-of-date saved password does this; if nobody here was signing in, find which device has that address.", "logins")
    if login["failed"] and not login["success"]:
        add("info", "Successful logins are not seen",
            "No line in this period reports a successful login, and the login lines recognised here report only failures and rejections unless the "
            "router sends something else. So this log cannot show that nobody got in.", "logins")
    wan = r["wan"]
    if wan["restored"] or wan["lost"] or wan["other"]:
        text = f"{_n(wan['restored'], 'line says', 'lines say')} the WAN was restored; {_n(wan['lost'], 'line reports', 'lines report')} it lost or failing."
        if wan["restored"] and not wan["lost"]:
            text += " No loss lines arrived, so how long each interruption lasted cannot be read from the router."
        if wan["events"]:
            text += (f" {wan['lines_near_outage']} of {wan['restored'] + wan['lost'] + wan['other']} WAN lines fall close to an outage the monitor recorded"
                     + (f" (by coincidence alone, roughly {wan['chance_percent']}% would, as that much of the time is close to one)." if wan["chance_percent"] is not None else "."))
        add("warn", "The router reports internet link changes", text, "wan")
    elif wan["outages"]:
        add("info", "Outages without any WAN line",
            f"The monitor recorded {_n(wan['outages'], 'outage')} in the time these lines cover, and the router sent no WAN line.", "wan")
    if r["unfamiliar"]:
        unlisted = sum(1 for d in r["unfamiliar"] if d["familiar"] == "unlisted")
        add("warn", "Devices you have not approved",
            f"{_n(len(r['unfamiliar']), 'address', 'addresses')} in Wi-Fi or DHCP lines {'is' if len(r['unfamiliar']) == 1 else 'are'} not marked as known on the Devices page "
            f"({unlisted} not in its list at all). This often means a device not yet approved, or a phone using a private address.", "dhcp")
    busy = [d for d in r["wifi"] if d["leaves"] >= BUSY_LEAVES]
    if busy:
        d = busy[0]
        add("info", "Devices leaving Wi-Fi repeatedly",
            f"{_n(len(busy), 'device')} left Wi-Fi {BUSY_LEAVES} or more times; the most was {d['name'] or d['hostname'] or d['mac']} with {d['leaves']}. "
            "Sleeping devices do this normally, and so does weak signal; the lines alone do not say which.", "wifi")
    failed = sum(d["failed"] for d in r["wifi"])
    if failed:
        add("warn", "Wi-Fi sign-ins that failed", f"{_n(failed, 'failed Wi-Fi authentication or association')} in the lines. A wrong saved password is a common reason.", "wifi")
    naks = r["dhcp"]["types"].get("NAK", 0)
    if naks:
        add("info", "Address requests refused", f"The router refused {_n(naks, 'DHCP request')} (NAK).", "dhcp")
    if r["keys_hidden"]:
        add("info", "The router writes key values into its log",
            f"{_n(r['keys_hidden'], 'line')} labelled \"random key value\". The value is hidden on this page, but it is in the stored files and "
            "crosses your network unencrypted. What the router uses it for is not stated in the line.", "lines")
    if r["unrecognised_sorts"]:
        add("info", "Lines this page does not understand yet",
            f"{_n(r['unrecognised_sorts'], 'sort')} of unrecognised line. Look through them below for anything new.", "unrecognised")
    if r["log_starts"]:
        add("info", "Router logging started",
            "A \"klogd started\" line appears: the router, or its logging, was started or restarted. Latest:", "lines", r["log_starts"][-1])
    rx = r["receiver"] or {}
    if rx.get("over_limit") or rx.get("write_errors"):
        add("warn", "Some lines were not kept",
            f"Since the receiver started: {rx.get('over_limit', 0)} over the rate limit, {rx.get('write_errors', 0)} that could not be saved.", "volume")
    return out


# ----------------------------------------------------------------- the raw lines
CURSOR_RE = re.compile(r"^(router-\d{8}-\d{4}\.log):(\d{1,9})$")


def lines(days=1, net_id=None, kind=None, process=None, search="", before=None, limit=100, now=None, directory=None,
          sort=None, at=None, window=120):
    """Newest lines first, filtered. `before` is the "next" value of an earlier answer; lines arriving meanwhile do not shift it.
    `sort` is a message type as the report lists it. `at` (a time) shows the lines within `window` seconds of that moment
    instead of the last `days` days."""
    now = now or time.time()
    since, until = now - days * 86400, None
    if at:
        window = max(10, min(float(window), 3600))
        since, until = at - window, at + window
    limit = max(1, min(int(limit), 500))
    needle = (search or "")[:100].lower()
    # the fixed text a message type begins with, which every line of that type must contain
    start = re.split(r"N|<|\[hidden\]", sort or "")[0]
    m = CURSOR_RE.match(before or "")
    cursor = (m.group(1), int(m.group(2))) if m else None
    out = []
    for path in reversed(_wanted(directory or router_log.LOG_DIR, since)):
        if cursor and path.name > cursor[0]:
            continue
        try:
            rows = path.read_text(errors="replace").split("\n")[:-1]
        except FileNotFoundError:
            continue
        top = min(len(rows), cursor[1]) if cursor and path.name == cursor[0] else len(rows)
        for i in range(top - 1, -1, -1):
            if (needle and "hidden" not in needle and needle not in "[hidden]" and needle not in rows[i].lower()) or (start and start not in rows[i]):
                continue                                          # cheap tests first
            row = redact(rows[i])                                 # searched as shown, so hidden values cannot be probed
            if needle and needle not in row.lower():
                continue
            e = parse(row)
            if not e or e["t"] < since or (until and e["t"] > until) or (net_id and e["net"] != net_id):
                continue
            if (kind and e["kind"] != kind) or (process and e["process"] != process) or (sort and message_type(e) != sort):
                continue
            out.append({"t": e["t"], "kind": e["kind"], "process": e["process"], "text": e["line"]})
            if len(out) >= limit:
                return {"lines": out, "next": f"{path.name}:{i}"}
    return {"lines": out, "next": None}
