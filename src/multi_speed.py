#!/usr/bin/env python3
"""Multi-server speed test. One speedtest server can't tell you WHY a line is
slow. This tests your provider's own server and a few servers on other
networks, then compares: fast to the provider's own server but slow to everyone
else points at congested or throttled peering between the provider and the
wider internet; slow to all of them points at the line itself.

Servers come from `speedtest -L`; "the provider's" are those whose name or host
matches the provider's name (from the Locations page), the detected network
owner, or the domain of your first provider hops (e.g. alphanet.net).

Metrics: multispeed_down_mbps, multispeed_up_mbps, multispeed_ping_ms
         {server=<id>, kind=isp|other, sname=<name>}.   Log: data/multispeed.json
"""
import json
import logging
import re
import statistics
import subprocess
import time

import requests

import config
import netsettings
from network_id import as_ids, get_network_id

LOG = config.DATA_DIR / "multispeed.json"
LOG_MAX = 600
MAX_OTHER = config.get_int("MULTISPEED_MAX_OTHER", 3)
GENERIC = {"inc", "systems", "llc", "corp", "corporation", "company", "communications", "business", "online", "internet", "net", "services", "telecom",
           "network", "networks", "broadband", "the", "and", "of", "usa", "us", "as"}


def keywords(provider_name="", isp_org="", hop_names=()):
    """Words that identify the provider in a server's name or hostname."""
    words = set()
    for text in (provider_name, re.sub(r"^AS\d+\s*", "", isp_org or "")):
        words |= {w for w in re.findall(r"[a-z]{4,}", text.lower()) if w not in GENERIC}
    for name in hop_names:
        parts = (name or "").lower().split(".")
        if len(parts) >= 2:
            dom = parts[-2]
            dom = re.sub(r"(net|com|usa|isp)$", "", dom) if len(dom) > 6 else dom       # alphanet -> alpha
            if len(dom) >= 4 and dom not in GENERIC:
                words.add(dom)
    if words & PROVIDER_ALIASES:                                  # one company, several names
        words |= PROVIDER_ALIASES
    return words


PROVIDER_ALIASES = set()                             # names one company share (empty in the public copy)


def reclassify(rows, words):
    """Stored results with the provider's servers marked again from `words`, so a result recorded before the provider was
    recognised (or under another of its names) is still shown as the provider's own server."""
    if not words:
        return rows
    hit = lambda s: any(w in f"{s.get('name', '')} {s.get('host', '')}".lower() for w in words)
    return [dict(r, kind="isp") if r.get("kind") != "isp" and hit(r.get("server") or {}) else r for r in rows]


def classify(servers, words, max_other=MAX_OTHER):
    """Pick the provider's closest server plus up to `max_other` servers from different other networks."""
    isp, other, seen = None, [], set()
    for s in servers:                                         # the list is ordered by distance
        label = f"{s.get('name', '')} {s.get('host', '')}".lower()
        if words and any(w in label for w in words):
            isp = isp or {**s, "kind": "isp"}
        elif s.get("name") not in seen and len(other) < max_other:
            seen.add(s.get("name"))
            other.append({**s, "kind": "other"})
    return ([isp] if isp else []) + other


def list_servers():
    out = subprocess.run([config.SPEEDTEST_BIN, "--accept-license", "--accept-gdpr", "-L", "-f", "json"], capture_output=True, text=True, timeout=60).stdout
    return json.loads(out)["servers"]


def run_server(server_id):
    out = subprocess.run([config.SPEEDTEST_BIN, "--accept-license", "--accept-gdpr", "-s", str(server_id), "-f", "json"],
                         capture_output=True, text=True, timeout=120).stdout
    d = json.loads(out)
    return {"down": round(d["download"]["bandwidth"] / 125000, 1), "up": round(d["upload"]["bandwidth"] / 125000, 1), "ping": round(d["ping"]["latency"], 1)}


# ----------------------------------------------------------------- analysis
def load(network_id=None, since=0):
    try:
        with open(LOG) as f:
            rows = json.load(f)
    except (OSError, ValueError):
        return []
    return [r for r in rows if r["t"] >= since and (network_id is None or r.get("network_id") in (None, *as_ids(network_id)))]


MIN_TESTS = 3          # per server before any conclusion: one slow reading is usually just a busy test server


