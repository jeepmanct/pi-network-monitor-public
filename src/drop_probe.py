#!/usr/bin/env python3
"""A short burst of fast pings at the moment of a drop, to tell a clean outage from partial loss.

When the drop monitor sees a drop begin (and when the once-a-minute check fails), a background thread sends BURST pings 0.2 s apart
to the modem, the provider's first hops and several independent destinations at once. The result, kept per drop in
data/drop_probes.json, says which kind of break it was:

  clean_outage   the modem answered but nothing beyond it did: a full break after the modem
  partial_loss   some packets (or some destinations) still got through: a degraded line, not a full outage
  modem_down     the modem itself stopped answering: the cable to it or the modem
  recovered      everything answered by the time the burst ran: the drop was already over

A burst is also taken when only the provider's first hop stops answering (source "hop"). It marks the minute so capture.py
keeps its packets and the Live Drops page lists it, but it is not a drop of the connection: load() leaves it out unless asked,
so reports and evidence never count it.

Never run on the one-second ping loop's own thread. Metric: drop_probe_loss_percent{target=modem|first_hop|internet}.
"""
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

import archive
import config
import hop_loss
import netsetup
import web_check
from network_id import as_ids, get_network_id

LOG_FILE = config.DATA_DIR / "drop_probes.json"
LOG_MAX = 3000
BURST = 8                       # packets, 0.2 s apart: about two seconds
MIN_GAP_S = 20                  # a long outage must not turn into a ping storm: one burst per this many seconds
HOP_GAP_S = 300                 # a hop that merely limits ping replies can "drop" all day: one burst per this many seconds
HOP_MAX = 500                   # and its entries never push the real drops out of the log
KINDS = {"clean_outage": "Clean outage (modem answered, nothing beyond)", "partial_loss": "Partial loss",
         "modem_down": "Modem did not answer", "recovered": "Already recovered"}
_lock = threading.Lock()


def kinds(w=netsetup.UNSET):
    """KINDS with the gateway named for the network's setup."""
    return dict(KINDS, clean_outage=f"Clean outage ({w.hop1} answered, nothing beyond)", modem_down=f"{w.Hop1} did not answer")


def classify(result, mark=hop_loss.LOSS_MARK):
    """The kind of break one burst shows. `result` is hop_loss.measure() output."""
    gw = result.get("gateway")
    dests = result.get("dests", [])
    if gw and gw["loss"] >= 100:
        return "modem_down"
    if dests and all(d["loss"] >= 100 for d in dests):
        return "clean_outage"
    lossy = [d["loss"] for d in dests] + [h["loss"] for h in hop_loss.counted_hops(result)]
    if gw and gw["loss"] > 0:
        lossy.append(gw["loss"])
    return "partial_loss" if any(x > 0 for x in lossy) else "recovered"


def load(net_id=None, since=0, hops=False):
    try:
        with open(LOG_FILE) as f:
            log = json.load(f)
    except (OSError, ValueError):
        log = []
    log = archive.with_archive("drop_probes", log, since)
    return [r for r in log if r["t"] >= since and (net_id is None or r.get("network_id") in (None, *as_ids(net_id)))
            and (hops or r.get("source") != "hop")]


def _save(entry):
    log = archive.read_log(LOG_FILE)
    log.append(entry)
    extra = {id(r) for r in [r for r in log if r.get("source") == "hop"][:-HOP_MAX]}
    archive.spill("drop_probes", [r for r in log if id(r) in extra])
    log = [r for r in log if id(r) not in extra]
    archive.spill("drop_probes", log[:-LOG_MAX])
    tmp = f"{LOG_FILE}.tmp"
    with open(tmp, "w") as f:
        json.dump(log[-LOG_MAX:], f)
    os.replace(tmp, LOG_FILE)


def influx_lines(entry, base):
    gw, hops, dests = entry.get("gateway"), hop_loss.counted_hops(entry), entry.get("dests", [])
    lines = [f"drop_probe_clean,{base} value={1 if entry['kind'] == 'clean_outage' else 0}"]
    if gw:
        lines.append(f"drop_probe_loss_percent,{base},target=modem value={gw['loss']}")
    if hops:
        lines.append(f"drop_probe_loss_percent,{base},target=first_hop value={hops[0]['loss']}")
    if dests:
        lines.append(f"drop_probe_loss_percent,{base},target=internet value={round(sum(d['loss'] for d in dests) / len(dests), 1)}")
    return lines


def run(start=None, source="drop", count=BURST, measure=hop_loss.measure, now=time.time):
    """Take one burst now and record it. Returns the entry, or None when one was taken less than MIN_GAP_S ago."""
    with _lock:
        t = now()
        # a hop burst never holds back the burst for a real drop that follows it
        hop = source == "hop"
        if load(since=t - MIN_GAP_S, hops=hop) or hop and any(r.get("source") == "hop" for r in load(since=t - HOP_GAP_S, hops=True)):
            return None
        nid = get_network_id()
        with ThreadPoolExecutor(max_workers=1) as pool:        # connections are tried while the pings run
            web = pool.submit(web_check.run_safely)
            result = measure(count=count, interval=0.2, net_id=nid)
            result = dict(result, web=web.result())
        result = hop_loss.mark_silent(result, hop_loss.silent_hops(hop_loss.load_log()))
        entry = {"t": t, "start": start or t, "source": source, "network_id": nid, "count": count, "kind": classify(result), **result}
        try:
            _save(entry)
        except OSError as e:
            logging.error("could not save drop probe: %s", e)
    if hop:
        return entry
    try:
        requests.post(config.INFLUX_WRITE_URL, data="\n".join(influx_lines(entry, f"host={config.HOSTNAME},network_id={nid}")), timeout=5)
    except Exception as e:
        logging.error("could not write drop probe metrics: %s", e)
    return entry


def run_safely(start=None, source="drop"):
    """For callers that must never fail because of this (drop monitor, connection check)."""
    try:
        e = run(start, source)
        if e:
            logging.info("Drop probe: %s", e["kind"])
    except Exception as ex:
        logging.error("Drop probe failed: %s", ex)


def start_background(start=None, source="drop"):
    """Fire and forget, so the caller's loop is never held up."""
    threading.Thread(target=run_safely, args=(start, source), daemon=True).start()


def near(entries, start, end, slack=60):
    """The probes taken during [start, end] (seconds since epoch), allowing `slack` either side."""
    return [e for e in entries if start - slack <= e["t"] <= end + slack]


if __name__ == "__main__":
    print(json.dumps(run(source="manual"), indent=1))
