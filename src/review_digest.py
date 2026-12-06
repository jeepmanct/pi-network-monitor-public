#!/usr/bin/env python3
"""Weekly review, stage 1: build the digest a review would be given, and save it. Nothing is sent anywhere.

The digest is built from a fixed list of fields: daily figures, recorded changes and their scores, which self-check problems
occurred each day, error counts by code location, and what became of earlier review pull requests. No log message or other
free text from the logs goes in; change titles are the only hand-written text. Saved in data/digests/.

`netmon run review_digest` builds one now and prints it.
"""
import json
import logging
import os
import re
import subprocess
from collections import Counter, defaultdict
from datetime import date, timedelta

import alerts
import changescore
import config
import events
import selfcheck

DIGEST_DIR = config.DATA_DIR / "digests"
KEEP = 26                   # half a year of weekly digests
FIGURE_DAYS = 28
ERROR_DAYS = 7
REPEAT_DAYS = 3             # errors from one place on this many of those days are worth a review
MAX_CHANGES = 20
UNITS_FILE = config.APP_DIR / "scripts" / "units.sh"
PROBLEM_ID = re.compile(r"(dead_target_(gateway|isp|internet2?)|drop_log_full|data_gaps|review_stale"
                        r"|stale_(network_up|blip_loss_percent|weather)|check_(ping targets|logs|recorded data|collectors|alert rules|services|review))")
# written by config.LogFormatter at the start of a line: "<date> <time> ERROR[file.py:12 SomeError] message"
ERROR_LINE = re.compile(r"^(\d{4}-\d\d-\d\d) [\d:,]+ (?:ERROR|CRITICAL)\[([a-z0-9_]+\.py):(\d{1,5})(?: ([A-Za-z_]\w{0,59}))?\] ")
LOG_NAME = re.compile(r"^([a-z0-9_]+)_(\d{4}-\d\d-\d\d)\.log$")


def _recent(today, days):
    return {(today - timedelta(days=i)).isoformat() for i in range(days)}


def _load(path, kind):
    """A missing or damaged file raises, so the digest says the item is unavailable instead of showing it as empty."""
    with open(path) as f:
        data = json.load(f)
    if not isinstance(data, kind):
        raise ValueError(f"{path.name} does not hold a {kind.__name__}")
    return data


