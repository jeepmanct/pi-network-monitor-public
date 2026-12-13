#!/usr/bin/env python3
"""Minimal DNS over UDP, with no extra package: one A-record query, timed.

Used by the drop monitor for two things:
  * a once-a-second lookup to a public resolver (ordinary traffic that is not ping, so a drop it also sees cannot be put down
    to routers giving ping low priority)
  * finding the provider's own DNS server: asking whoami.akamai.net through the modem returns the address of the resolver
    that did the lookup, which is the provider's (the modem forwards to it)
"""
import random
import socket
import struct
import time

WHOAMI = "whoami.akamai.net"


A, TXT = 1, 16


def build_query(name, qid, qtype=A):
    header = struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0)           # recursion desired, one question
    qname = b"".join(bytes([len(p)]) + p.encode("ascii") for p in name.rstrip(".").split(".")) + b"\0"
    return header + qname + struct.pack(">HH", qtype, 1)                # class IN


def _skip_name(data, i):
    while True:
        n = data[i]
        if n == 0:
            return i + 1
        if n & 0xC0 == 0xC0:                                              # compression pointer ends the name
            return i + 2
        i += n + 1


def parse_answer(data, qid, qtype=A):
    """A-record addresses (or TXT strings) in a reply to query `qid`. Raises ValueError if it is not a good answer to that query."""
    if len(data) < 12:
        raise ValueError("short reply")
    rid, flags, qd, an = struct.unpack(">HHHH", data[:8])
    if rid != qid or not flags & 0x8000:
        raise ValueError("not our reply")
    if flags & 0x000F:
        raise ValueError(f"DNS error code {flags & 0x000F}")
    i = 12
    for _ in range(qd):
        i = _skip_name(data, i) + 4
    out = []
    for _ in range(an):
        i = _skip_name(data, i)
        rtype, _cls, _ttl, rdlen = struct.unpack(">HHIH", data[i:i + 10])
        i += 10
        if qtype == A and rtype == A and rdlen == 4:
            out.append(socket.inet_ntoa(data[i:i + 4]))
        elif qtype == TXT and rtype == TXT:
            j, parts = i, []
            while j < i + rdlen:
                n = data[j]
                parts.append(data[j + 1:j + 1 + n].decode("utf-8", "replace"))
                j += n + 1
            out.append("".join(parts))
        i += rdlen
    return out


def query(server, name, timeout=1.0, qtype=A):
    """(milliseconds, [addresses or TXT strings]) for one lookup of `name` at `server`. Raises OSError or ValueError on failure."""
    qid = random.randrange(1, 0xFFFF)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        t0 = time.monotonic()
        s.sendto(build_query(name, qid, qtype), (server, 53))
        while True:
            data, _addr = s.recvfrom(1500)
            try:
                return round((time.monotonic() - t0) * 1000, 2), parse_answer(data, qid, qtype)
            except ValueError as e:
                if str(e) != "not our reply":
                    raise


def provider_resolver(via, timeout=2.0):
    """The address of the DNS server that resolves for `via` (the modem), or None."""
    try:
        _ms, addrs = query(via, WHOAMI, timeout)
        return addrs[0] if addrs else None
    except (OSError, ValueError):
        return None


def network_owner(ip, server="1.1.1.1", timeout=2.0):
    """{"asn": 64500, "owner": "EXAMPLE-NET - Example Cable Corp., US"} for a public IPv4 address, from Team Cymru's public
    DNS service (only the router's address is sent), or None when it is not announced on the internet or the lookup failed."""
    try:
        rev = ".".join(reversed(ip.split(".")))
        _ms, txt = query(server, f"{rev}.origin.asn.cymru.com", timeout, TXT)
        if not txt:
            return None
        asn = int(txt[0].split("|")[0].split()[0])
        _ms, info = query(server, f"AS{asn}.asn.cymru.com", timeout, TXT)
        owner = info[0].split("|")[-1].strip() if info else ""
        return {"asn": asn, "owner": owner}
    except (OSError, ValueError, IndexError):
        return None