def compare(rows, provider="your provider"):
    """Per-server averages and a plain-language comparison of the provider's server with the others."""
    by = {}
    for r in rows:
        s = by.setdefault(r["server"]["id"], {"id": r["server"]["id"], "name": r["server"]["name"], "location": r["server"].get("location", ""),
                                              "kind": r["kind"], "down": [], "up": [], "ping": []})
        s["down"].append(r["down"]); s["up"].append(r["up"]); s["ping"].append(r["ping"])
    servers = [{**{k: v for k, v in s.items() if k not in ("down", "up", "ping")}, "tests": len(s["down"]),
                "down": round(statistics.mean(s["down"]), 1), "up": round(statistics.mean(s["up"]), 1), "ping": round(statistics.mean(s["ping"]), 1)}
               for s in by.values()]
    servers.sort(key=lambda s: (s["kind"] != "isp", -s["down"]))
    isp = [s for s in servers if s["kind"] == "isp"]
    others = [s for s in servers if s["kind"] == "other"]
    finding = None
    enough = isp and others and min(s["tests"] for s in isp + others) >= MIN_TESTS
    if isp and others and not enough:
        need = MIN_TESTS - min(s["tests"] for s in isp + others)
        finding = f"Collecting data: {need} more round{'s' if need != 1 else ''} of tests (twice a day) before comparing servers, since one slow reading is often just a busy test server."
    elif enough:
        mean_other = statistics.mean(s["down"] for s in others)
        ratio = mean_other / isp[0]["down"] if isp[0]["down"] else 1
        if ratio < 0.75:
            finding = (f"Downloads from servers outside {provider}'s network average {100 - ratio * 100:.0f}% slower than from {provider}'s own server "
                       f"({mean_other:.0f} vs {isp[0]['down']:.0f} Mbps). That points at congested or throttled peering between {provider} and the wider internet, "
                       f"not at your home network.")
        elif ratio > 1.25:
            finding = (f"{provider}'s own server ({isp[0]['down']:.0f} Mbps) is consistently slower than servers on other networks ({mean_other:.0f} Mbps average). "
                       f"That server may simply be busy; it does not by itself mean your line is slow.")
        else:
            finding = f"Speeds to {provider}'s own server and to other networks are similar ({isp[0]['down']:.0f} vs {mean_other:.0f} Mbps), so peering looks healthy."
    return {"servers": servers, "finding": finding}


# ----------------------------------------------------------------------- main
def main():
    config.setup_logging("multi_speed")
    nid = get_network_id()
    prov = netsettings.get(nid)["provider"]["name"]
    org = ""
    try:
        r = requests.get(config.INFLUX_QUERY_URL, params={"db": config.INFLUX_DB, "q": f"SELECT last(value) FROM isp_org WHERE network_id = '{nid}'"}, timeout=5).json()
        org = r["results"][0]["series"][0]["values"][0][1]
    except Exception:
        pass
    hop_names = []
    try:
        with open(config.DATA_DIR / "path_snapshot.json") as f:
            snap = json.load(f)
        if snap.get("network_id") in (None, nid):
            hop_names = [h.get("name") for h in snap["hops"][1:4]]
    except (OSError, ValueError):
        pass
    words = keywords(prov, org, hop_names)
    try:
        servers = list_servers()
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as e:
        # speedtest prints nothing usable when the internet is down: skip this run rather than fail the service.
        # The self-check still reports it if no results arrive for long.
        logging.warning("could not list speedtest servers, skipping this run: %s", e)
        return
    chosen = classify(servers, words)
    if not chosen:
        print("No speedtest servers found.")
        return
    print("provider keywords:", sorted(words) or "(none)")
    entries, lines = [], []
    for s in chosen:
        try:
            res = run_server(s["id"])
        except Exception as e:
            logging.warning("server %s failed: %s", s["id"], e)
            print(f"  {s['kind']:<5} {s['name']} ({s['location']}): failed ({e})")
            continue
        entries.append({"t": time.time(), "network_id": nid, "kind": s["kind"], "server": {k: s.get(k) for k in ("id", "name", "location", "host")}, **res})
        tag = f"host={config.HOSTNAME},network_id={nid},server={s['id']},kind={s['kind']},sname={re.sub(r'[^A-Za-z0-9._-]+', '_', s['name'])}"
        lines += [f"multispeed_down_mbps,{tag} value={res['down']}", f"multispeed_up_mbps,{tag} value={res['up']}", f"multispeed_ping_ms,{tag} value={res['ping']}"]
        print(f"  {s['kind']:<5} {s['name']} ({s['location']}): {res['down']} down / {res['up']} up Mbps, {res['ping']} ms")
    if entries:
        rows = load() + entries
        tmp = f"{LOG}.tmp"
        with open(tmp, "w") as f:
            json.dump(rows[-LOG_MAX:], f)
        import os
        os.replace(tmp, LOG)
    if lines:
        try:
            requests.post(config.INFLUX_WRITE_URL, data="\n".join(lines), timeout=5)
        except Exception as e:
            logging.error("could not write multispeed metrics: %s", e)


if __name__ == "__main__":
    main()
