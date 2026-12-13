#!/usr/bin/env python3
"""Weekly summary: on Monday morning, one short message about last week - uptime against the week before, the outages and what
caused them, when they tend to start, and the one thing worth doing. Sent through the alert channels (ntfy and/or email).

Turn it off with "Weekly summary" on the Alerts page. `netmon run weekly_report` sends one now.
"""
import logging
import time
from collections import Counter
from datetime import datetime, timezone

import alerts
import config
import outage_diag
import netsetup
from network_id import get_network_id


def _pct(query, nf, newer_days, older_days):
    rows = query(f"SELECT mean(value) AS v FROM network_up WHERE time > now() - {older_days}d AND time <= now() - {newer_days}d AND {nf}")
    return round(100 * rows[0]["v"], 2) if rows and rows[0].get("v") is not None else None


def _dur(sec):
    return f"{sec:.0f} s" if sec < 90 else f"{sec / 60:.0f} min" if sec < 5400 else f"{sec / 3600:.1f} h"


def build(now=None, net_id=None, query=alerts.influx_query):
    """(subject, body) for the 7 days before `now`."""
    now = now or time.time()
    nid = net_id or get_network_id()
    nf = f"(network_id = '{nid}' OR network_id = '')"
    this_week, last_week = _pct(query, nf, 0, 7), _pct(query, nf, 7, 14)
    log = [e for e in outage_diag.load_log(nid)
           if now - 7 * 86400 <= datetime.strptime(e["end"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp() <= now]
    lines = []
    if this_week is not None:
        lines.append(f"Uptime {this_week}%" + (f" (the week before: {last_week}%)." if last_week is not None else "."))
    if not log:
        lines.append("No outages last week.")
        return "Weekly summary: no outages", "\n".join(lines + ["Nothing to do."])
    total = sum(e["seconds"] for e in log)
    worst = max(log, key=lambda e: e["seconds"])
    lines.append(f"{len(log)} outage{'s' if len(log) != 1 else ''}, {_dur(total)} in all; the longest was {_dur(worst['seconds'])}.")
    causes = Counter(e["cause"] for e in log)
    named = Counter(outage_diag.labels(outage_diag.entry_words(e)).get(e["cause"], "not diagnosed") for e in log)
    lines.append("Causes: " + ", ".join(f"{k} ({v})" for k, v in named.most_common()) + ".")
    w = netsetup.span([datetime.strptime(e["start"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp() for e in log], log[-1].get("network_id"))
    hours = Counter(datetime.strptime(e["start"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone().hour for e in log)
    hour, n = hours.most_common(1)[0]
    if len(log) >= 3 and n >= 2:
        lines.append(f"{n} of them started around {datetime(2000, 1, 1, hour).strftime('%-I %p').lower()}, so it may be a pattern (congestion at that time of day, or something scheduled).")
    provider = causes["provider"] + causes["route"]
    router = causes["router"] + causes["no_link"]
    if provider >= max(2, len(log) / 2):
        lines.append(f"Most were upstream of your {w.gw}. The evidence report is ready: open the Report & Export page.")
    elif router >= max(2, len(log) / 2):
        lines.append(f"Most involved your {w.gw} or the Pi's own link. Check the {w.gw}, its power supply and the cable."
                     + (" If your provider supplied the modem, tell them." if w.at_modem else ""))
    else:
        lines.append("Nothing conclusive yet; keep watching.")
    return f"Weekly summary: {len(log)} outage{'s' if len(log) != 1 else ''}, {this_week if this_week is not None else '?'}% uptime", "\n".join(lines)


def main():
    config.setup_logging("weekly_report")
    settings = alerts.get_settings()
    if not settings.get("weekly_enabled", True):
        print("Weekly summary is off (Alerts page).")
        return
    subject, body = build()
    alerts.deliver(subject, body, "info", settings)
    logging.info("weekly summary sent: %s", subject)
    print(subject + "\n" + body)


if __name__ == "__main__":
    main()
