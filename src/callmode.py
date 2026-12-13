#!/usr/bin/env python3
"""Support-call mode: one click runs a full set of diagnostics (about a minute),
shows each result in plain language as it completes, and ends with a short
script you can read to the support agent. Results can be saved to an incident.

Runs in a background thread inside the API process; one run at a time.
"""
import json
import secrets
import subprocess
import threading
import time

import config
import gateway_check
import link_health
import netsettings
import path_monitor
import pingutil
import service_check
import netsetup
from network_id import get_network_id

_JOB = {"lock": threading.Lock(), "current": None}
STEPS = [("link", "Checking this Pi's cable and power"), ("router", "Pinging your router"), ("provider", "Pinging your provider's first hop"),
         ("internet", "Pinging the internet"), ("route", "Tracing the route"), ("dns", "Comparing DNS servers"),
         ("services", "Checking a few websites"), ("speed", "Running a speed test (about 30 seconds)")]


# ------------------------------------------------------------------ the steps
def _ping_step(ip, label):
    r = pingutil.run_ping(ip, 20)
    bad = r["loss"] > 2 or (r["avg"] or 0) > 150
    txt = f"{label}: {100 - r['loss']:.0f}% of 20 pings answered, {r['avg']:.0f} ms average" if r["avg"] is not None else f"{label}: no answer"
    return {"ok": not bad, "summary": txt + (f", jitter {r['jitter']:.1f} ms." if r["jitter"] is not None else "."), "data": r}


def step_link(ctx):
    link = link_health.read_link(config.NET_IFACE)
    if link is None:
        return {"ok": True, "summary": "No wired interface to check.", "data": {}}
    flags = {}
    try:
        import pi_health
        flags = pi_health.throttle_flags()
    except Exception:
        pass
    power_bad = bool(flags.get("pi_undervoltage_now") or flags.get("pi_throttled_now"))
    best = link_health.best_speed(ctx["nid"])
    slow = bool(best and link["speed"] and link["speed"] < best)
    ok = link["carrier"] and not slow and link["duplex"] != "half" and not power_bad
    bits = [f"Ethernet {link['speed'] or '?'} Mbps {link['duplex'] or ''}".strip(), "power and temperature OK" if not power_bad else "POWER OR HEAT PROBLEM"]
    if slow:
        bits.append(f"slower than the {best} Mbps seen before")
    return {"ok": ok, "summary": "This Pi: " + ", ".join(bits) + ".", "data": {"speed": link["speed"], "duplex": link["duplex"], "flags": flags}}


def step_router(ctx):
    gw = ctx["gateway"]
    return _ping_step(gw, f"Your {netsetup.words().gw}") if gw else {"ok": False, "summary": "No default gateway found: the Pi has no route out.", "data": {}}


def step_provider(ctx):
    hop = ctx.get("isp")
    return _ping_step(hop, "Your provider's first hop") if hop else {"ok": True, "summary": "Provider's first hop not known yet (the route scan runs every 10 minutes).", "data": {}}


def step_internet(ctx):
    results = {}
    for ip in dict.fromkeys([config.PING_TARGET, "1.1.1.1"]):
        results[ip] = pingutil.run_ping(ip, 20)
    worst = max(r["loss"] for r in results.values())
    avg = [r["avg"] for r in results.values() if r["avg"] is not None]
    return {"ok": worst <= 2, "summary": "Internet: " + "; ".join(f"{ip} {100 - r['loss']:.0f}% answered" + (f", {r['avg']:.0f} ms" if r["avg"] is not None else "") for ip, r in results.items()) + ".",
            "data": results, "avg": sum(avg) / len(avg) if avg else None}


