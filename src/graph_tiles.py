#!/usr/bin/env python3
"""The single-value tiles on the built-in Graphs page, with their colour limits.

"Now" tiles show the newest reading inside the chosen time range; the reliability tiles always cover 30 days. Values are
formatted here so the page only has to lay them out. state is "good", "warn", "bad" or None (nothing to judge).
"""
DAY = 86400


def duration(seconds):
    s = int(round(seconds))
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min {s % 60} s"
    if s < DAY:
        return f"{s // 3600} h {s % 3600 // 60} min"
    return f"{s // DAY} d {s % DAY // 3600} h"


def above(value, warn, bad):
    """Higher is worse."""
    return "bad" if value >= bad else "warn" if value >= warn else "good"


def below(value, warn, bad):
    """Lower is worse."""
    return "bad" if value < bad else "warn" if value < warn else "good"


def tile(group, label, value="–", state=None, note=""):
    return {"group": group, "label": label, "value": value, "state": state, "note": note}


def tiles(days, network_filter, query, show_addresses, now, wanted):
    """query: runs InfluxQL and returns [(tags, rows)]. show_addresses: False hides the public IP, its location and the
    DNS answer from callers who have not been let in. wanted: {group: labels, or None for the whole group}; other tiles
    are left out without being queried."""
    def want(group, label):
        return group in wanted and (wanted[group] is None or label in wanted[group])

    def ask(expression, measurement, span, local=True):
        where = f"time > {int(now - span)}s AND time <= {int(now)}s"
        if local and network_filter:
            where += f" AND {network_filter}"
        found = query(f'SELECT {expression} AS v FROM "{measurement}" WHERE {where}')
        row = found[0][1][0] if found and found[0][1] else None
        return (None, None) if row is None or row["v"] is None else (row["v"], row["time"])

    def newest(group, label, measurement, show, judge=lambda v: None, local=True):
        if not want(group, label):
            return None
        value, at = ask('last("value")', measurement, days * DAY, local)
        if value is None:
            return tile(group, label, note="No reading in this period")
        return tile(group, label, show(value), judge(value), f"{duration(max(0, now - at))} ago")

    def over(group, label, expression, measurement, span, show, judge, empty="–", note=""):
        if not want(group, label):
            return None
        value, _ = ask(expression, measurement, span)
        if value is None:
            return tile(group, label, empty, None, note)
        return tile(group, label, show(value), judge(value), note)

    month, count = 30 * DAY, lambda v: f"{v:.0f}"
    ms = lambda v: f"{v:.0f} ms"
    uptime = lambda v: f"{v:.2f}%"
    healthy = lambda v: below(v, 99.9, 99)
    out = [
        over("Now", "Uptime", 'mean("value") * 100', "network_up", days * DAY, uptime, healthy, note="Over the chosen range"),
        newest("Now", "Latency", "ping_latency_ms", ms, lambda v: above(v, 100, 200)),
        newest("Now", "Devices online", "devices_online", count),
        newest("Now", "Unknown devices", "devices_unknown", count, lambda v: "bad" if v else "good"),
        newest("Now", "Active alerts", "alerts_firing", lambda v: "All clear" if v == 0 else count(v), lambda v: "bad" if v else "good"),
        newest("Now", "Download speed", "speedtest_download_mbps", lambda v: f"{v:.0f} Mbps"),
        newest("Now", "Call quality", "call_quality_mos", lambda v: f"{v:.1f}", lambda v: below(v, 4.0, 3.1)),
        over("Last 30 days", "Uptime", 'mean("value") * 100', "network_up", month, uptime, healthy),
        over("Last 30 days", "Outages", 'count("value")', "network_outage_duration", month, count, lambda v: above(v, 3, 10), "0"),
        over("Last 30 days", "Downtime", 'sum("value")', "network_outage_duration", month, duration, lambda v: above(v, 600, 3600), "0 s"),
        over("Last 30 days", "Longest outage", 'max("value")', "network_outage_duration", month, duration, lambda v: above(v, 300, 1800), "none"),
        over("Last 30 days", "Average recovery", 'mean("value")', "network_outage_duration", month, duration, lambda v: above(v, 300, 1800), "none"),
        over("Last 30 days", "Power cuts", 'count("value")', "pi_power_off_seconds", month, count, lambda v: "warn" if v else "good", "0"),
    ]
    for label, measurement in (("Public IP", "public_ip"), ("Location", "public_ip_location"), ("DNS response IP", "dns_response_ip")):
        out.append(newest("Network", label, measurement, str) if show_addresses
                   else tile("Network", label, "Hidden", None, "Open over Tailscale or sign in") if want("Network", label) else None)
    out += [
        over("Network", "IP addresses seen", 'count(distinct("value"))', "public_ip", days * DAY, count, lambda v: None,
             note="Different addresses in the chosen range"),
        newest("This Pi", "CPU temperature", "cpu_temp_c", lambda v: f"{v:.0f} °C", lambda v: above(v, 60, 70)),
        newest("This Pi", "CPU load", "cpu_load_percent", lambda v: f"{v:.0f}%", lambda v: above(v, 70, 90)),
        newest("This Pi", "Memory used", "ram_usage_percent", lambda v: f"{v:.0f}%", lambda v: above(v, 75, 90)),
        newest("This Pi", "Swap used", "swap_usage_percent", lambda v: f"{v:.0f}%", lambda v: above(v, 10, 50)),
        newest("This Pi", "Disk free", "disk_free_percent", lambda v: f"{v:.0f}%", lambda v: below(v, 20, 10)),
        newest("This Pi", "Disk space free", "disk_free_gb", lambda v: f"{v:.1f} GB"),
        newest("This Pi", "Running for", "uptime_seconds", duration),
        newest("This Pi", "Power supply", "pi_undervoltage_since_boot", lambda v: "CHECK POWER" if v >= 1 else "OK",
               lambda v: "bad" if v >= 1 else "good"),
    ]
    # Backups run once a day and are not tied to a location, so look back well past the chosen range.
    if want("This Pi", "Last backup"):
        stamp, _ = ask('last("value")', "backup_last_success_ts", 365 * DAY, local=False)
        out.append(tile("This Pi", "Last backup") if stamp is None else
                   tile("This Pi", "Last backup", f"{duration(max(0, now - stamp))} ago", "warn" if now - stamp > 2 * DAY else "good"))
    return [t for t in out if t]
