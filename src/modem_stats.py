#!/usr/bin/env python3
"""Cable-modem signal levels: the evidence cable providers can't argue with.
Downstream/upstream power, signal-to-noise (SNR/MER) and the corrected /
uncorrectable error counters come from the modem's own status page. Bad levels
or climbing uncorrectables mean the problem is on the provider's cable plant.

Most cable modems serve their status page on the LAN side (often
http://192.168.100.1/ ). Set the URL (and login, if the modem needs one) per
location on the Locations page. If the Pi can't reach the modem (a gateway in
router mode may hide it), nothing is collected and that is reported plainly.

This parser reads the HTML tables most modems use (Arris/Motorola/Netgear-style
status pages). Pages built differently won't parse: run `netmon modem-test` to
see exactly what was understood, or `netmon modem-test saved_page.html` to try a
saved copy; send me the page and I can add support for it.

Typical healthy ranges (DOCSIS 3.0/3.1): downstream power -7..+7 dBmV, SNR 33 dB
or better (256-QAM), upstream power 35..51 dBmV, uncorrectable errors ~0.
Metrics: modem_ds_power_min/max, modem_ds_snr_min, modem_ds_locked, modem_ds_channels,
modem_us_power_min/max, modem_us_channels, modem_levels_bad,
modem_corrected_delta, modem_uncorrected_delta.  Snapshot: data/modem_snapshot.json
"""
import json
import logging
import os
import re
import sys
import time
from html.parser import HTMLParser
from urllib.parse import urlparse

import requests

import config
import netsettings
from network_id import get_network_id

SNAPSHOT = config.DATA_DIR / "modem_snapshot.json"
STATE = config.state_file("modem_stats.json")
LIMITS = {"ds_power": (-8.0, 8.0), "ds_snr_min": 30.0, "us_power": (35.0, 51.0)}


def modem_host(net_id):
    """The modem's LAN address to ping: the host of the status-page URL saved for this location
    (Locations page), or the address almost every cable modem answers on if none was saved.
    Used for a plain reachability ping, which needs no login, unlike the signal-level page above."""
    cfg = netsettings.get(net_id).get("modem") or {}
    if cfg.get("url"):
        try:
            host = urlparse(cfg["url"]).hostname
            if host:
                return host
        except ValueError:
            pass
    return config.get("MODEM_IP", "192.168.100.1")