def step_route(ctx):
    hops, gw_ping = path_monitor.trace_checked(ctx.get("gateway"), config.PING_TARGET)
    summary = path_monitor.summarise(hops)
    culprit, reached, final = path_monitor.find_culprit(summary, config.PING_TARGET)
    snap = gateway_check.review({"time": time.time(), "target": config.PING_TARGET, "hops": summary, "culprit": culprit,
                                 "gateway": ctx.get("gateway"), "gateway_ping": gw_ping, "network_id": get_network_id()})
    culprit, cleared = snap["culprit"], snap.get("gateway_cleared")
    ctx["route"] = {"culprit": culprit, "reached": reached}
    if cleared and not (culprit and culprit.get("ip")):
        txt = "Route: there is loss, but where it starts could not be pinned down (direct pings to hop 1 show none)."
    elif culprit:
        txt = f"Route: loss starts at hop {culprit['ttl']} ({culprit['ip']}) and continues to the destination ({culprit['loss']:.0f}%)."
    elif reached:
        txt = f"Route: {len(summary)} hops, the destination was reached with no end-to-end loss."
    else:
        txt = "Route: the destination was not reached."
    return {"ok": culprit is None and reached and not cleared, "summary": txt, "data": {"hops": [{k: h[k] for k in ("ttl", "ip", "loss", "avg")} for h in summary]}}


def step_dns(ctx):
    names = [(f"your {netsetup.words().gw}", ctx["gateway"]), ("1.1.1.1", "1.1.1.1"), ("8.8.8.8", "8.8.8.8")]
    res = {}
    for label, ip in names:
        if not ip:
            continue
        t = []
        for _ in range(2):
            ms = service_check_dns(ip)
            if ms is not None:
                t.append(ms)
        res[label] = min(t) if t else None
    failed = [k for k, v in res.items() if v is None]
    ok = not failed
    return {"ok": ok, "summary": "DNS lookup time: " + ", ".join(f"{k} {v} ms" if v is not None else f"{k} FAILED" for k, v in res.items()) + ".", "data": res}


def service_check_dns(server):
    import re
    out = subprocess.run(["dig", "+time=2", "+tries=1", "+noall", "+stats", "+comments", f"@{server}", "www.google.com"], capture_output=True, text=True).stdout
    took, status = re.search(r"Query time: (\d+) msec", out), re.search(r"status: (\w+)", out)
    return int(took.group(1)) if took and status and status.group(1) == "NOERROR" else None


def step_services(ctx):
    results = [service_check.check(s) for s in service_check.load_services(ctx["nid"])[:4]]
    down = [r["name"] for r in results if not r["up"]]
    slow = [r["name"] for r in results if r["up"] and r["timing"] and r["timing"]["total"] > 2000]
    bits = ", ".join(f"{r['name']} {'%.0f ms' % r['timing']['total'] if r['up'] and r['timing'] else 'DOWN'}" for r in results)
    return {"ok": not down and not slow, "summary": "Websites: " + bits + ".", "data": {r["name"]: r["timing"] for r in results}}


def step_speed(ctx):
    out = subprocess.run([config.SPEEDTEST_BIN, "--accept-license", "--accept-gdpr", "-f", "json"], capture_output=True, text=True, timeout=120).stdout
    data = json.loads(out)
    down, up, ping = data["download"]["bandwidth"] / 125000, data["upload"]["bandwidth"] / 125000, data["ping"]["latency"]
    plan = netsettings.plan(ctx["nid"])
    pct = 100 * down / plan["down"] if plan["down"] else None
    txt = f"Speed test: {down:.0f} Mbps down, {up:.0f} Mbps up, {ping:.0f} ms ping"
    if pct is not None:
        txt += f" ({pct:.0f}% of the {plan['down']} Mbps plan)"
    return {"ok": pct is None or pct >= 80, "summary": txt + ".", "data": {"down": down, "up": up, "ping": ping, "plan_pct": pct}}


RUNNERS = {"link": step_link, "router": step_router, "provider": step_provider, "internet": step_internet,
           "route": step_route, "dns": step_dns, "services": step_services, "speed": step_speed}


