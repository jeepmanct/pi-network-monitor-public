#!/usr/bin/env python3
"""Extra loops for the self-improvement feature. Every one is OFF until switched on with `netmon selfimprove feature NAME on`.

    thresholds   learns what is normal per hour and weekday for each alert rule and writes PROPOSALS only
    tests        finds modules no test imports and asks for a tests-only pull request (the gate decides, as for any other change)
    measure      after an automatic deploy, compares page load, CPU load and job times with the week before and reverts if slower
    diagnosis    after an outage, compares router log, drop data and Wi-Fi behaviour with past outages and PROPOSES cause wording
    review       a second, read-only Claude session reviews each pull request before the gate; its verdict is advice only

Proposals (data/selfimprove_proposals.json) are never applied by a timer. Alert rules and wording that goes into reports or provider
evidence only change when you run `netmon selfimprove approve ID`. Nothing here can change the gate, its lists or limits, or the
measure of success used by `measure`: those are constants in this file and in selfimprove_gate.py, both on the never-automatic list
and both covered by the fingerprint recorded when the loop is switched on.
"""
import json
import logging
import math
import os
import statistics
import time
from collections import Counter, defaultdict
from datetime import datetime

import config

FEATURES = ("thresholds", "tests", "measure", "diagnosis", "review")
PROPOSALS_FILE = config.DATA_DIR / "selfimprove_proposals.json"
APPROVED_WORDING_FILE = config.DATA_DIR / "diagnosis_wording_approved.json"
PERF_FILE = config.DATA_DIR / "selfimprove_perf.json"
REVIEW_DIR = config.DATA_DIR / "selfimprove_reviews"
KEEP_PROPOSALS = 100

# --- the measure of success for `measure`. Fixed here on purpose; the loop cannot change it (this file is denied and fingerprinted).
MEASURE_SETTLE_S = 1800          # wait this long after a deploy before measuring
PERF_SAMPLE_EVERY_S = 6 * 3600   # the loop notes how the system performs this often, to know "the week before"
PERF_KEEP_DAYS = 21
PERF_MIN_REFERENCE = 4           # samples from the week before needed to judge at all
SLOWER_RATIO = 1.5               # slower only if worse than the reference by this factor ...
SLOWER_MIN_ABS = {"page_load_s": 0.3, "cpu_load": 0.25, "job_s": 5.0}   # ... and by at least this much
PAGES = ("index.html",)
PAGE_TRIES = 5

# --- thresholds
THRESHOLD_DAYS = 28
THRESHOLD_EVERY_DAYS = 7
MIN_BUCKET_POINTS = 20
RAISE_MARGIN = 1.15
MISSED_BLOCK_DAYS = 14           # never propose loosening alerts while serious problems went unannounced in this many days

# --- diagnosis
DIAG_WINDOW_BEFORE_S, DIAG_WINDOW_AFTER_S = 300, 120
DIAG_MIN_SIMILAR = 5
WIFI_STORM = 5
SIGNS = {"wan_lost": "the router reported the internet link lost", "router_restarted": "the router restarted",
         "wifi_storm": "many devices left Wi-Fi", "drops_seen": "the drop monitor recorded loss"}

# --- tests
MIN_UNTESTED_LINES = 40
REVIEW_WAIT_S = 1800


