#!/usr/bin/env python3
"""Change scoring: did a change to the monitor actually help?

Record a change and what it is meant to improve. Each morning, after the self-check, one set of figures per day is saved; once
14 full days have passed since the change, they are compared with the 14 days before it and the verdict goes on the Timeline:
better, worse, no clear difference, or not enough data. Outage and drop counts are deliberately not measures, because they
depend mostly on the line. A verdict shows what moved alongside the change, not that the change caused it.

    netmon change add "title" MEASURE[,MEASURE] [YYYY-MM-DD]     date = the day it went live (default: today)
    netmon change list
"""
import fcntl
import json
import logging
import os
import random
import statistics
import sys
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta

import alerts
import blipmon
import config
import events
import insights
import outage_diag

CHANGES_FILE = config.DATA_DIR / "changes.json"
METRICS_FILE = config.DATA_DIR / "change_metrics.json"
WINDOW_DAYS = 14
MIN_DAYS = 10               # days with a figure needed on each side
BACKFILL_DAYS = 30
KEEP_DAYS = 400
FALSE_ALERT_S = 600         # an alert that cleared this fast counts as a false one
SINCE_FILE = config.DATA_DIR / "missed_alerts_since"      # when outage messages began to be recorded
# What counts as serious is fixed here, on purpose not tied to alert settings: muting or delaying alerts must show up as missed ones.
SERIOUS_OUTAGE_S = 120             # roughly two or more failed checks in a row
SERIOUS_BURST_LOST_S = 60          # time actually dropped within one burst of short drops
ALERT_LATE_S = 1800                # an alert this long after the end still counts
ALERT_OPEN_MAX_S = 6 * 3600        # an alert with no "resolved" stops covering new trouble this long after it was last sent
CONNECTION_RULES = ("packet_loss", "high_latency", "high_jitter", "dns_failing", "micro_drops", "isp_segment_loss", "gateway_loss",
                    "latency_anomaly", "monitor_silent")
P_LIMIT = 0.05
SHUFFLES = 5000
# name: (wording, smallest change in the daily average worth reporting). Lower is better for all of them.
MEASURES = {"false_alerts": ("alerts that cleared within 10 minutes", 0.5),
            "data_gap_minutes": ("minutes without connection checks", 15),
            "failed_services": ("failed or stopped services", 0.25),
            "missed_alerts": ("serious outages or drop bursts that notified no one", 0.5),
            "selfcheck_problems": ("other self-check problems", 0.25),
            "checks_not_run": ("self-checks that could not run", 0.25)}