# ------------------------------------------------------------------- verdict
def verdict(steps):
    """Plain-language conclusion from the step results (a dict key -> result)."""
    g = lambda k: (steps.get(k) or {})
    w = netsetup.words()
    lines = []
    if g("link") and not g("link").get("ok", True):
        lines.append("Fix this first: the Pi's own cable or power shows a problem, so measurements from here may be unreliable.")
    if g("router") and not g("router").get("ok", True):
        check = "Check the cable and the modem port, and restart the modem" if w.at_modem else "Check the cable, the switch and the router itself"
        lines.append(f"The problem is between the Pi and your {w.gw} (loss or no answer from the {w.gw}). {check} before calling the provider.")
    elif g("provider") and not g("provider").get("ok", True):
        lines.append(f"Your {w.gw} is fine, but packets are being lost at your provider's first hop. That is the provider's equipment or line.")
    elif g("internet") and not g("internet").get("ok", True):
        lines.append(f"Your {w.gw} and your provider's first hop are fine, but packets to the internet are being lost further upstream.")
    elif g("route") and (g("route").get("data") or {}).get("hops") and not g("route").get("ok", True):
        lines.append("The route trace found loss continuing to the destination. See the hop named in the route result.")
    if g("speed") and not g("speed").get("ok", True):
        lines.append("The speed test is below 80% of your plan.")
    if g("dns") and not g("dns").get("ok", True):
        lines.append("At least one DNS server failed to answer, which can make websites fail to load even when the connection is up.")
    if g("services") and not g("services").get("ok", True):
        lines.append("Some websites were down or slow; compare with the other checks to see whether it's the sites or your connection.")
    if not lines:
        lines.append("Everything checked out right now. If the problem is intermittent, rely on the monitor's history (short drops, outages) and the case file rather than this one-off test.")
    return lines


def script(steps, v):
    """What to say to support: the findings of this run."""
    out = ["I ran a diagnostic from a wired device on my network just now:"]
    for key in ("router", "provider", "internet", "route", "speed"):
        r = steps.get(key)
        if r and r.get("summary"):
            out.append("- " + r["summary"].replace(f"Your {netsetup.words().gw}", f"My {netsetup.words().gw}").replace("Your provider's first hop", "Your first hop on my line"))
    out.append("My conclusion: " + v[0])
    return out


# --------------------------------------------------------------------- the job
def start():
    with _JOB["lock"]:
        cur = _JOB["current"]
        if cur and not cur["done"]:
            raise RuntimeError("a diagnostic is already running")
        job = {"id": secrets.token_hex(4), "started": time.time(), "done": False, "finished": None, "network_id": get_network_id(),
               "steps": [{"key": k, "label": f"Pinging your {netsetup.words().gw}" if k == "router" else label, "status": "pending"} for k, label in STEPS], "verdict": [], "script": []}
        _JOB["current"] = job
    threading.Thread(target=_run, args=(job,), daemon=True).start()
    return job["id"]


def _run(job):
    nid = job["network_id"]
    import blipmon
    gw = blipmon.default_gateway()
    ctx = {"nid": nid, "gateway": gw, "isp": blipmon.isp_hop(nid, gw)}
    results = {}
    for step in job["steps"]:
        step["status"] = "running"
        t0 = time.time()
        try:
            res = RUNNERS[step["key"]](ctx)
            step.update(status="done", ok=res["ok"], summary=res["summary"], data=res.get("data"))
            results[step["key"]] = res
        except Exception as e:
            step.update(status="error", ok=False, summary=f"Could not run this check: {e}")
        step["seconds"] = round(time.time() - t0, 1)
    job["verdict"] = verdict(results)
    job["script"] = script(results, job["verdict"])
    job["done"], job["finished"] = True, time.time()


def get(job_id):
    cur = _JOB["current"]
    return cur if cur and cur["id"] == job_id else None
