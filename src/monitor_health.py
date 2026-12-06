#!/usr/bin/env python3
"""What the Monitor health page shows: the last self-check, whether each alert rule is working, missed alerts by day, recorded
changes and their scores, and the latest weekly digest. Reads saved files only and changes nothing."""
import json
import logging
import time
from datetime import date, timedelta

import alerts
import changescore
import review_digest
import selfcheck
from network_id import get_network_id

DAYS = 28
RULE_STALE_S = 600          # alerts run every minute: older than this and the state is not current


def rule_state(h, now):
    """working | failing | no_data | not_checked, from a rule's saved health."""
    if not h or now - h["tried"] > RULE_STALE_S:
        return "not_checked"
    if now - h.get("ok", h["first"]) > selfcheck.RULE_FAILING_H * 3600 or h.get("ok", 0) < h["tried"]:
        return "failing"
    return "working" if h.get("value", 0) >= h["tried"] else "no_data"


def rules(now):
    health = selfcheck.load_rule_health()
    if health.get("_network") != get_network_id():
        health = {}
    out = []
    for r in alerts.effective_rules():
        if r["enabled"]:
            h = health.get(r["id"])
            out.append({"id": r["id"], "name": r["name"], "state": rule_state(h, now), "last_value": (h or {}).get("value")})
    return out


def missed_alerts(today):
    """One entry per day, oldest first. None = no figure for that day (not the same as zero)."""
    metrics = changescore._read(changescore.METRICS_FILE, {})
    days = [(today - timedelta(days=i)).isoformat() for i in range(DAYS, 0, -1)]
    return [{"date": d, "count": metrics.get(d, {}).get("missed_alerts")} for d in days]


def changes():
    out = []
    for c in reversed(changescore._read(changescore.CHANGES_FILE, [])):
        due = date.fromisoformat(c["date"]) + timedelta(days=changescore.WINDOW_DAYS + 1)
        out.append({"title": c["title"], "date": c["date"], "due": due.isoformat(),
                    "results": [changescore.describe(r) for r in c["results"]] if "results" in c else None})
    return out[:review_digest.MAX_CHANGES]


def latest_digest():
    paths = sorted(review_digest.DIGEST_DIR.glob("digest-*.json"))
    if not paths:
        return None
    with open(paths[-1]) as f:
        d = json.load(f)
    return {k: d.get(k) for k in ("date", "reasons_to_review", "errors", "unavailable")}


def summary(now=None):
    """Each part is read on its own: one damaged file is reported as unavailable and does not blank the page."""
    now = now or time.time()
    out = {"unavailable": []}
    parts = (("selfcheck", lambda: selfcheck.load_result() or None), ("rules", lambda: rules(now)),
             ("missed_alerts", lambda: missed_alerts(date.fromtimestamp(now))), ("changes", changes), ("digest", latest_digest))
    for name, source in parts:
        try:
            out[name] = source()
        except Exception as e:
            logging.error("monitor health item %s is unavailable: %s", name, e)
            out[name] = None
            out["unavailable"].append(name)
    return out
