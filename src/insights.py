#!/usr/bin/env python3
"""ISP insights: turns raw InfluxDB history into patterns you can act on or
hand to your provider - when outages start, when speeds sag, how much of the
speed you pay for you actually get.

Pure functions over a `query(sql) -> list[dict]` callable (see monitor_api.py),
so they're easy to test without a database.
"""
import statistics
from datetime import datetime, timedelta

import netsettings
import quality
import netsetup
from network_id import get_network_id

WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
PEAK_HOURS = range(19, 23)          # 7-11 PM local: when shared connections get busy


# ---------------------------------------------------------------- plan speeds
def load_plan(net_id=None):
    """The speeds you pay for at this location ({"down": Mbps, "up": Mbps}, 0 = not set)."""
    return netsettings.plan(net_id or get_network_id())


def save_plan(down, up, net_id=None):
    down, up = int(down), int(up)
    if not (0 <= down <= 100000 and 0 <= up <= 100000):
        raise ValueError("speeds must be between 0 and 100000 Mbps")
    return netsettings.update(net_id or get_network_id(), {"plan": {"down": down, "up": up}})["plan"]


# -------------------------------------------------------------------- helpers
def _local(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone()


def _by_hour(rows, field="value"):
    buckets = [[] for _ in range(24)]
    for r in rows:
        v = r.get(field)
        if v is not None:
            buckets[_local(r["time"]).hour].append(v)
    return [round(statistics.mean(b), 1) if b else None for b in buckets], [len(b) for b in buckets]


def _hour_label(h):
    return f"{(h % 12) or 12} {'AM' if h < 12 else 'PM'}"


def _median(xs):
    xs = [x for x in xs if x is not None]
    return round(statistics.median(xs), 1) if xs else None


# ------------------------------------------------------------------- the report
def isp_report(query, where, days, plan=None, causes=None, words=None):
    """`where` is a ready WHERE clause (time range + network filter).
    `causes` is {cause_key: count} from the outage diagnosis log, if available."""
    plan = plan or load_plan()

    # Outages: one point per recovered outage, stamped at recovery with its duration.
    rows = query(f"SELECT value FROM network_outage_duration {where} ORDER BY time ASC")
    starts = [(_local(r["time"]) - timedelta(seconds=r["value"]), r["value"]) for r in rows if r.get("value") is not None]
    by_hour, by_hour_sec, by_weekday = [0] * 24, [0.0] * 24, [0] * 7
    for start, dur in starts:
        by_hour[start.hour] += 1
        by_hour_sec[start.hour] += dur
        by_weekday[start.weekday()] += 1
    total_down = sum(d for _, d in starts)
    outages = {
        "count": len(starts), "total_seconds": round(total_down),
        "longest_seconds": round(max((d for _, d in starts), default=0)),
        "mean_seconds": round(total_down / len(starts)) if starts else 0,
        "hours_between": round(days * 24 / len(starts), 1) if starts else None,
        "by_hour": by_hour, "by_hour_seconds": [round(x) for x in by_hour_sec], "by_weekday": by_weekday,
        "weekday_labels": WEEKDAYS, "by_cause": causes or {},
    }

    # Speed and latency by hour of day.
    down_rows = query(f"SELECT value FROM speedtest_download_mbps {where} ORDER BY time ASC")
    up_rows = query(f"SELECT value FROM speedtest_upload_mbps {where} ORDER BY time ASC")
    lat_rows = query(f"SELECT mean(value) AS value FROM ping_latency_ms {where} GROUP BY time(1h) fill(none)")
    down_h, down_n = _by_hour(down_rows)
    up_h, _ = _by_hour(up_rows)
    lat_h, _ = _by_hour(lat_rows)
    jit_h, _ = _by_hour(query(f"SELECT mean(value) AS value FROM ping_jitter_ms {where} GROUP BY time(1h) fill(none)"))
    loss_h, _ = _by_hour(query(f"SELECT mean(value) AS value FROM packet_loss_percent {where} GROUP BY time(1h) fill(none)"))
    quality_h = [quality.mos(lat_h[h], jit_h[h] or 0, loss_h[h] or 0) if lat_h[h] is not None else None for h in range(24)]
    downs = [r["value"] for r in down_rows if r.get("value") is not None]
    ups = [r["value"] for r in up_rows if r.get("value") is not None]
    speed = {
        "tests": len(downs), "median_down": _median(downs), "median_up": _median(ups),
        "down_by_hour": down_h, "up_by_hour": up_h, "tests_by_hour": down_n, "latency_by_hour": lat_h,
        "quality_by_hour": quality_h, "loss_by_hour": loss_h, "congestion": congestion(down_h, lat_h, loss_h),
        "plan": plan,
        "plan_pct_down": round(100 * _median(downs) / plan["down"]) if plan["down"] and downs else None,
        "plan_pct_up": round(100 * _median(ups) / plan["up"]) if plan["up"] and ups else None,
        "share_below_80": round(100 * sum(1 for d in downs if d < 0.8 * plan["down"]) / len(downs)) if plan["down"] and downs else None,
    }

    # ISP identity and public-IP churn.
    isp_rows = query(f"SELECT last(value) AS value FROM isp_org {where}")
    ip_rows = query(f"SELECT value FROM public_ip {where} ORDER BY time ASC")
    ips = [r["value"] for r in ip_rows if r.get("value")]
    isp = {"org": isp_rows[0]["value"] if isp_rows and isp_rows[0].get("value") else None,
           "current_ip": ips[-1] if ips else None,
           "ip_changes": sum(1 for a, b in zip(ips, ips[1:]) if a != b)}

    return {"days": days, "outages": outages, "speed": speed, "isp": isp,
            "findings": findings(outages, speed, days, words)}


def _cause_findings(by_cause, n, words=None):
    w = words or netsetup.words()
    out = []
    diagnosed = {k: v for k, v in by_cause.items() if k != "unknown"}
    if not diagnosed:
        return out
    parts = []
    if diagnosed.get("provider"):
        parts.append(f"{diagnosed['provider']} of {n} looked like the provider's connection (your {w.gw} stayed reachable, nothing beyond it answered)")
    if diagnosed.get("router"):
        parts.append(f"{diagnosed['router']} {'was' if diagnosed['router'] == 1 else 'were'} your {w.gw}{'' if w.at_modem else ' or local network'} (it stopped answering)")
    if diagnosed.get("no_link"):
        parts.append(f"{diagnosed['no_link']} left this Pi without a link or address")
    if diagnosed.get("brief"):
        parts.append(f"{diagnosed['brief']} {'was' if diagnosed['brief'] == 1 else 'were'} over before the cause could be checked")
    if diagnosed.get("route"):
        parts.append(f"{diagnosed['route']} only affected the path to one server")
    if parts:
        out.append("Diagnosis: " + "; ".join(parts) + ".")
    return out


EVENING, OVERNIGHT = range(19, 23), range(2, 6)


def congestion(down_by_hour, latency_by_hour, loss_by_hour=None):
    """Compare evening (7-11 PM) with overnight (2-6 AM): shared lines (cable, fixed wireless, an
    oversubscribed node) get slower and laggier when the neighbourhood is online; a fault in your
    own home doesn't follow the clock. Returns None without enough data."""
    pick = lambda arr, hours: [arr[h] for h in hours if arr[h] is not None]
    ev_s, nt_s = pick(down_by_hour, EVENING), pick(down_by_hour, OVERNIGHT)
    ev_l, nt_l = pick(latency_by_hour, EVENING), pick(latency_by_hour, OVERNIGHT)
    out = {"speed_drop_pct": None, "latency_ratio": None, "latency_evening": None, "latency_night": None, "loss_evening": None, "loss_night": None}
    levels = [0]
    if len(ev_s) >= 2 and len(nt_s) >= 2 and statistics.mean(nt_s) > 0:
        drop = 100 * (1 - statistics.mean(ev_s) / statistics.mean(nt_s))
        out.update(speed_drop_pct=round(drop, 1), speed_evening=round(statistics.mean(ev_s)), speed_night=round(statistics.mean(nt_s)))
        levels.append(3 if drop > 40 else 2 if drop > 25 else 1 if drop > 10 else 0)
    if len(ev_l) >= 2 and len(nt_l) >= 2 and statistics.mean(nt_l) > 0:
        ratio = statistics.mean(ev_l) / statistics.mean(nt_l)
        out.update(latency_ratio=round(ratio, 2), latency_evening=round(statistics.mean(ev_l), 1), latency_night=round(statistics.mean(nt_l), 1))
        levels.append(3 if ratio > 4 else 2 if ratio > 2.5 else 1 if ratio > 1.5 else 0)
    if loss_by_hour:
        le, ln = pick(loss_by_hour, EVENING), pick(loss_by_hour, OVERNIGHT)
        if le and ln:
            out.update(loss_evening=round(statistics.mean(le), 2), loss_night=round(statistics.mean(ln), 2))
    if out["speed_drop_pct"] is None and out["latency_ratio"] is None:
        return None
    out["level"] = ["none", "mild", "moderate", "severe"][max(levels)]
    parts = []
    if out["speed_drop_pct"] is not None and out["speed_drop_pct"] > 10:
        parts.append(f"{out['speed_drop_pct']:.0f}% slower ({out['speed_evening']} vs {out['speed_night']} Mbps)")
    if out["latency_ratio"] is not None and out["latency_ratio"] > 1.5:
        parts.append(f"{out['latency_ratio']:.1f}x the latency ({out['latency_evening']} vs {out['latency_night']} ms)")
    out["text"] = (f"{out['level'].capitalize()} evening congestion: from 7-11 PM the connection is " + " and ".join(parts) +
                   " compared with overnight. A pattern that follows the clock points at a shared line or oversubscribed neighbourhood segment "
                   "(typical of cable) rather than a fault in your home.") if parts else "No evening slowdown: speed and latency are similar in the evening and overnight."
    return out


def where_labels(w=netsetup.UNSET):
    """Where else a drop was seen, as a sentence fragment, naming the gateway for the network's setup."""
    return {"gateway": f"your {w.gw}", "isp": "your provider's first hop", "beyond": "beyond your provider's first hop",
            "upstream": f"beyond your {w.gw}", "unknown": "unknown"}


def where_short(w=netsetup.UNSET):
    """The same for the narrow table cells on the Insights page."""
    return {"gateway": f"your {w.gw}", "isp": "provider's first hop", "beyond": "beyond the provider", "upstream": f"past your {w.gw}", "unknown": "–"}


WHERE_LABELS = where_labels()


BURST_GAP_S = 120          # a burst ends after this long with no further drop
BURSTS_SHOWN = 15


def drop_bursts(blips, gap=BURST_GAP_S):
    """Group short drops into bursts: drops that each start within `gap` seconds of the previous one ending. A drop on its own
    is not a burst. Oldest first; `seconds` runs from the first drop's start to the last one's end, `lost_seconds` is the time
    actually dropped, and `where` is where most of the burst's drops were also seen."""
    groups, end = [], None
    for b in sorted(blips, key=lambda b: b["t"]):
        if end is None or b["t"] - end > gap:
            groups.append([])
            end = b["t"]
        groups[-1].append(b)
        end = max(end, b["t"] + b["seconds"])
    out = []
    for g in (g for g in groups if len(g) > 1):
        places = [b.get("where", "unknown") for b in g]
        out.append({"t": g[0]["t"], "seconds": round(max(b["t"] + b["seconds"] for b in g) - g[0]["t"]), "drops": len(g),
                    "lost_seconds": sum(b["seconds"] for b in g), "where": max(places, key=places.count)})
        if any(b.get("seconds_estimated") for b in g):
            out[-1]["estimated"] = True
    return out


def blip_report(blips, days, segment_loss=None, ignored=0, net_id=None):
    """Summarise short drops. `blips` are internet-target entries ({"t","seconds","where"}); `segment_loss` is
    {"gateway": pct, "isp": pct, "internet": pct} measured over the same period."""
    by_hour, where, total = [0] * 24, {}, 0
    for b in blips:
        by_hour[datetime.fromtimestamp(b["t"]).astimezone().hour] += 1
        where[b.get("where", "unknown")] = where.get(b.get("where", "unknown"), 0) + 1
        total += b["seconds"]
    worst = sorted(blips, key=lambda b: -b["seconds"])[:15]
    n = len(blips)
    net_id = net_id or next((b["network_id"] for b in sorted(blips, key=lambda b: -b["t"]) if b.get("network_id")), None)
    w = netsetup.span([b["t"] for b in blips], net_id)          # "router or modem" when these drops span the move
    at = lambda t: netsetup.words(net_id, t)
    out = [f"{n} short drop{'s' if n != 1 else ''} (2 seconds or longer) in {days:g} {'day' if days == 1 else 'days'}"
           + (f", {total} seconds in all, longest {max(b['seconds'] for b in blips)} s." if n else ".")]
    if n:
        beyond = where.get("isp", 0) + where.get("beyond", 0) + where.get("upstream", 0)
        if where.get("gateway") and where["gateway"] >= 0.5 * n:
            local = f"{w.gw}, cable or {'modem' if w.at_modem else 'switch'} port"
            out.append(f"{where['gateway']} of {n} also cut your {w.gw} off, so the problem is local ({local}).")
        elif beyond >= 0.5 * n:
            spared = f"the cable from the NetMonitor Tool to the {w.gw}" if w.at_modem else "your home network"
            out.append(f"{beyond} of {n} happened while your {w.gw} kept answering, so {spared} was not the cause"
                       + (f" ({where.get('isp', 0)} also affected your provider's first hop)." if where.get("isp") else "."))
    bursts = drop_bursts(blips)
    if bursts:
        inside = sum(b["drops"] for b in bursts)
        top = max(bursts, key=lambda b: b["drops"])
        out.append(f"{inside} of {n} drops came in {len(bursts)} burst{'s' if len(bursts) != 1 else ''} (drops no more than "
                   f"{BURST_GAP_S // 60} minutes apart). The busiest had {top['drops']} drops in {_span(top['seconds'])}, starting "
                   f"{datetime.fromtimestamp(top['t']).strftime('%b %-d at %-I:%M %p')}.")
    checked = [b for b in blips if b.get("felt") is not None]
    if checked:
        felt = sum(1 for b in checked if b["felt"])
        out.append(f"{felt} of {len(checked)} drops also broke a real connection (not just ping), so you would have noticed those.")
    if any(b.get("confirmed") for b in blips):
        out.append(f"{sum(1 for b in blips if b.get('confirmed'))} of {n} were confirmed by a second, unrelated destination.")
    estimated = sum(1 for b in blips if b.get("seconds_estimated"))
    if estimated:
        out.append(f"{estimated} drop length{'s are' if estimated != 1 else ' is a'} corrected estimate{'s' if estimated != 1 else ''}, mostly upper limits: "
                   f"{'they were' if estimated != 1 else 'it was'} first logged too long.")
    if ignored:
        out.append(f"{ignored} more drop{'s were' if ignored != 1 else ' was'} seen by only one destination and left out (likely ping rate-limiting, not your line).")
    if segment_loss:
        parts = [f"{label} {segment_loss[k]:.2f}%" for k, label in (("gateway", w.gw), ("isp", "provider's first hop"), ("internet", "internet"))
                 if segment_loss.get(k) is not None]
        if parts:
            out.append("Average packet loss, measured once a second: " + ", ".join(parts) + ".")
    return {"count": n, "total_seconds": total, "longest": max((b["seconds"] for b in blips), default=0), "by_hour": by_hour,
            "where": where, "where_labels": where_labels(w), "where_short": where_short(w), "findings": out,
            "worst": [{"t": b["t"], "seconds": b["seconds"], "where": b.get("where", "unknown"),
                       "where_label": where_short(at(b["t"])).get(b.get("where", "unknown"), "–"), "estimated": bool(b.get("seconds_estimated"))} for b in worst],
            "segment_loss": segment_loss or {}, "burst_count": len(bursts), "burst_gap_s": BURST_GAP_S,
            "bursts": [dict(b, where_label=where_short(at(b["t"])).get(b["where"], "–")) for b in bursts[::-1][:BURSTS_SHOWN]]}                     # newest first


def _span(seconds):
    return f"{seconds} seconds" if seconds < 90 else f"{seconds / 60:.0f} minutes"


def findings(outages, speed, days, words=None):
    """Plain-English takeaways. Only says what the data supports."""
    out = []
    n = outages["count"]
    if n == 0:
        out.append(f"No outages recorded in the last {days:g} {'day' if days == 1 else 'days'}.")
    else:
        out.append(f"{n} outage{'s' if n != 1 else ''} in {days:g} {'day' if days == 1 else 'days'}, {outages['total_seconds'] / 60:.0f} minutes down in total "
                   f"(longest {outages['longest_seconds'] / 60:.1f} min, roughly one every {outages['hours_between']:g} hours).")
        if n < 4:
            out.extend(_cause_findings(outages["by_cause"], n, words))
        if n >= 4:
            peak = max(range(24), key=lambda h: outages["by_hour"][h])
            window = sum(outages["by_hour"][(peak + k) % 24] for k in (-1, 0, 1))
            if window / n >= 0.5 and days >= 7:      # a time of day means nothing until it has come round several times
                out.append(f"{window} of {n} outages started between {_hour_label((peak - 1) % 24)} and {_hour_label((peak + 2) % 24)}. "
                           f"A pattern like that points at something scheduled or recurring (ISP maintenance, a nightly reboot, a device on a timer).")
            out.extend(_cause_findings(outages["by_cause"], n, words))
            wd = outages["by_weekday"]
            top = max(range(7), key=lambda i: wd[i])
            if wd[top] / n >= 0.4 and n >= 5 and days >= 14:      # over a shorter period one bad day decides it
                out.append(f"{wd[top]} of {n} outages fell on a {WEEKDAYS[top]}.")
    down = speed["down_by_hour"]
    peak_vals = [down[h] for h in PEAK_HOURS if down[h] is not None]
    other_vals = [down[h] for h in range(24) if h not in PEAK_HOURS and down[h] is not None]
    if len(peak_vals) >= 2 and len(other_vals) >= 6:
        pk, ot = statistics.mean(peak_vals), statistics.mean(other_vals)
        if ot > 0 and pk < 0.85 * ot:
            out.append(f"Download speed averages {100 - round(100 * pk / ot)}% lower from 7-11 PM ({pk:.0f} vs {ot:.0f} Mbps). "
                       f"That's the classic sign of a congested shared line.")
    cong = speed.get("congestion")
    if cong and cong.get("latency_ratio") and cong["latency_ratio"] > 2.0 and cong["level"] in ("moderate", "severe"):
        out.append(f"Latency is {cong['latency_ratio']:.1f}x higher from 7-11 PM ({cong['latency_evening']} vs {cong['latency_night']} ms overnight), "
                   f"another sign of a congested shared line.")
    if speed["plan_pct_down"] is not None:
        out.append(f"You typically get {speed['plan_pct_down']}% of your {speed['plan']['down']} Mbps plan "
                   f"(median {speed['median_down']:.0f} Mbps); {speed['share_below_80']}% of tests fell below 80%.")
    elif speed["tests"]:
        out.append(f"Median download is {speed['median_down']:.0f} Mbps. Enter your plan speed to see how much of it you actually get.")
    return out
