#!/usr/bin/env python3
"""Did real connections fail too, or only ping? Opens TCP connections to public servers on port 443 (no name lookup) and
makes small HTTPS requests by name, all at once. Run beside each drop burst (drop_probe.py) and each scheduled hop run
(hop_loss.py), so failures during drops can be compared with how often these fail normally.

Result: [{"target", "kind": "tcp"|"https", "ok", "ms", "error"}]. Any HTTP reply counts as success: the question is only whether
the connection works.
"""
import http.client
import logging
import socket
import time
from concurrent.futures import ThreadPoolExecutor

TIMEOUT_S = 3
TCP_TARGETS = ("1.1.1.1", "8.8.8.8", "9.9.9.9")
HTTPS_TARGETS = (("www.google.com", "/generate_204"), ("www.cloudflare.com", "/cdn-cgi/trace"))


def _tcp(ip):
    socket.create_connection((ip, 443), timeout=TIMEOUT_S).close()


def _https(host, path):
    c = http.client.HTTPSConnection(host, timeout=TIMEOUT_S)
    try:
        c.request("HEAD", path)
        c.getresponse()
    finally:
        c.close()


def _one(job):
    kind, target, call = job
    began = time.monotonic()
    try:
        call()
        error = None
    except Exception as e:
        error = type(e).__name__
    return {"target": target, "kind": kind, "ok": error is None, "ms": round((time.monotonic() - began) * 1000), "error": error}


def run():
    jobs = [("tcp", ip, lambda ip=ip: _tcp(ip)) for ip in TCP_TARGETS]
    jobs += [("https", h, lambda h=h, p=p: _https(h, p)) for h, p in HTTPS_TARGETS]
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        return list(pool.map(_one, jobs))


def run_safely():
    try:
        return run()
    except Exception as e:
        logging.warning("web check failed: %s", e)
        return []


def failed(record):
    """(failed, tried) for one stored record; (0, 0) for records made before these checks existed."""
    web = record.get("web") or []
    return sum(1 for w in web if not w["ok"]), len(web)


def finding(probes, scheduled):
    """One plain sentence comparing connections during drops with scheduled runs, or None when no drop has been checked.
    Only bursts where packets were actually being lost count: a burst that ran after recovery says nothing."""
    lossy = [failed(p) for p in probes if p.get("web") and p.get("kind") in ("clean_outage", "partial_loss", "modem_down")]
    if not lossy:
        return None
    hit = sum(1 for f, _ in lossy if f)
    text = (f"Real connections (TCP and HTTPS) were tested during {len(lossy)} lossy drop(s): at least one failed in {hit}, "
            f"{sum(f for f, _ in lossy)} of {sum(n for _, n in lossy)} attempts in all.")
    normal = [failed(r) for r in scheduled if r.get("web")]
    if normal:
        text += f" In scheduled checks they failed {sum(f for f, _ in normal)} of {sum(n for _, n in normal)} times."
    return text
