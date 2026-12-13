#!/usr/bin/env python3
"""Was it beyond the modem? For each outage and short drop, look at what the modem-ping
(modem_link.py: modem_reachable, written every minute and again during every failed check)
said while the internet was down.

  beyond      the modem answered every reading in the window, the internet did not: the break
              is past the modem's LAN port (the line or the provider's network)
  modem_down  at least one modem reading failed: the break includes the Pi-to-modem side
              (cable, port, the modem itself), so it is NOT evidence against the provider
  no_reading  no modem reading fell in the window (too short to catch, or the ping was not running)

Only windows that start after the first modem reading are counted; earlier ones are listed as
"before the modem check began" so the headline never claims more than was measured.
"""
import bisect

import config
from network_id import get_network_id, influx_scope
from spans import within

PAD_S = 30                      # readings this long before / after a window still count (the ping runs every 60 s)
TABLE_ROWS = 25                 # per-event rows shown in a PDF

LABELS = {"beyond": "Modem answered", "modem_down": "Modem also unreachable", "no_reading": "No modem reading", "before": "Before modem check began"}


def _influx(sql):
    import requests
    r = requests.get(config.INFLUX_QUERY_URL, params={"db": config.INFLUX_DB, "q": sql, "epoch": "s"}, timeout=10)
    r.raise_for_status()
    try:
        s = r.json()["results"][0]["series"][0]
    except (KeyError, IndexError):
        return []
    return [dict(zip(s["columns"], row)) for row in s["values"]]


def _scope(nid):
    return influx_scope(nid)


def first_reading(nid, query=_influx):
    """Time (epoch seconds) of the first modem reading stored for this location, or None."""
    rows = query(f"SELECT first(value) AS v FROM modem_reachable WHERE {_scope(nid)}")
    return rows[0]["time"] if rows else None


def readings(nid, a, b, query=_influx):
    """Sorted [(t, value)] of modem_reachable between a and b (epoch seconds)."""
    rows = query(f"SELECT value FROM modem_reachable WHERE time >= {int(a)}s AND time <= {int(b)}s AND {_scope(nid)} ORDER BY time ASC")
    return sorted((r["time"], r["value"]) for r in rows if r.get("value") is not None)


def classify(start, end, series, first_t):
    """One window's verdict. `series` is the sorted [(t, value)] list; `first_t` the first reading ever (or None)."""
    if first_t is None or start < first_t:
        return "before" if first_t is not None else "no_reading"
    lo = bisect.bisect_left(series, (start - PAD_S, float("-inf")))
    hi = bisect.bisect_right(series, (end + PAD_S, float("inf")))
    inside = series[lo:hi]
    if not inside:
        return "no_reading"
    return "modem_down" if any(v < 1 for _t, v in inside) else "beyond"


def classify_outage(start, end, nid=None, query=_influx):
    """Verdict for one finished outage (epoch seconds); used when the outage is logged."""
    nid = nid or get_network_id()
    return classify(start, end, readings(nid, start - PAD_S, end + PAD_S, query), first_reading(nid, query))


def analyze(nid, outages, drops, query=_influx):
    """Verdicts for outages ([{"start","end"} epoch seconds, plus any other keys]) and drops ([{"t","seconds"}]).
    A drop that falls inside an outage window is not counted twice. Returns a dict for summarize() and the PDFs."""
    spans = [(o["start"], o["end"]) for o in outages]
    hit = within(spans, PAD_S)
    drops = [d for d in drops if not hit(d["t"])]
    windows = spans + [(d["t"], d["t"] + d["seconds"]) for d in drops]
    if not windows:
        return {"events": [], "first": None}
    first_t = first_reading(nid, query)
    series = readings(nid, min(a for a, _ in windows) - PAD_S, max(b for _, b in windows) + PAD_S, query) if first_t is not None else []
    events = [{"kind": "outage", "t": o["start"], "seconds": o["end"] - o["start"], "modem": classify(o["start"], o["end"], series, first_t)} for o in outages]
    events += [{"kind": "drop", "t": d["t"], "seconds": d["seconds"], "modem": classify(d["t"], d["t"] + d["seconds"], series, first_t)} for d in drops]
    events.sort(key=lambda e: e["t"])
    return {"events": events, "first": first_t}


def summarize(result):
    """{"counted", "beyond", "modem_down", "no_reading", "before", "headline", "note"} from analyze()'s result."""
    ev = result["events"]
    n = {k: sum(1 for e in ev if e["modem"] == k) for k in LABELS}
    counted = n["beyond"] + n["modem_down"] + n["no_reading"]
    out = dict(n, counted=counted, first=result.get("first"), headline=None)
    if not counted:
        out["headline"] = ("No outage or drop yet has a modem reading to compare against." if ev else None)
        return out
    pct = round(100 * n["beyond"] / counted)
    split = {k: [sum(1 for e in ev if e["kind"] == k and e["modem"] == "beyond"),
                 sum(1 for e in ev if e["kind"] == k and e["modem"] in ("beyond", "modem_down", "no_reading"))] for k in ("outage", "drop")}
    parts = [f"{n['beyond']} of {counted} outages and drops ({pct}%): the modem answered at the time while the internet did not "
             f"(outages {split['outage'][0]} of {split['outage'][1]}, short drops {split['drop'][0]} of {split['drop'][1]})"]
    if n["modem_down"]:
        parts.append(f"the modem itself was unreachable in {n['modem_down']}")
    if n["no_reading"]:
        parts.append(f"no modem reading fell inside {n['no_reading']}")
    out["headline"] = "; ".join(parts) + "."
    return out


def table_events(events, limit=TABLE_ROWS):
    """The per-event rows a PDF shows, in time order: every modem_down event first in line, then the most recent of the rest."""
    down = [e for e in events if e["modem"] == "modem_down"][-limit:]
    rest = [e for e in events if e["modem"] != "modem_down"][-(limit - len(down)):] if len(down) < limit else []
    return sorted(down + rest, key=lambda e: e["t"])


def method_note(ip=None):
    where = f"its address {ip}" if ip else "its own LAN address (normally 192.168.100.1)"
    return (f"The monitor pings the cable modem at {where} every minute and again during every failed "
            "internet check. If the modem answers throughout a drop while the internet does not, the break is on the far side of the modem's "
            "LAN port: the line or the provider's network. This shows the cable, port and modem were reachable from the monitor; it does not "
            "show which part of the provider's network failed, and a drop shorter than the check interval is judged by the modem reading "
            "nearest to it (within 30 s) or has none at all (counted separately). Where the modem itself was unreachable, that event is not attributed to the provider.")


def section(nid, outages, drops, query=_influx):
    """Everything a PDF needs, or None when there is nothing to report. Never raises: this is a supporting section."""
    try:
        result = analyze(nid, outages, drops, query)
        summary = summarize(result)
    except Exception:
        return None
    if not result["events"]:
        return None
    summary["events"] = [e for e in result["events"] if e["modem"] != "before"]
    return summary