# ---------------------------------------------------------------------- parsing
class _Tables(HTMLParser):
    """Collects every <table> as a list of rows of cell text (nested tables flattened into their own entries)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables, self._stack, self._row, self._cell = [], [], None, None
        self.headings = []            # text seen outside tables, remembered per table start for classification
        self._heading_buf, self.table_headings = [], []

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.table_headings.append(" ".join(self._heading_buf[-6:]).lower())
            self._stack.append([])
        elif tag == "tr" and self._stack:
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None and self._stack:
            if any(c for c in self._row):
                self._stack[-1].append(self._row)
            self._row = None
        elif tag == "table" and self._stack:
            self.tables.append(self._stack.pop())

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)
        elif not self._stack and data.strip():
            self._heading_buf.append(data.strip())


COLUMNS = [  # (key, header regex)
    ("uncorr", r"uncorrect|uncorrected"), ("corr", r"corrected|correctable"), ("snr", r"snr|mer"), ("power", r"power|pwr|dbmv|level"),
    ("freq", r"freq"), ("lock", r"lock"), ("channel", r"channel id|^ch(annel)?( id)?$|^id$|channel"), ("mod", r"modulation|qam"),
]


def _number(text):
    m = re.search(r"-?\d+(?:\.\d+)?", (text or "").replace(",", ""))
    return float(m.group()) if m else None


def _map_header(row):
    mapping = {}
    for i, cell in enumerate(row):
        c = cell.lower()
        for key, rx in COLUMNS:
            if key not in mapping.values() and re.search(rx, c):
                mapping[i] = key
                break
    return mapping


def parse(html):
    """-> {"downstream": [channel dicts], "upstream": [...]} or raises ValueError if no signal tables are found."""
    p = _Tables()
    p.feed(html)
    out = {"downstream": [], "upstream": []}
    for table, heading in zip(p.tables, p.table_headings):
        for hi, row in enumerate(table[:4]):                         # header may follow a title row
            mapping = _map_header(row)
            keys = set(mapping.values())
            if "power" in keys and len(keys) >= 3:
                break
        else:
            continue
        direction = "downstream" if ({"snr", "corr", "uncorr"} & keys) else "upstream"
        if "upstream" in heading and "downstream" not in heading and not ({"snr", "corr", "uncorr"} & keys):
            direction = "upstream"
        for row in table[hi + 1:]:
            if len(row) < len(mapping) or not any(_number(c) is not None for c in row):
                continue
            ch = {key: row[i] for i, key in mapping.items() if i < len(row)}
            rec = {"channel": ch.get("channel"), "lock": ch.get("lock"), "mod": ch.get("mod"), "freq_mhz": None,
                   "power": _number(ch.get("power")), "snr": _number(ch.get("snr")),
                   "corr": _number(ch.get("corr")), "uncorr": _number(ch.get("uncorr"))}
            f = _number(ch.get("freq"))
            if f is not None:
                rec["freq_mhz"] = round(f / 1e6, 1) if f > 1e5 else f
            if rec["power"] is None:
                continue
            out[direction].append(rec)
    if not out["downstream"] and not out["upstream"]:
        raise ValueError("no signal-level tables found on that page")
    return out


# -------------------------------------------------------------------- evaluation
def evaluate(parsed):
    """Aggregates and out-of-range findings for one reading."""
    ds, us = parsed["downstream"], parsed["upstream"]
    locked = [c for c in ds if not c.get("lock") or "lock" in c["lock"].lower() and "not" not in c["lock"].lower() and "unlock" not in c["lock"].lower()]
    agg = {"ds_channels": len(ds), "ds_locked": len(locked), "us_channels": len(us),
           "corrected": sum(c["corr"] or 0 for c in ds), "uncorrected": sum(c["uncorr"] or 0 for c in ds)}
    pw = [c["power"] for c in ds]
    snr = [c["snr"] for c in ds if c["snr"] is not None]
    upw = [c["power"] for c in us]
    if pw:
        agg["ds_power_min"], agg["ds_power_max"] = min(pw), max(pw)
    if snr:
        agg["ds_snr_min"] = min(snr)
    if upw:
        agg["us_power_min"], agg["us_power_max"] = min(upw), max(upw)
    problems = []
    lo, hi = LIMITS["ds_power"]
    if pw and (min(pw) < lo or max(pw) > hi):
        problems.append(f"downstream power {min(pw):+.1f} to {max(pw):+.1f} dBmV is outside {lo:+.0f}..{hi:+.0f}")
    if snr and min(snr) < LIMITS["ds_snr_min"]:
        problems.append(f"downstream SNR as low as {min(snr):.1f} dB (should be {LIMITS['ds_snr_min']:.0f}+)")
    ulo, uhi = LIMITS["us_power"]
    if upw and (min(upw) < ulo or max(upw) > uhi):
        problems.append(f"upstream power {min(upw):.1f} to {max(upw):.1f} dBmV is outside {ulo:.0f}..{uhi:.0f}")
    if ds and len(locked) < len(ds):
        problems.append(f"{len(ds) - len(locked)} of {len(ds)} downstream channels are not locked")
    agg["problems"] = problems
    agg["levels_bad"] = len(problems)
    return agg


def detail_text():
    """Sentence for the cable-signal alert: what is out of range, from the latest snapshot."""
    try:
        with open(SNAPSHOT) as f:
            snap = json.load(f)
        if snap.get("network_id") in (None, get_network_id()) and snap["summary"]["problems"]:
            return "Latest reading: " + "; ".join(snap["summary"]["problems"]) + ". Cable signal faults are the provider's to fix."
    except (OSError, ValueError, KeyError):
        pass
    return ""


def fetch(url, user="", password="", timeout=8):
    r = requests.get(url, auth=(user, password) if user else None, timeout=timeout)
    r.raise_for_status()
    return r.text


def delta(cur, prev):
    return cur - prev if prev is not None and cur >= prev else (cur if prev is None else cur)      # counter reset = reboot: count from zero


def main(argv=None):
    argv = argv or sys.argv[1:]
    config.setup_logging("modem_stats")
    if argv and argv[0].endswith((".html", ".htm")):                    # offline test of a saved page
        parsed = parse(open(argv[0], encoding="utf-8", errors="replace").read())
        agg = evaluate(parsed)
        print(json.dumps({"parsed": parsed, "summary": agg}, indent=1))
        return 0
    nid = get_network_id()
    cfg = netsettings.get(nid).get("modem") or {}
    if not cfg.get("url"):
        print("No cable modem is set up for this location. Add its status-page address on the Locations page (often http://192.168.100.1/).")
        return 0
    try:
        html = fetch(cfg["url"], cfg.get("user", ""), cfg.get("password", ""))
    except Exception as e:
        print(f"Could not reach the modem at {cfg['url']}: {e}")
        logging.error("modem fetch failed: %s", e)
        return 1
    try:
        parsed = parse(html)
    except ValueError as e:
        print(f"Reached the modem but could not read its signal tables ({e}). Save the page and run: netmon modem-test page.html")
        return 1
    agg = evaluate(parsed)
    try:
        with open(STATE) as f:
            prev = json.load(f)
    except (OSError, ValueError):
        prev = {}
    pc = prev.get("corrected") if prev.get("network_id") == nid else None
    pu = prev.get("uncorrected") if prev.get("network_id") == nid else None
    dc, du = delta(agg["corrected"], pc), delta(agg["uncorrected"], pu)
    with open(STATE, "w") as f:
        json.dump({"network_id": nid, "corrected": agg["corrected"], "uncorrected": agg["uncorrected"], "t": time.time()}, f)
    snap = {"network_id": nid, "time": time.time(), "parsed": parsed, "summary": agg}
    tmp = f"{SNAPSHOT}.tmp"
    with open(tmp, "w") as f:
        json.dump(snap, f)
    os.replace(tmp, SNAPSHOT)
    base = f"host={config.HOSTNAME},network_id={nid}"
    fields = {"modem_levels_bad": agg["levels_bad"], "modem_corrected_delta": dc, "modem_uncorrected_delta": du, "modem_ds_channels": agg["ds_channels"],
              "modem_ds_locked": agg["ds_locked"], "modem_us_channels": agg["us_channels"]}
    for k in ("ds_power_min", "ds_power_max", "ds_snr_min", "us_power_min", "us_power_max"):
        if k in agg:
            fields[f"modem_{k}"] = agg[k]
    try:
        requests.post(config.INFLUX_WRITE_URL, data="\n".join(f"{k},{base} value={v}" for k, v in fields.items()), timeout=5)
    except Exception as e:
        logging.error("could not write modem metrics: %s", e)
    print(f"{agg['ds_channels']} downstream / {agg['us_channels']} upstream channels; "
          + ("OK" if not agg["problems"] else "PROBLEMS: " + "; ".join(agg["problems"])) + f"; new uncorrectable errors since last check: {du:.0f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