def _read(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default                 # a damaged file raises instead: saving over it would lose the history


def _write(path, data):
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


@contextmanager
def _locked():
    with open(f"{CHANGES_FILE}.lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def add(title, measures, day=None):
    unknown = [m for m in measures if m not in MEASURES]
    if not title.strip() or not measures or unknown:
        raise ValueError(f"give a title and one or more of: {', '.join(MEASURES)}" + (f" (unknown: {', '.join(unknown)})" if unknown else ""))
    day = date.fromisoformat(day) if day else date.today()
    if day > date.today():
        raise ValueError("the date cannot be in the future")
    entry = {"title": title.strip(), "date": day.isoformat(), "measures": list(dict.fromkeys(measures))}
    with _locked():
        _write(CHANGES_FILE, _read(CHANGES_FILE, []) + [entry])
    return entry


# ------------------------------------------------------------- daily figures
def _bounds(day):
    start = datetime.combine(day, datetime.min.time())
    return start.timestamp(), (start + timedelta(days=1)).timestamp()


def count_false_alerts(log, start, end):
    """Alerts raised in [start, end) that cleared within FALSE_ALERT_S. Reminders do not restart the clock."""
    opened, n = {}, 0
    for e in sorted(log, key=lambda e: e["t"]):
        if e["kind"] == "alert" and not e["title"].startswith("Still: "):
            opened.setdefault(e["title"], e["t"])
        elif e["kind"] == "resolved":
            t = opened.pop(e["title"].removeprefix("Resolved: "), None)
            if t is not None and start <= t < end and e["t"] - t <= FALSE_ALERT_S:
                n += 1
    return n


def _ts(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def alert_spans(log):
    """(from, to) for each stretch during which an alert about the connection was open."""
    names = {r["name"] for r in alerts.DEFAULT_RULES if r["id"] in CONNECTION_RULES}
    opened, spans = {}, []                      # title -> (first raised, last sent)
    for e in sorted(log, key=lambda e: e["t"]):
        title = e["title"].removeprefix("Still: ").removeprefix("Resolved: ")
        if title not in names and not title.endswith(" unreachable"):
            continue
        if e["kind"] == "alert":
            first, last = opened.get(title, (e["t"], e["t"]))
            if e["t"] - last > ALERT_OPEN_MAX_S:
                spans.append((first, last + ALERT_OPEN_MAX_S))
                first = e["t"]
            opened[title] = (first, e["t"])
        elif e["kind"] == "resolved" and title in opened:
            first, last = opened.pop(title)
            spans.append((first, min(e["t"], last + ALERT_OPEN_MAX_S)))
    return spans + [(first, last + ALERT_OPEN_MAX_S) for first, last in opened.values()]


def count_missed_alerts(outages, blips, log, start, end):
    """Serious outages and drop bursts starting in [start, end) with no connection alert and no outage message."""
    serious = [(_ts(o["start"]), _ts(o["end"]), bool(o.get("notified"))) for o in outages
               if o.get("cause") in ("provider", "router") and o.get("seconds", 0) >= SERIOUS_OUTAGE_S]
    drops = [b for b in blips if b.get("target") == "internet" and blipmon.trusted(b)]
    for burst in insights.drop_bursts(drops):
        s, e = burst["t"], burst["t"] + burst["seconds"]
        if burst["lost_seconds"] >= SERIOUS_BURST_LOST_S and not any(s <= b and e >= a for a, b, _ in serious):
            serious.append((s, e, False))
    spans = alert_spans(log)
    return sum(1 for s, e, told in serious
               if start <= s < end and not told and not any(a <= e + ALERT_LATE_S and b >= s for a, b in spans))


def _missed_since():
    try:
        return float(SINCE_FILE.read_text())
    except FileNotFoundError:
        now = time.time()
        SINCE_FILE.write_text(str(now))
        return now


def gap_minutes(query, start, end):
    """None when nothing at all was recorded, which cannot be told apart from "not installed yet"."""
    rows = query(f"SELECT count(value) AS n FROM network_up WHERE time >= {int(start)}s AND time < {int(end)}s GROUP BY time(15m) fill(0)")
    if not any(r.get("n") for r in rows):
        return None
    return 15 * sum(1 for r in rows if not r.get("n"))


def collect(problems, today=None, query=alerts.influx_query):
    """Fill in any missing figures. Self-check figures exist only for days it ran; the first run of a day counts."""
    today = today or date.today()
    metrics = _read(METRICS_FILE, {})
    log = events._load()
    oldest = min((e["t"] for e in log), default=None)
    since, outages, blips = _missed_since(), outage_diag.load_log(), blipmon.load_blips()
    # the outage log is trimmed: days it may no longer cover in full are left without a figure
    if len(outages) >= outage_diag.LOG_MAX:
        since = max(since, min(_ts(o["start"]) for o in outages))
    for back in range(1, BACKFILL_DAYS + 1):
        day = today - timedelta(days=back)
        start, end = _bounds(day)
        row = metrics.get(day.isoformat(), {})
        if "false_alerts" not in row and oldest is not None and oldest <= start:     # the event log is trimmed
            row["false_alerts"] = count_false_alerts(log, start, end)
        if ("missed_alerts" not in row and start >= since and oldest is not None and oldest <= start
                and time.time() >= end + ALERT_LATE_S):
            row["missed_alerts"] = count_missed_alerts(outages, blips, log, start, end)
        if "data_gap_minutes" not in row:
            try:
                gaps = gap_minutes(query, start, end)
                if gaps is not None:
                    row["data_gap_minutes"] = gaps
            except Exception as e:
                logging.error("could not count data gaps for %s: %s", day, e)
        if row:
            metrics[day.isoformat()] = row
    row = metrics.setdefault(today.isoformat(), {})
    ids = [p["id"] for p in problems]
    services = sum(i.startswith(("failed_", "stopped_")) for i in ids)
    not_run = sum(i.startswith("check_") for i in ids)
    if "check_services" not in ids:
        row.setdefault("failed_services", services)
    row.setdefault("checks_not_run", not_run)
    if not not_run:                       # a check that did not run would look like fewer problems
        row.setdefault("selfcheck_problems", len(ids) - services)
    cutoff = (today - timedelta(days=KEEP_DAYS)).isoformat()
    _write(METRICS_FILE, {d: r for d, r in sorted(metrics.items()) if d >= cutoff})


# ------------------------------------------------------------------ verdicts
def chance(before, after, shuffles=SHUFFLES):
    """Share of random relabellings with a gap in averages at least as large (a permutation test)."""
    pool, n = before + after, len(before)
    seen = abs(statistics.fmean(after) - statistics.fmean(before))
    rng, hits = random.Random(0), 0
    for _ in range(shuffles):
        rng.shuffle(pool)
        hits += abs(statistics.fmean(pool[n:]) - statistics.fmean(pool[:n])) >= seen - 1e-9
    return (hits + 1) / (shuffles + 1)


def judge(metrics, measure, day):
    def side(offsets):
        rows = (metrics.get((day + timedelta(days=o)).isoformat(), {}) for o in offsets)
        return [r[measure] for r in rows if measure in r]
    before, after = side(range(-WINDOW_DAYS, 0)), side(range(1, WINDOW_DAYS + 1))     # the day of the change is mixed: left out
    out = {"measure": measure, "days_before": len(before), "days_after": len(after)}
    if len(before) < MIN_DAYS or len(after) < MIN_DAYS:
        return {**out, "verdict": "not enough data"}
    b, a = statistics.fmean(before), statistics.fmean(after)
    verdict = "no clear difference"
    if abs(a - b) >= MEASURES[measure][1] and chance(before, after) < P_LIMIT:
        verdict = "better" if a < b else "worse"
    return {**out, "verdict": verdict, "before": round(b, 2), "after": round(a, 2)}


def describe(result):
    name = MEASURES[result["measure"]][0]
    if "before" not in result:
        return f"{name.capitalize()}: not enough data ({result['days_before']} days before, {result['days_after']} after; {MIN_DAYS} needed)."
    return f"{name.capitalize()}: {result['verdict']} ({result['before']} a day before, {result['after']} after)."


def score_due(today=None):
    """Score every change whose 14 days are complete. Each is scored once."""
    today = today or date.today()
    done = []
    with _locked():
        changes = _read(CHANGES_FILE, [])
        metrics = _read(METRICS_FILE, {})
        for c in changes:
            day = date.fromisoformat(c["date"])
            if "results" in c or today <= day + timedelta(days=WINDOW_DAYS):
                continue
            c["results"] = [judge(metrics, m, day) for m in c["measures"]]
            c["shared_with"] = [o["title"] for o in changes if o is not c and abs((date.fromisoformat(o["date"]) - day).days) <= WINDOW_DAYS]
            done.append(c)
        if done:
            _write(CHANGES_FILE, changes)
    for c in done:
        verdicts = {r["verdict"] for r in c["results"]}
        overall = verdicts.pop() if len(verdicts) == 1 else "mixed"
        detail = " ".join(describe(r) for r in c["results"])
        if c["shared_with"]:
            detail += f" Other changes fall within 14 days ({', '.join(c['shared_with'])}), so their effects cannot be separated."
        events.record("change", f"Change score: {c['title']}: {overall}", detail, "warning" if "worse" in detail else "info",
                      ts=time.time())
    return done


def listing():
    lines = []
    for c in _read(CHANGES_FILE, []):
        lines.append(f"{c['date']}  {c['title']}")
        if "results" in c:
            lines += [f"    {describe(r)}" for r in c["results"]]
            if c["shared_with"]:
                lines.append(f"    Shares its window with: {', '.join(c['shared_with'])}")
        else:
            due = date.fromisoformat(c["date"]) + timedelta(days=WINDOW_DAYS + 1)
            lines.append(f"    Waiting; scored on or after {due} ({', '.join(c['measures'])})")
    return "\n".join(lines) or "No changes recorded."


def main(argv):
    config.setup_logging("changescore")
    if argv[:1] == ["add"] and len(argv) in (3, 4):
        try:
            c = add(argv[1], [m for m in argv[2].split(",") if m], argv[3] if len(argv) == 4 else None)
        except ValueError as e:
            print(f"Not recorded: {e}")
            return 2
        print(f"Recorded '{c['title']}' ({c['date']}).")
    elif argv in ([], ["list"]):
        print(listing())
    else:
        print(__doc__ + f"\nMeasures: {', '.join(MEASURES)}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