def _read(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write(path, data):
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = f"{path}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


def feature_on(state, name):
    return bool(state.get("features", {}).get(name))


# ================================================================ proposals store
def proposals():
    return _read(PROPOSALS_FILE, [])


def add_proposal(kind, key, text, data, now):
    """Add a pending proposal unless one with the same key is already pending or was decided in the last 30 days."""
    items = proposals()
    for p in items:
        if p["key"] == key and (p["status"] == "pending" or now - p["created"] < 30 * 86400):
            return None
    nxt = max((int(p["id"][1:]) for p in items), default=0) + 1
    p = {"id": f"P{nxt}", "kind": kind, "key": key, "created": now, "status": "pending", "text": text, "data": data}
    _write(PROPOSALS_FILE, (items + [p])[-KEEP_PROPOSALS:])
    return p


def decide_proposal(pid, approve, now=None, apply_rule=None, add_change=None):
    """Mark a proposal approved or rejected. Approving a threshold applies it through the normal alert-rule settings and records a
    change, so the missed-alert and false-alert measures judge it later. Approving wording only records it: nothing reads it yet."""
    items = proposals()
    p = next((x for x in items if x["id"] == pid), None)
    if not p or p["status"] != "pending":
        raise KeyError(f"no pending proposal {pid}")
    if approve and p["kind"] == "threshold":
        if apply_rule is None:
            import alerts as _alerts
            apply_rule = _alerts.set_rule
        d = p["data"]
        apply_rule(d["rule"], {"threshold": d["proposed"]})
        if add_change is None:
            import changescore
            add_change = changescore.add
        add_change(f"Alert {d['rule']} threshold {d['current']} -> {d['proposed']} (self-improvement proposal {pid})", ["missed_alerts", "false_alerts"])
    elif approve and p["kind"] == "diagnosis_wording":
        _write(APPROVED_WORDING_FILE, _read(APPROVED_WORDING_FILE, []) + [{"id": pid, "text": p["text"], "approved": now or time.time()}])
    p["status"] = "approved" if approve else "rejected"
    p["decided"] = now or time.time()
    _write(PROPOSALS_FILE, items)
    return p


# ================================================================ 1. alert thresholds (proposals only)
def percentile(values, q):
    v = sorted(values)
    if not v:
        return None
    k = (len(v) - 1) * q
    lo, hi = math.floor(k), math.ceil(k)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def bucket_of(ts):
    """(weekend?, hour) in local time."""
    d = datetime.fromtimestamp(ts)
    return (d.weekday() >= 5, d.hour)


def learn_normal(points):
    """points: [(epoch, value)] of window-sized aggregates. Returns {(weekend, hour): p99} for buckets with enough data."""
    by = defaultdict(list)
    for ts, v in points:
        if v is not None:
            by[bucket_of(ts)].append(v)
    return {b: percentile(vs, 0.99) for b, vs in by.items() if len(vs) >= MIN_BUCKET_POINTS}


def round_nice(x):
    if x == 0:
        return 0
    r = round(x, 1 - int(math.floor(math.log10(abs(x)))))      # two significant figures
    return int(r) if r == int(r) else r


def propose_thresholds(rules, query, net_filter, missed_recent, now):
    """One proposal per rule whose limit sits inside normal behaviour (it would fire on an ordinary hour), or far above it.
    `query(sql)` returns rows with `time` and `v`. Only '>' rules with a fixed number are looked at, and only ever to propose RAISING a
    limit that ordinary hours already reach; never when serious problems went unannounced recently. Returns proposals added."""
    added = []
    for r in rules:
        if not r.get("enabled", True) or r.get("pct_of_plan") is not None or r.get("threshold") is None or r.get("op") != ">":
            continue
        tags = "".join(f" AND \"{k}\" = '{v}'" for k, v in (r.get("tags") or {}).items())
        agg = {"mean": "mean", "max": "max", "last": "last", "min": "min"}.get(r.get("agg"), "mean")
        sql = (f'SELECT {agg}("value") AS v FROM "{r["measurement"]}" WHERE time > now() - {THRESHOLD_DAYS}d AND {net_filter}{tags} '
               f'GROUP BY time({int(r.get("window_min", 5))}m) fill(none)')
        try:
            points = [(row["time"], row["v"]) for row in query(sql)]
        except Exception as e:
            logging.error("threshold learning for %s failed: %s", r["id"], e)
            continue
        normal = learn_normal(points)
        if len(normal) < 6:
            continue                                        # not enough hours of the week learned yet
        cur = float(r["threshold"])
        busiest = max(normal.values())
        if busiest < cur or missed_recent:
            continue                                        # fits normal behaviour, or alerts are being missed: never loosen
        proposed = round_nice(busiest * RAISE_MARGIN)
        if proposed <= cur:
            continue
        why = f"in {sum(1 for v in normal.values() if v >= cur)} of {len(normal)} learned hour/day slots the normal level reaches the limit, so an ordinary hour can alert"
        text = f"Alert '{r['name']}': raise the limit from {cur:g} to {proposed:g}{r.get('unit') or ''}: {why}. Judged afterwards by missed and false alerts."
        p = add_proposal("threshold", f"threshold:{r['id']}", text, {"rule": r["id"], "current": cur, "proposed": proposed,
                         "slots": len(normal), "busiest": busiest}, now)
        if p:
            added.append(p)
    return added


# ================================================================ 2. self-testing: find untested modules
def untested_modules(src_dir, tests_dir, is_denied):
    """Modules (not on the never-automatic list) that no test file mentions, largest first."""
    tests = "".join(p.read_text(errors="replace") for p in tests_dir.glob("*.py"))
    out = []
    for p in sorted(src_dir.glob("*.py")):
        name = p.stem
        if is_denied(f"src/{p.name}") or name in tests:
            continue
        n = len(p.read_text(errors="replace").splitlines())
        if n >= MIN_UNTESTED_LINES:
            out.append((n, name))
    return [{"id": f"untested:{n}", "kind": "untested module", "what": f"src/{n}.py ({lines} lines) is not mentioned by any test",
             "weight": 0, "tests_only": True} for lines, n in sorted(out, reverse=True)]


# ================================================================ 3. self-measuring after a deploy
def sample_performance(run_cmd, fetch=None, loadavg=None, units=()):
    """{"page_load_s", "cpu_load", "job_s": {unit: seconds}} right now. Any part that cannot be read is left out."""
    out = {}
    try:
        fetch = fetch or _fetch
        times = sorted(fetch(page) for page in PAGES for _ in range(PAGE_TRIES))
        out["page_load_s"] = statistics.median(times)
    except Exception as e:
        logging.error("page load sample failed: %s", e)
    try:
        out["cpu_load"] = (loadavg or (lambda: os.getloadavg()[1]))()
    except Exception as e:
        logging.error("load sample failed: %s", e)
    jobs = {}
    if units:
        r = run_cmd(["systemctl", "--user", "show", *[f"{u}.service" for u in units], "-p", "Id,ExecMainStartTimestampMonotonic,ExecMainExitTimestampMonotonic"])
        for block in (r.stdout or "").strip().split("\n\n"):
            kv = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
            try:
                start, end = int(kv.get("ExecMainStartTimestampMonotonic", 0)), int(kv.get("ExecMainExitTimestampMonotonic", 0))
            except ValueError:
                continue
            if start and end > start:
                jobs[kv["Id"].removesuffix(".service")] = (end - start) / 1e6
    out["job_s"] = jobs
    return out


def _fetch(page):
    import requests
    t = time.perf_counter()
    requests.get(f"http://localhost:{config.WEB_PORT}/{page}", timeout=15).raise_for_status()
    return time.perf_counter() - t


def record_performance(sample, now):
    """Keep a small history so a deploy can be compared with the week before it."""
    hist = _read(PERF_FILE, [])
    if hist and now - hist[-1]["t"] < PERF_SAMPLE_EVERY_S:
        return False
    hist.append({"t": now, **sample})
    _write(PERF_FILE, [h for h in hist if h["t"] >= now - PERF_KEEP_DAYS * 86400])
    return True


def compare_performance(after, history, deployed_at):
    """(slower, notes). Compares `after` with the median of the samples from the 7 days before the deploy. Needs PERF_MIN_REFERENCE of them."""
    ref = [h for h in history if deployed_at - 7 * 86400 <= h["t"] < deployed_at]
    if len(ref) < PERF_MIN_REFERENCE:
        return False, [f"not enough history to judge ({len(ref)} samples from the week before, need {PERF_MIN_REFERENCE})"]
    notes, slower = [], False

    def judge(name, now_v, ref_vs, floor):
        nonlocal slower
        ref_vs = [v for v in ref_vs if v is not None]
        if now_v is None or len(ref_vs) < PERF_MIN_REFERENCE:
            return
        base = statistics.median(ref_vs)
        bad = now_v > base * SLOWER_RATIO and now_v - base >= floor
        slower = slower or bad
        notes.append(f"{name}: {now_v:.2f} vs {base:.2f} the week before{' - SLOWER' if bad else ''}")
    judge("page load (s)", after.get("page_load_s"), [h.get("page_load_s") for h in ref], SLOWER_MIN_ABS["page_load_s"])
    judge("CPU load", after.get("cpu_load"), [h.get("cpu_load") for h in ref], SLOWER_MIN_ABS["cpu_load"])
    for unit, secs in sorted((after.get("job_s") or {}).items()):
        judge(f"job {unit} (s)", secs, [(h.get("job_s") or {}).get(unit) for h in ref], SLOWER_MIN_ABS["job_s"])
    return slower, notes


# ================================================================ 5. outage self-diagnosis (proposals only)
def outage_signs(entry, router_kinds, offline, wifi_leaves):
    signs = set()
    if router_kinds.get("wan_lost"):
        signs.add("wan_lost")
    if router_kinds.get("logstart"):
        signs.add("router_restarted")
    if wifi_leaves >= WIFI_STORM:
        signs.add("wifi_storm")
    if offline:
        signs.add("drops_seen")
    return signs


def router_window(log_dir, start, end, parse):
    """Counts of what the router said between start and end: {"wan_lost", "logstart"} and the number of Wi-Fi leave lines."""
    kinds, leaves = Counter(), 0
    import router_log
    for path in router_log.segments(log_dir):
        try:
            with open(path, errors="replace") as f:
                for row in f:
                    rec = parse(row.rstrip("\n"))
                    if not rec or not start <= rec["t"] <= end:
                        continue
                    if rec["kind"] == "wan" and rec.get("state") == "lost":
                        kinds["wan_lost"] += 1
                    elif rec["kind"] == "kernel" and rec.get("logstart"):
                        kinds["logstart"] += 1
                    elif rec["kind"] == "wifi" and rec.get("action") == "leave":
                        leaves += 1
        except OSError:
            continue
    return kinds, leaves


def propose_diagnosis(log, signs_by_start, now):
    """For each sign set seen in at least DIAG_MIN_SIMILAR logged outages whose recorded causes agree 80% or more, propose wording.
    Uses only fixed phrases: no router or log text is ever copied into a proposal."""
    groups = defaultdict(list)
    for e in log:
        s = signs_by_start.get(e["start"])
        if s:
            groups[frozenset(s)].append(e.get("cause", "unknown"))
    added = []
    for signs, causes in groups.items():
        top, n = Counter(causes).most_common(1)[0]
        if len(causes) < DIAG_MIN_SIMILAR or n / len(causes) < 0.8:
            continue
        phrase = " and ".join(SIGNS[s] for s in sorted(signs))
        text = (f"Suggested wording for reports: when {phrase}, the cause was '{top}' in {n} of {len(causes)} earlier outages. "
                f"Proposal only: it is not used in any report or evidence until you approve it and wire it in.")
        p = add_proposal("diagnosis_wording", f"diag:{'+'.join(sorted(signs))}:{top}", text,
                         {"signs": sorted(signs), "cause": top, "matches": n, "of": len(causes)}, now)
        if p:
            added.append(p)
    return added


# ================================================================ 6. second-session review (advisory)
REVIEW_MARK = "SELF-REVIEW VERDICT:"


def review_command(number, branch):
    prompt = (f"Review pull request #{number} (branch {branch}) of the Pi Network Monitor as an independent, read-only reviewer. "
              f"Use `gh pr view {number}` and `gh pr diff {number}`. Look for bugs, anything that could lose data, send something out, weaken a safety check, "
              f"or touch alerts, evidence, sharing, backups or the self-improvement code. Do NOT edit, commit, merge or deploy anything. "
              f"Post exactly one comment with `gh pr comment {number} --body ...` whose first line is '{REVIEW_MARK} approve' or '{REVIEW_MARK} concerns', "
              f"followed by at most 10 short lines. Your verdict is advice only; a separate program decides what happens. Then stop. "
              f"End the comment with: 🤖 Generated with [Claude Code](https://claude.com/claude-code)")
    return ["claude", "--bg", "--name", f"selfimprove-review-{number}", "--permission-mode", "dontAsk",
            "--allowedTools", "Read,Grep,Glob,Bash(gh pr view*),Bash(gh pr diff*),Bash(gh pr comment*),Bash(git diff*),Bash(git log*),Bash(git show*)",
            "--disallowedTools", "Edit,Write,Bash(gh pr merge*),Bash(gh pr edit*),Bash(gh pr close*),Bash(git push*),Bash(git commit*),Bash(netmon*),Bash(systemctl*),Bash(sudo*)",
            "--", prompt]


def review_verdict(comments_json):
    """'approve', 'concerns' or None from `gh pr view --json comments` output."""
    try:
        comments = json.loads(comments_json or "{}").get("comments", [])
    except ValueError:
        return None
    for c in reversed(comments):
        body = (c.get("body") or "").lstrip()
        if body.startswith(REVIEW_MARK):
            word = body[len(REVIEW_MARK):].strip().split()[:1]
            return word[0].lower().strip(".,") if word and word[0].lower().strip(".,") in ("approve", "concerns") else "concerns"
    return None