def _number(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def daily_measures(today):
    days = _recent(today, FIGURE_DAYS)
    return {d: {m: row[m] for m in changescore.MEASURES if _number(row.get(m)) is not None}
            for d, row in sorted(_load(changescore.METRICS_FILE, dict).items()) if d in days}


def changes(today):
    if not changescore.CHANGES_FILE.exists():
        return []                       # nothing has been recorded yet
    out = []
    for c in _load(changescore.CHANGES_FILE, list)[-MAX_CHANGES:]:
        entry = {"title": str(c["title"])[:120], "date": date.fromisoformat(c["date"]).isoformat(),
                 "measures": [m for m in c["measures"] if m in changescore.MEASURES]}
        if "results" in c:
            entry["results"] = [{k: r[k] for k in ("measure", "verdict", "days_before", "days_after", "before", "after") if k in r}
                                for r in c["results"]]
            entry["shared_window"] = len(c.get("shared_with", []))
        out.append(entry)
    return out


def netmon_units():
    names = {}
    for kind, units in re.findall(r'^(TIMER|SERVICE)_LIST="([^"]*)"', UNITS_FILE.read_text(), re.M):
        for u in units.split():
            names.update({f"{u}.service": True} if kind == "SERVICE" else {f"{u}.service": True, f"{u}.timer": True})
    return set(names)


def safe_problem_id(pid, units):
    """The id if it is one the self-check can produce, otherwise a placeholder. Other programs' unit names are left out."""
    for prefix in ("failed_", "stopped_"):
        if pid.startswith(prefix):
            return pid if pid[len(prefix):] in units else f"{prefix}other_unit"
    for prefix, known in (("stale_", selfcheck.COLLECTOR_STALE_MIN), ("bad_value_", selfcheck.VALID)):
        if pid.startswith(prefix) and pid[len(prefix):] in known:
            return pid
    for prefix in ("rule_failing_", "rule_silent_"):
        if pid.startswith(prefix):                     # service rules carry names the user typed, so they are not passed on
            return pid if pid[len(prefix):] in {r["id"] for r in alerts.DEFAULT_RULES} else f"{prefix}other_rule"
    return pid if PROBLEM_ID.fullmatch(pid) else "unrecognised_problem"


def selfcheck_days(today):
    days, units = _recent(today, FIGURE_DAYS), netmon_units()
    return {d: sorted({safe_problem_id(str(i), units) for i in ids})
            for d, ids in sorted(_load(selfcheck.HISTORY_FILE, dict).items()) if d in days}


def errors(today):
    """Error lines of the last week, counted by job, code location and error type. The message itself is never kept."""
    days, sources = _recent(today, ERROR_DAYS), {p.name for p in config.SRC_DIR.glob("*.py")}
    if not config.LOG_DIR.is_dir():
        raise FileNotFoundError(config.LOG_DIR)
    found, seen = Counter(), defaultdict(set)
    for path in sorted(config.LOG_DIR.glob("*.log")):
        name = LOG_NAME.match(path.name)
        if not name or name[2] not in days:
            continue
        with open(path, errors="replace") as f:
            for line in f:
                m = ERROR_LINE.match(line)
                if m and m[1] in days and m[2] in sources:
                    key = (name[1], m[2], int(m[3]), m[4] or "")
                    found[key] += 1
                    seen[key].add(m[1])
    return [{"job": job, "file": file, "line": line, "type": kind or None, "count": n, "days": len(seen[job, file, line, kind])}
            for (job, file, line, kind), n in sorted(found.items(), key=lambda kv: (-kv[1], kv[0]))]


def proposals(run=subprocess.run):
    """Earlier review pull requests (branches named review/...). Their titles are left out."""
    r = run(["gh", "pr", "list", "--state", "all", "--limit", "100", "--json", "number,state,headRefName,createdAt,mergedAt,closedAt"],
            cwd=config.APP_DIR, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"gh exited with {r.returncode}")
    return [{"number": int(p["number"]), "state": p["state"], "created": p["createdAt"], "merged": p["mergedAt"], "closed": p["closedAt"]}
            for p in json.loads(r.stdout) if p["headRefName"].startswith("review/")]


def reasons_to_review(digest, today):
    """Why a later stage would call Claude. An empty list means a quiet week."""
    if any(p["state"] == "OPEN" for p in digest["proposals"] or []):
        return []                       # one open proposal at a time
    week = _recent(today, ERROR_DAYS)
    out = []
    if any(ids for d, ids in (digest["selfcheck_days"] or {}).items() if d in week):
        out.append("self-check problems in the last 7 days")
    if any(e["days"] >= REPEAT_DAYS for e in digest["errors"] or []):
        out.append(f"errors repeating on {REPEAT_DAYS} or more of the last {ERROR_DAYS} days")
    for c in digest["changes"] or []:
        scored = (date.fromisoformat(c["date"]) + timedelta(days=changescore.WINDOW_DAYS + 1)).isoformat()
        if scored in week and any(r["verdict"] == "worse" for r in c.get("results", [])):
            out.append("a change scored worse in the last 7 days")
            break
    return out


def build(today=None, run=subprocess.run):
    today = today or date.today()
    digest = {"version": 1, "date": today.isoformat(), "unavailable": []}
    for name, source in (("daily_measures", lambda: daily_measures(today)), ("changes", lambda: changes(today)),
                         ("selfcheck_days", lambda: selfcheck_days(today)), ("errors", lambda: errors(today)),
                         ("proposals", lambda: proposals(run))):
        try:
            digest[name] = source()
        except Exception as e:
            logging.error("digest item %s is unavailable: %s", name, e)
            digest[name] = None
            digest["unavailable"].append(name)
    digest["reasons_to_review"] = reasons_to_review(digest, today)
    return digest


def save(digest):
    DIGEST_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = DIGEST_DIR / f"digest-{digest['date']}.json"
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        json.dump(digest, f, indent=1)
    os.replace(tmp, path)
    for old in sorted(DIGEST_DIR.glob("digest-*.json"))[:-KEEP]:
        old.unlink()
    return path


def main():
    config.setup_logging("review_digest")
    try:
        digest = build()
        path = save(digest)
    except Exception as e:
        logging.exception("the review digest could not be built")
        title, body = "Weekly review digest failed", f"No digest was saved ({type(e).__name__}). Run 'netmon run review_digest' to see why."
        events.record("review", title, body, "warning")
        alerts.deliver(title, body, "warning")
        raise
    reasons = digest["reasons_to_review"]
    detail = f"Saved to data/digests/{path.name}. Nothing was sent. " + (f"Worth reviewing: {'; '.join(reasons)}." if reasons else "Nothing to review.")
    if digest["unavailable"]:
        detail += f" Unavailable: {', '.join(digest['unavailable'])}."
    events.record("review", "Weekly review digest saved", detail, "warning" if digest["unavailable"] else "info")
    print(path.read_text())
    print(detail)


if __name__ == "__main__":
    main()
