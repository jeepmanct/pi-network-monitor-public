#!/usr/bin/env python3
"""Self-improvement loop. OFF unless you run `netmon selfimprove on`.

Once a day (after the daily digest) it collects problems the monitor already knows about, asks a background Claude session to fix
ONE of them in a fresh worktree and open a pull request, and then hands the pull request to the gate (selfimprove_gate.py), which
decides from fixed rules, not from Claude's opinion, whether it may be merged and deployed without a person. Everything else is
left open for you.

    netmon selfimprove on | off | status | run-now | log | resume

Safety, in short: kill switch file (data/selfimprove.STOP), at most 2 automatic deploys a day, one pull request at a time, backup
and a recorded previous commit before each deploy, health checks afterwards, automatic revert on any failure and then no more
automatic deploys until you run `netmon selfimprove resume`. Switching on records a fingerprint of the gate and this file; if
either changes, automatic deploys stop until it is switched on again.
"""
import json
import logging
import os
import re
import subprocess
import sys
import time
from datetime import date, datetime
from pathlib import Path

import config
import selfimprove_extras as extras
import selfimprove_gate as gate

STATE_FILE = config.DATA_DIR / "selfimprove.json"
LOG_FILE = config.DATA_DIR / "selfimprove.log"
STOP_FILE = config.DATA_DIR / "selfimprove.STOP"
LOG_MAX_BYTES = 1_000_000
MAX_DEPLOYS_PER_DAY = 2
START_AFTER_HOUR = 8                # local time; the daily digest goes out at 08:00
RETRY_AFTER_DAYS = 14               # a finding that was tried is not tried again sooner
SESSION_TIMEOUT_H = 4               # no pull request by then: give up on the session
PR_BODY_FILE = ".selfimprove-pr-body.md"    # the pull request body a session writes (uncommitted) and passes to `gh pr create --body-file`
VERDICT_FILE = ".selfimprove-verdict.txt"   # a session that finds nothing worth changing writes its reason here (inside its worktree) instead of opening a PR
# Errors of these types are what a down link looks like (a symptom, not a code bug), so they are never worked on.
LINK_ERROR_TYPES = {"ConnectionError", "ConnectTimeout", "ReadTimeout", "Timeout", "NewConnectionError", "MaxRetryError", "gaierror"}
IDLE_GRACE_S = 600                  # a session that is idle (or gone) with no pull request this long after it started is finished
STALL_S = 1800                      # a session reported busy or waiting whose transcript has not changed this long is stuck (no one is there to answer a prompt)
BLOCK_GRACE_S = 120                 # look at what the session is doing this soon after it started (idle/gone still wait for IDLE_GRACE_S)
BLOCKED_S = 300                     # a session waiting on a permission prompt this long is stopped: nobody is there to answer it
EVIDENCE_DIR = ".selfimprove-evidence"      # read-only facts written into the worktree before launch, so the session never needs the live folder
EVIDENCE_MAX_BYTES = 40_000                 # per file
EVIDENCE_OCCURRENCES = 5                    # error occurrences (with their traceback) kept
EVIDENCE_TRACE_LINES = 30
TEST_TIMEOUT_S = 1500
HEALTH_TRIES, HEALTH_SLEEP = 12, 10
FAILED_LABEL = "failed deploy"
HISTORY_KEEP = 60
SLOW_UNIT_S = 120
REPEAT_DAYS = 3
APP_DIR = config.APP_DIR


# --- small helpers ------------------------------------------------------------------------------------------------------------
def run(cmd, cwd=None, timeout=120, check=False):
    """subprocess.run with captured text output. A command that cannot start or times out returns code 127 instead of raising."""
    try:
        r = subprocess.run(cmd, cwd=cwd or APP_DIR, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        r = subprocess.CompletedProcess(cmd, 127, "", f"{type(e).__name__}: {e}")
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(map(str, cmd))[:80]} failed: {(r.stderr or r.stdout)[-300:]}")
    return r


def log(msg, now=None):
    """One plain line in data/selfimprove.log (kept small: the old half is dropped when it passes 1 MB)."""
    stamp = datetime.fromtimestamp(now or time.time()).strftime("%Y-%m-%d %H:%M:%S")
    try:
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        if LOG_FILE.exists() and LOG_FILE.stat().st_size > LOG_MAX_BYTES:
            lines = LOG_FILE.read_text().splitlines()[-2000:]
            LOG_FILE.write_text("\n".join(lines) + "\n")
        with open(LOG_FILE, "a") as f:
            f.write(f"{stamp} {msg}\n")
    except OSError as e:
        logging.error("selfimprove log: %s", e)
    logging.info(msg)


def load_state():
    try:
        with open(STATE_FILE) as f:
            s = json.load(f)
        if not isinstance(s, dict):
            raise ValueError
    except (OSError, ValueError):
        s = {}
    s.setdefault("enabled", False)
    s.setdefault("fingerprint", None)
    s.setdefault("halted", None)            # {"reason", "at"} after a failed deploy
    s.setdefault("deploys", [])             # epoch seconds of automatic deploys
    s.setdefault("attempts", {})            # finding id -> {"at", "outcome"}
    s.setdefault("current", None)           # the one change in flight
    s.setdefault("features", {})            # optional extra loops, all off until switched on
    s.setdefault("extras_done", {})         # when each periodic extra last ran
    s.setdefault("history", [])             # [{"at", "event", "detail"}]
    return s


def save_state(s):
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    s["history"] = s["history"][-HISTORY_KEEP:]
    tmp = f"{STATE_FILE}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(s, f, indent=1)
    os.replace(tmp, STATE_FILE)


def note(s, event, detail, now=None):
    now = now or time.time()
    s["history"].append({"at": now, "event": event, "detail": detail})
    log(f"{event}: {detail}", now)


def notify(title, body, severity="warning"):
    """Tell the user. Never raises. Tests replace this."""
    try:
        import alerts
        import events
        events.record("selfimprove", title, body, severity)
        alerts.deliver(title, body, severity)
    except Exception as e:
        logging.error("selfimprove could not notify: %s", e)


def status_problem(s):
    """Why the loop may not act right now, or None."""
    if not s["enabled"]:
        return "switched off"
    if STOP_FILE.exists():
        return f"kill switch present ({STOP_FILE.name})"
    return None


def deploy_problem(s, root=None):
    root = root or APP_DIR
    """Extra reasons automatic DEPLOYS (not pull requests) are stopped."""
    if s["halted"]:
        return f"stopped after a failed deploy ({s['halted']['reason']}); run: netmon selfimprove resume"
    try:
        if s["fingerprint"] != gate.fingerprint(root):
            return "the gate or the loop changed since it was switched on; review it, then run: netmon selfimprove on"
    except OSError as e:
        return f"cannot read the gate: {e}"
    return None


def deploys_today(s, now):
    midnight = datetime.combine(datetime.fromtimestamp(now).date(), datetime.min.time()).timestamp()
    return [t for t in s["deploys"] if t >= midnight]


# --- findings ----------------------------------------------------------------------------------------------------------------
def findings(today=None, run_cmd=run, run_tests=None):
    """Known problems, as small structured items. Only ids, counts and code locations: no log text."""
    today = today or date.today()
    out = []
    try:
        import selfcheck
        for p in selfcheck.load_result().get("problems", []):
            if p["id"].startswith("failed_") and not unit_still_failed(p["id"][len("failed_"):], run_cmd):
                continue                # the saved result is old: that service has run fine since
            out.append({"id": f"selfcheck:{p['id']}", "kind": "failed check", "what": p["id"], "weight": 3})
    except Exception as e:
        log(f"findings: self-check unavailable ({e})")
    try:
        import review_digest
        for e in review_digest.errors(today):
            if gate.denied(f"src/{e['file']}"):
                continue                # the gate would refuse any change to that file, so a session could only give up
            if e["days"] >= REPEAT_DAYS and e["type"] not in LINK_ERROR_TYPES:
                out.append({"id": f"error:{e['file']}:{e['line']}:{e['type'] or ''}", "kind": "repeating error",
                            "what": f"{e['file']} line {e['line']} {e['type'] or ''} on {e['days']} of the last 7 days ({e['count']} times, job {e['job']})",
                            "weight": 2})
    except Exception as e:
        log(f"findings: error counts unavailable ({e})")
    try:
        import monitor_health
        for row in monitor_health.missed_alerts(today)[-7:]:
            if row["count"]:
                out.append({"id": f"missed_alerts:{row['date']}", "kind": "missed alert", "what": f"{row['count']} missed on {row['date']}", "weight": 2})
    except Exception as e:
        log(f"findings: missed alerts unavailable ({e})")
    out += slow_units(run_cmd)
    if extras.feature_on(load_state(), "tests"):
        try:
            out += extras.untested_modules(APP_DIR / "src", APP_DIR / "tests", gate.denied)[:3]
        except Exception as e:
            log(f"findings: untested modules unavailable ({e})")
    if not out:                         # the full suite is slow, so only when nothing else is known
        sha = run_cmd(["git", "-C", str(APP_DIR), "rev-parse", f"origin/{gate.BASE_BRANCH}"]).stdout.strip()
        if sha and not (run_tests or run_full_tests)(sha, run_cmd):
            out.append({"id": "tests:master", "kind": "failing tests", "what": f"the full test suite fails on {gate.BASE_BRANCH}", "weight": 4})
    out.sort(key=lambda f: (-f["weight"], f["id"]))
    return out


def unit_still_failed(unit, run_cmd=run):
    """False only when systemd clearly says the unit is fine now; any doubt keeps the finding."""
    r = run_cmd(["systemctl", "--user", "is-failed", unit], timeout=30)
    return not (r.returncode != 0 and (r.stdout or "").strip() in ("active", "inactive", "activating", "reloading"))


def slow_units(run_cmd=run):
    """Collector runs whose last run took longer than SLOW_UNIT_S."""
    out = []
    try:
        units = re.findall(r'^TIMER_LIST="([^"]*)"', (APP_DIR / "scripts" / "units.sh").read_text(), re.M)[0].split()
        r = run_cmd(["systemctl", "--user", "show", *[f"{u}.service" for u in units], "-p", "Id,ExecMainStartTimestampMonotonic,ExecMainExitTimestampMonotonic"])
        for block in r.stdout.strip().split("\n\n"):
            kv = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
            start, end = int(kv.get("ExecMainStartTimestampMonotonic", 0) or 0), int(kv.get("ExecMainExitTimestampMonotonic", 0) or 0)
            if start and end > start and (end - start) / 1e6 > SLOW_UNIT_S:
                name = kv["Id"].removesuffix(".service")
                out.append({"id": f"slow:{name}", "kind": "slow spot", "what": f"{name} took {(end - start) / 1e6:.0f} s on its last run", "weight": 1})
    except Exception as e:
        log(f"findings: unit timings unavailable ({e})")
    return out


def pick(found, s, now):
    cutoff = now - RETRY_AFTER_DAYS * 86400
    for f in found:
        if s["attempts"].get(f["id"], {}).get("at", 0) < cutoff:
            return f
    return None


# --- evidence: what the session needs, copied INTO its worktree ---------------------------------------------------------------
# A background session has nobody to answer a permission prompt, and reading the live folder (logs, db) is outside its worktree, so it
# would wait forever. Instead the launcher writes the facts it needs here, scrubbed and size capped, and the live folder is off limits.
_SCRUB = [(re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "<email>"),
          (re.compile(r"(?i)\b(password|passwd|token|secret|api[_-]?key|authorization|cookie)\b(\s*[=:]\s*)\S+"), r"\1\2<redacted>"),
          (re.compile(r"\b[A-Za-z0-9_\-]{32,}\b"), "<redacted>")]


def scrub(text):
    for rx, sub in _SCRUB:
        text = rx.sub(sub, text)
    return text


def _cap(text, limit=EVIDENCE_MAX_BYTES):
    raw = scrub(text).encode("utf-8", "replace")
    return raw.decode("utf-8", "ignore") if len(raw) <= limit else raw[-limit:].decode("utf-8", "ignore")


def evidence_log_lines(finding, today=None):
    """For an `error:FILE:LINE:TYPE` finding: the last few matching log entries with their traceback, plus counts per day and job."""
    parts = finding["id"].split(":")
    if parts[0] != "error" or len(parts) < 3 or not parts[2].isdigit():
        return "", ""
    import review_digest as rd
    want_file, want_line = parts[1], int(parts[2])
    days = rd._recent(today or date.today(), rd.ERROR_DAYS)
    entries, per_day = [], {}
    for path in sorted(config.LOG_DIR.glob("*.log")):
        name = rd.LOG_NAME.match(path.name)
        if not name or name[2] not in days:
            continue
        keep = 0
        for line in path.read_text(errors="replace").splitlines():
            m = rd.ERROR_LINE.match(line)
            if m:
                keep = 0
                if m[2] == want_file and int(m[3]) == want_line:
                    entries.append([f"[{path.name}]", line])
                    per_day[(m[1], name[1])] = per_day.get((m[1], name[1]), 0) + 1
                    keep = EVIDENCE_TRACE_LINES
            elif keep > 0 and not re.match(r"^\d{4}-\d\d-\d\d ", line):
                entries[-1].append(line)
                keep -= 1
            else:
                keep = 0
    logs = "\n\n".join("\n".join(e) for e in entries[-EVIDENCE_OCCURRENCES:])
    stats = "\n".join(f"{d} job {j}: {n} time(s)" for (d, j), n in sorted(per_day.items()))
    return logs, stats


def evidence_unit(finding):
    """The systemd user unit worth reading the journal of, or ''."""
    m = re.match(r"(?:selfcheck:failed_|slow:)([a-z0-9_.@-]+)$", finding["id"])
    if m:
        return m[1].removesuffix(".service")
    m = re.search(r"\bjob ([a-z0-9_]+)\)?$", finding.get("what", ""))
    return m[1] if m else ""


def write_evidence(finding, worktree, run_cmd=run, today=None):
    """Writes WORKTREE/.selfimprove-evidence/ (git-ignored by its own .gitignore). Never raises: a missing piece is noted in the README."""
    d = Path(worktree) / EVIDENCE_DIR
    notes = []
    try:
        d.mkdir(parents=True, exist_ok=True)
        (d / ".gitignore").write_text("*\n")
        (d / "problem.txt").write_text(_cap(f"{finding['kind']}: {finding['what']}\nid: {finding['id']}\n"))
        try:
            logs, stats = evidence_log_lines(finding, today)
            if logs:
                (d / "log-lines.txt").write_text(_cap(logs))
                (d / "stats.txt").write_text(_cap(stats + "\n"))
            elif finding["id"].startswith("error:"):
                notes.append("log lines unavailable (no matching entries in the last week)")
        except Exception as e:
            notes.append(f"log lines unavailable ({type(e).__name__})")
        unit = evidence_unit(finding)
        if unit:
            r = run_cmd(["journalctl", "--user", "-u", unit, "-n", "80", "--no-pager"], timeout=30)
            if r.returncode == 0 and (r.stdout or "").strip():
                (d / "journal.txt").write_text(_cap(r.stdout))
            else:
                notes.append(f"no journal lines for unit {unit}")
        have = sorted(p.name for p in d.iterdir() if p.name not in (".gitignore", "README.txt"))
        (d / "README.txt").write_text("Read-only facts for this problem, copied here for you by the launcher (scrubbed, size capped).\n"
                                      "Everything you need is in this folder. The live copy of the monitor is off limits and not needed.\n"
                                      f"Files: {', '.join(have) or 'none'}\n" + "".join(f"Note: {n}\n" for n in notes))
    except OSError as e:
        log(f"evidence for {finding['id']} could not be written: {e}")
    return d


# --- starting a session -----------------------------------------------------------------------------------------------------
def prompt_for(finding, branch, worktree):
    py = APP_DIR / ".venv" / "bin" / "python"
    tests_rules = ("THIS IS A TESTS-ONLY JOB: add ONE new file tests/test_<module>.py with tests for the module named above and change nothing else "
                   "(no source edits, no edits to existing tests, no conftest). Tests must use the existing fixtures, touch no real data and no network. "
                   "Instead of a before/after measurement, give the number of tests added and the lines they cover.\n" if finding.get("tests_only") else "")
    return f"""You are fixing ONE problem in the Pi Network Monitor, working only in this git worktree: {worktree} (branch {branch}).

Problem ({finding['kind']}): {finding['what']}  [id {finding['id']}]

Rules (a separate program checks them; breaking one just means a person has to review your pull request):
- Fix only this one problem. One small change: at most {gate.MAX_CHANGED_LINES} changed lines in at most {gate.MAX_FILES} files.
- Changes can only go live without a person when they are: {', '.join(gate.UI_FILES)} wording/CSS, graph and report rendering, removal of unused code/imports, or performance caching.
- Never touch alerts or alert rules, evidence/abuse reports, mail or notifications, sharing/sign-in/gateway, backups/restore, data files,
  systemd units, requirements, install scripts, or anything named selfimprove. Add no dependencies and change no stored data format.
- The live copy {APP_DIR} is OFF LIMITS and you do not need it: do not read, list, grep or run anything in it (that would stop on a
  permission prompt that nobody can answer). Everything you need about the problem is in {worktree}/{EVIDENCE_DIR}/ (start with README.txt:
  the problem, the matching log lines and traceback, per-day counts, recent journal lines). It is not committed; do not add it to git.
  Do not merge, deploy, restart services or run `netmon update`.
- If the fix does not fit these limits, still make the best small fix you can; do not widen it.
- If, after looking, NO code change is the right answer (for example the errors only happen while the internet is down, the problem has gone away,
  or the only fix would be in code you may not touch), do not open a pull request. Write one to three plain sentences saying what you found and why
  nothing should change into the file {worktree}/{VERDICT_FILE} (do not commit it), then stop. That file is how a person sees you did look.
- The monitor's services are systemd USER units. If the evidence folder is not enough, read their logs with one plain command: `journalctl --user -u NAME -n 50 --no-pager`
  (no pipes, no `;`, no systemctl: a command that includes a denied part is refused whole). Plain `journalctl -u NAME` shows nothing.

{tests_rules}Steps: measure the problem first (a number: timing, count, error rate; say how); make the fix; run the FULL suite with
`{py} -m pytest` from the worktree and make it pass; measure again; commit; `git push -u origin {branch}`; open a pull request into
master. The body has the problem, the change, and a before/after table of your measurements, plus the test result, and ends with:
🤖 Generated with [Claude Code](https://claude.com/claude-code). Write the body with the Write tool into {worktree}/{PR_BODY_FILE} (do not commit it),
then open the pull request with ONE single-line command and no pipes: `gh pr create --base master --title "SHORT TITLE" --body-file {worktree}/{PR_BODY_FILE}`
(a command with a multi-line --body is refused by the permission rules, because the allow rule does not match across lines). End commit messages with:
Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>. Then stop."""


# `claude --bg` refuses to start in a folder that has never been trusted. A new path per run would need a new trust prompt every time,
# so every run uses this ONE worktree path: accept the trust prompt for it once (run `claude` in that folder) and it stays trusted.
WORK_NAME = "netmon-si-work"


def claude_command(prompt, name):
    deny = ["Bash(gh pr merge*)", "Bash(git push origin master*)", "Bash(git push * master*)", "Bash(git push --force*)",
            "Bash(netmon *)", "Bash(*bin/netmon*)", "Bash(systemctl*)", "Bash(sudo*)", "Bash(rm -rf*)",
            "Bash(journalctl*--vacuum*)", "Bash(journalctl*--rotate*)", "Bash(journalctl*--flush*)", "Bash(journalctl*--relinquish*)",
            # the live folder: denied outright (a prompt would hang a session nobody can answer); the pytest python under .venv stays allowed
            f"Read(/{APP_DIR}/**)", f"Edit(/{APP_DIR}/**)", f"Write(/{APP_DIR}/**)",
            f"Bash(*{APP_DIR}/data*)", f"Bash(*{APP_DIR}/logs*)", f"Bash(*{APP_DIR}/netmon.conf*)", f"Bash(*{APP_DIR}/src*)", f"Bash(*{APP_DIR}/web*)"]
    allow = ["Read", "Edit", "Write", "Grep", "Glob", "Bash(git *)", "Bash(gh pr create*)", "Bash(gh pr view*)", "Bash(gh pr list*)", "Bash(gh pr diff*)", "Bash(gh pr checks*)",
             f"Bash({APP_DIR}/.venv/bin/python*)", "Bash(ls*)", "Bash(grep*)", "Bash(wc*)", "Bash(time*)", "Bash(curl http://localhost*)",
             "Bash(journalctl*)",
             # read-only shell helpers sessions chain with `cd` and `;` (without these the first `cd ...; cat evidence` hangs on a permission prompt);
             # the live-folder deny rules above still apply to every one of them
             "Bash(cd *)", "Bash(cat*)", "Bash(head*)", "Bash(tail*)"]  # read logs only: the vacuum/rotate/flush options are denied above
    # dontAsk: anything not in the allow list is refused outright instead of raising a prompt nobody can answer (a prompt hangs the session
    # until the loop kills it, which is what every run on 2026-12-06 died of); the session sees the refusal and tries another way
    return ["claude", "--bg", "--name", name, "--permission-mode", "dontAsk",
            "--allowedTools", ",".join(allow), "--disallowedTools", ",".join(deny), "--", prompt]


def session_id(out):
    """The short id `claude --bg` prints in its hint lines (`claude stop <id>`); empty when it is not there."""
    m = re.search(r"claude (?:stop|logs|attach|rm) ([0-9a-f]{6,})", out or "")
    return m.group(1) if m else ""


def start_session(s, finding, now, run_cmd=run):
    ident = time.strftime("%Y%m%d", time.localtime(now)) + "-" + re.sub(r"[^a-z0-9]+", "-", finding["id"].lower()).strip("-")[:30]
    branch = f"{gate.BRANCH_PREFIX}{ident}"
    worktree = APP_DIR.parent / WORK_NAME
    run_cmd(["git", "-C", str(APP_DIR), "worktree", "remove", "--force", str(worktree)], timeout=60)  # a leftover from a failed run
    run_cmd(["git", "-C", str(APP_DIR), "worktree", "prune"], timeout=60)
    for cmd in (["git", "-C", str(APP_DIR), "fetch", "-q", "origin"],
                ["git", "-C", str(APP_DIR), "worktree", "add", "-q", "-b", branch, str(worktree), f"origin/{gate.BASE_BRANCH}"]):
        r = run_cmd(cmd, timeout=120)
        if r.returncode != 0:
            raise RuntimeError(f"{' '.join(cmd[3:5])} failed: {(r.stderr or '')[-200:]}")
    write_evidence(finding, worktree, run_cmd)
    r = run_cmd(claude_command(prompt_for(finding, branch, worktree), f"selfimprove-{ident}"), cwd=str(worktree), timeout=60)
    if r.returncode != 0:
        run_cmd(["git", "-C", str(APP_DIR), "worktree", "remove", "--force", str(worktree)])
        raise RuntimeError(f"could not start the Claude session: {(r.stderr or r.stdout)[-200:]}")
    s["current"] = {"finding": finding, "branch": branch, "worktree": str(worktree), "session": session_id(r.stdout),
                    "started": now, "pr": None, "stage": "working"}
    s["attempts"][finding["id"]] = {"at": now, "outcome": "started", "kind": finding["kind"], "what": finding["what"]}
    note(s, "started", f"{finding['kind']}: {finding['what']} -> branch {branch}", now)


# --- the pull request: facts, then the gate -----------------------------------------------------------------------------------
def find_pr(branch, run_cmd=run):
    r = run_cmd(["gh", "pr", "list", "--head", branch, "--state", "all", "--json",
                 "number,state,isDraft,headRefOid,headRefName,baseRefName,isCrossRepository,mergeable,url"], timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"gh pr list failed: {(r.stderr or '')[-200:]}")
    prs = json.loads(r.stdout or "[]")
    return prs[0] if prs else None


def known_modules(run_cmd=run):
    """Everything the base tree already imports, plus the project's own modules."""
    mods = {p.stem for p in (APP_DIR / "src").glob("*.py")}
    r = run_cmd(["git", "-C", str(APP_DIR), "grep", "-hE", r"^\s*(import|from) \w", f"origin/{gate.BASE_BRANCH}", "--", "src", "tests"], timeout=60)
    for line in (r.stdout or "").splitlines():
        m = gate.IMPORT_LINE.match(line)
        if m:
            mods.add((m[1] or m[2]).split(".")[0])
    return frozenset(mods)


def gather_facts(pr, run_cmd=run, test_runner=None):
    """Compute the facts ourselves from git and the tests; nothing Claude wrote is trusted."""
    sha = pr["headRefOid"]
    run_cmd(["git", "-C", str(APP_DIR), "fetch", "-q", "origin", gate.BASE_BRANCH, pr["headRefName"]], timeout=120)
    span = f"origin/{gate.BASE_BRANCH}...{sha}"
    numstat = run_cmd(["git", "-C", str(APP_DIR), "diff", "--numstat", "--no-renames", span], timeout=60)
    raw = run_cmd(["git", "-C", str(APP_DIR), "diff", "--raw", "--no-renames", span], timeout=60)
    patch = run_cmd(["git", "-C", str(APP_DIR), "diff", "--no-renames", "-U0", span], timeout=60)
    if 127 in (numstat.returncode, raw.returncode, patch.returncode) or numstat.returncode or raw.returncode or patch.returncode:
        raise RuntimeError("could not read the diff")
    files = gate.parse_numstat(numstat.stdout, raw.stdout, patch.stdout)
    # the diff is against the merge base, so line numbers of deleted lines refer to THAT version, not to where master is now
    mb = run_cmd(["git", "-C", str(APP_DIR), "merge-base", f"origin/{gate.BASE_BRANCH}", sha], timeout=60)
    base = mb.stdout.strip() if mb.returncode == 0 else ""
    unused = {}
    for c in files:
        gone = c.new_mode == "000000"
        if c.path.endswith(".py") and not c.binary:
            r = run_cmd(["git", "-C", str(APP_DIR), "show", f"{sha}:{c.path}"], timeout=60)
            c.new_source = "" if gone else (r.stdout if r.returncode == 0 else None)
            if c.deleted_linenos:
                unused[c.path] = unused_lines(c.path, base, run_cmd)
        elif c.path.endswith(".html") and not c.binary and not gone:
            r = run_cmd(["git", "-C", str(APP_DIR), "show", f"{sha}:{c.path}"], timeout=60)
            c.script_added = len(set(c.added_linenos) & gate.script_line_numbers(r.stdout)) if r.returncode == 0 else len(c.added_linenos) or 1
    passed = (test_runner or run_full_tests)(sha, run_cmd)
    return gate.Facts(head_ref=pr["headRefName"], base_ref=pr["baseRefName"], files=files, tests_passed=passed,
                      known_modules=known_modules(run_cmd), same_repo=not pr.get("isCrossRepository"), draft=bool(pr.get("isDraft")),
                      unused=unused)


def unused_lines(path, base_ref, run_cmd=run):
    """Lines of the merge-base version of a file that ruff flags as unused imports (F401 only: an unused variable's line can hold a
    call with a side effect). Empty if ruff or the base cannot be read."""
    import tempfile
    if not base_ref:
        return set()
    base = run_cmd(["git", "-C", str(APP_DIR), "show", f"{base_ref}:{path}"], timeout=60)
    if base.returncode != 0:
        return set()
    ruff = os.environ.get("NETMON_RUFF") or str(APP_DIR / ".venv" / "bin" / "ruff")
    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "base.py")
        with open(f, "w") as fh:
            fh.write(base.stdout)
        r = run_cmd([ruff, "check", "--isolated", "--select", "F401", "--output-format", "json", "--no-cache", f], timeout=60)
    try:
        rows = json.loads(r.stdout or "[]")
    except ValueError:
        return set()
    return {n for row in rows for n in range(row["location"]["row"], row["end_location"]["row"] + 1)}


def run_full_tests(sha, run_cmd=run):
    """The whole suite on exactly that commit, in a throwaway worktree."""
    stage = APP_DIR.parent / f"netmon-si-test-{sha[:8]}"
    py = os.environ.get("NETMON_PY") or str(APP_DIR / ".venv" / "bin" / "python")
    try:
        if run_cmd(["git", "-C", str(APP_DIR), "worktree", "add", "-q", "--detach", str(stage), sha], timeout=120).returncode != 0:
            return False
        return run_cmd([py, "-m", "pytest", "-q", "-x"], cwd=str(stage), timeout=TEST_TIMEOUT_S).returncode == 0
    finally:
        run_cmd(["git", "-C", str(APP_DIR), "worktree", "remove", "--force", str(stage)], timeout=60)
        run_cmd(["git", "-C", str(APP_DIR), "worktree", "prune"], timeout=60)


def gh_comment(number, text, run_cmd=run):
    run_cmd(["gh", "pr", "comment", str(number), "--body", f"{text}\n\n(automatic: netmon selfimprove)"], timeout=60)


# --- deploy, health, revert -----------------------------------------------------------------------------------------------------
def live_head(run_cmd=run):
    r = run_cmd(["git", "-C", str(APP_DIR), "rev-parse", "HEAD"])
    return r.stdout.strip() if r.returncode == 0 else None


def preflight(run_cmd=run):
    """The live folder must be clean, on master and level with origin, so the only thing `netmon update` can bring is this change."""
    run_cmd(["git", "-C", str(APP_DIR), "fetch", "-q", "origin"], timeout=120)
    branch = run_cmd(["git", "-C", str(APP_DIR), "symbolic-ref", "--short", "-q", "HEAD"]).stdout.strip()
    dirty = run_cmd(["git", "-C", str(APP_DIR), "status", "--porcelain"]).stdout.strip()
    head = live_head(run_cmd)
    origin = run_cmd(["git", "-C", str(APP_DIR), "rev-parse", f"origin/{gate.BASE_BRANCH}"]).stdout.strip()
    if branch != gate.BASE_BRANCH:
        return f"the live folder is on {branch or 'no branch'}, not {gate.BASE_BRANCH}"
    if dirty:
        return "the live folder has uncommitted changes"
    if not head or head != origin:
        return f"the live folder is not level with origin/{gate.BASE_BRANCH}"
    return None


def health_checks(run_cmd=run, sleep=time.sleep, tries=HEALTH_TRIES, pause=HEALTH_SLEEP, now=time.time):
    """(ok, why). Services active, API answers, `netmon doctor` passes, and the newest per-minute reading is fresh."""
    import selfcheck
    why = "never checked"
    for i in range(tries):
        if i:
            sleep(pause)
        units = run_cmd(["systemctl", "--user", "is-active", *selfcheck.CORE_UNITS])
        if units.returncode != 0:
            why = "a core service is not active"
            continue
        api = run_cmd(["curl", "-fsS", "-m", "10", f"http://localhost:{config.API_PORT}/report/status"])
        if api.returncode != 0:
            why = "the API does not answer"
            continue
        doc = run_cmd([str(APP_DIR / "bin" / "netmon"), "doctor"], timeout=180)
        if doc.returncode != 0:
            why = "netmon doctor reports a problem"
            continue
        fresh = data_is_fresh(now())
        if not fresh:
            why = "no new per-minute data in the last 3 minutes"
            continue
        return True, ""
    return False, why


def data_is_fresh(now, query=None):
    try:
        if query is None:
            import alerts
            query = alerts.influx_query
        rows = query("SELECT last(value) FROM network_up")
        return bool(rows) and now - float(rows[0]["time"]) <= 180
    except Exception as e:
        log(f"freshness check failed: {e}")
        return False


def revert(prev, deployed, run_cmd=run):
    """Put the live folder back on `prev`. Only if it is still on the commit we deployed (or already back on prev)."""
    head = live_head(run_cmd)
    if head == prev:
        return True, "already on the previous commit"
    if head != deployed:
        return False, "the live folder moved on to something else; not reverting by script"
    if run_cmd(["git", "-C", str(APP_DIR), "reset", "-q", "--hard", prev]).returncode != 0:
        return False, "git reset failed"
    inst = run_cmd([str(APP_DIR / "install.sh"), "--no-system"], timeout=600)
    return inst.returncode == 0, "reinstalled the previous version" if inst.returncode == 0 else "install.sh failed after the revert"


def open_revert_pr(number, deployed, prev, run_cmd=run):
    """A pull request that undoes the deployed commit on origin/master, so a later `netmon update` does not bring it back.
    It is merged automatically ONLY if the result is byte-for-byte the tree that was running before (nothing else landed since)."""
    branch = f"{gate.BRANCH_PREFIX}revert-{deployed[:8]}"
    work = APP_DIR.parent / f"netmon-si-revert-{deployed[:8]}"
    try:
        run_cmd(["git", "-C", str(APP_DIR), "fetch", "-q", "origin"], timeout=120)
        if run_cmd(["git", "-C", str(APP_DIR), "worktree", "add", "-q", "-b", branch, str(work), f"origin/{gate.BASE_BRANCH}"], timeout=120).returncode:
            return None, "could not make a worktree for the revert"
        r = run_cmd(["git", "-C", str(work), "revert", "--no-edit", "-m", "1", deployed], timeout=60)
        if r.returncode != 0:
            r = run_cmd(["git", "-C", str(work), "revert", "--no-edit", deployed], timeout=60)
        if r.returncode != 0:
            return None, "git revert did not apply cleanly"
        same = run_cmd(["git", "-C", str(work), "diff", "--quiet", prev, "HEAD"]).returncode == 0
        run_cmd(["git", "-C", str(work), "commit", "-q", "--amend", "-m",
                 f"Revert automatic change (PR #{number}): failed deploy\n\nCo-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"])
        if run_cmd(["git", "-C", str(work), "push", "-q", "-u", "origin", branch], timeout=120).returncode:
            return None, "could not push the revert branch"
        pr = run_cmd(["gh", "pr", "create", "--base", gate.BASE_BRANCH, "--head", branch, "--title", f"Revert PR #{number} (failed deploy)",
                      "--body", f"Undoes the automatic change from PR #{number}, which failed its health checks after deploy.\n\n"
                                f"Identical to the previously running tree: {'yes' if same else 'NO, review before merging'}.\n\n"
                                "🤖 Generated with [Claude Code](https://claude.com/claude-code)"], timeout=60)
        if pr.returncode:
            return None, "could not open the revert pull request"
        if same:
            m = run_cmd(["gh", "pr", "merge", branch, "--squash", "--delete-branch"], timeout=60)
            return pr.stdout.strip(), "opened and merged" if m.returncode == 0 else "opened; merge failed, merge it by hand"
        return pr.stdout.strip(), "opened; not merged because master has other changes, merge it by hand"
    finally:
        run_cmd(["git", "-C", str(APP_DIR), "worktree", "remove", "--force", str(work)], timeout=60)


def auto_deploy(s, pr, sha, now, run_cmd=run, health=health_checks):
    """Gate has said yes. Backup, record the previous commit, merge that exact commit, `netmon update`, check, revert on failure."""
    number = pr["number"]
    bad = status_problem(s) or deploy_problem(s)
    if bad:
        return "held", bad
    if len(deploys_today(s, now)) >= MAX_DEPLOYS_PER_DAY:
        return "held", f"already {MAX_DEPLOYS_PER_DAY} automatic deploys today"
    bad = preflight(run_cmd)
    if bad:
        return "held", bad
    prev = live_head(run_cmd)
    if run_cmd([str(APP_DIR / "scripts" / "backup.sh")], timeout=900).returncode != 0:
        return "held", "the backup failed, so nothing was deployed"
    s["current"]["prev"] = prev
    s["current"]["stage"] = "deploying"
    save_state(s)
    if status_problem(load_state()):
        return "held", "switched off or stopped just before the merge"
    m = run_cmd(["gh", "pr", "merge", str(number), "--squash", "--match-head-commit", sha], timeout=120)
    if m.returncode != 0:
        return "held", f"merge refused: {(m.stderr or '')[-150:]}"
    s["deploys"].append(now)
    note(s, "merged", f"PR #{number} at {sha[:8]}, previous live commit {prev[:8]}", now)
    save_state(s)
    upd = run_cmd([str(APP_DIR / "bin" / "netmon"), "update"], timeout=1800)
    deployed = live_head(run_cmd)
    ok, why = (False, "netmon update did not apply the change") if upd.returncode != 0 or deployed == prev else health(run_cmd)
    if ok:
        if extras.feature_on(s, "measure"):
            s["current"].update(stage="measuring", measure_at=now + extras.MEASURE_SETTLE_S, deployed=deployed, deployed_at=now, sha=sha)
            return "measuring", f"{prev[:8]} -> {deployed[:8]}; measuring in {extras.MEASURE_SETTLE_S // 60} min"
        return "deployed", f"{prev[:8]} -> {deployed[:8]}"
    return "failed", fail_deploy(s, number, sha, prev, deployed, why, now, run_cmd)


def fail_deploy(s, number, sha, prev, deployed, why, now, run_cmd=run):
    """Revert, label, open the revert PR, stop automatic deploys. Returns a one-line account."""
    rv, rv_msg = revert(prev, deployed, run_cmd)
    run_cmd(["gh", "label", "create", FAILED_LABEL, "--color", "B60205", "--force"], timeout=60)
    run_cmd(["gh", "pr", "edit", str(number), "--add-label", FAILED_LABEL], timeout=60)
    rpr, rpr_msg = open_revert_pr(number, deployed or sha, prev)
    gh_comment(number, f"Failed deploy: {why}. Live folder: {rv_msg}. Revert pull request: {rpr or 'none'} ({rpr_msg}).", run_cmd)
    s["halted"] = {"reason": f"PR #{number}: {why}", "at": now}
    return f"{why}; {rv_msg}; revert PR {rpr or 'none'} ({rpr_msg})"


def measure_step(s, now, run_cmd=run, sampler=None):
    """After an automatic deploy (feature `measure`): once settled, compare with the week before. Slower -> revert like a failed health check."""
    cur = s["current"]
    if now < cur["measure_at"]:
        return
    sample = (sampler or measure_sample)(run_cmd)
    slower, notes = extras.compare_performance(sample, extras._read(extras.PERF_FILE, []), cur["deployed_at"])
    for n in notes:
        log(f"measure PR #{cur['pr']}: {n}", now)
    if not slower:
        s["attempts"][cur["finding"]["id"]]["outcome"] = "deployed"
        note(s, "measured", f"PR #{cur['pr']}: not slower than the week before ({len(notes)} figures)", now)
        finish(s, run_cmd)
        return
    why = "slower than the week before: " + "; ".join(n for n in notes if "SLOWER" in n)
    detail = fail_deploy(s, cur["pr"], cur.get("sha", ""), cur["prev"], cur["deployed"], why, now, run_cmd)
    s["attempts"][cur["finding"]["id"]]["outcome"] = "failed"
    note(s, "failed", f"PR #{cur['pr']}: {detail}", now)
    log(f"learned: PR #{cur['pr']} ({cur['finding']['kind']}: {cur['finding']['what']}) made the monitor slower and was reverted; {why}", now)
    finish(s, run_cmd)
    notify("Self-improvement: change was slower, reverted", f"{detail}. Automatic deploys are stopped until you run: netmon selfimprove resume", "critical")


def measure_sample(run_cmd=run):
    units = re.findall(r'^TIMER_LIST="([^"]*)"', (APP_DIR / "scripts" / "units.sh").read_text(), re.M)[0].split()
    return extras.sample_performance(run_cmd, units=[u for u in ("netcheck", "sys_monitor", "alerts", "quality_score") if u in units])


def process_current(s, now, run_cmd=run, test_runner=None, health=health_checks):
    """Move the one change in flight forward by one step, and save."""
    try:
        _step(s, now, run_cmd, test_runner, health)
    finally:
        save_state(s)


def session_state(cur, run_cmd=run):
    """'busy', 'waiting', 'idle' (finished its turn), 'gone' (not listed any more) or None when `claude agents` cannot be read."""
    row = session_row(cur, run_cmd)
    return (row.get("status") or None) if isinstance(row, dict) else row


def session_row(cur, run_cmd=run):
    """The session's row from `claude agents` (a dict), 'gone' when it is not listed, None when the list cannot be read."""
    name = "selfimprove-" + cur["branch"].removeprefix(gate.BRANCH_PREFIX)
    r = run_cmd(["claude", "agents", "--json", "--cwd", cur["worktree"]], timeout=30)
    if r.returncode != 0:
        return None
    try:
        rows = json.loads(r.stdout or "[]")
    except ValueError:
        return None
    for row in rows if isinstance(rows, list) else []:
        if row.get("name") == name:
            return row
    return "gone"


def quiet_for(cur, now):
    """Seconds since the session's transcript last changed; None when the session id is unknown or no transcript is found."""
    sid = cur.get("session") or ""
    if not re.fullmatch(r"[0-9a-f]{6,}", sid):
        return None
    files = list((Path.home() / ".claude" / "projects").glob(f"*/{sid}*.jsonl"))
    return now - max(f.stat().st_mtime for f in files) if files else None


def is_blocked(row):
    """True when `claude agents` says the session is waiting on a permission prompt (nobody can answer it)."""
    return isinstance(row, dict) and "permission" in str(row.get("waitingFor") or "").lower()


def pending_tool(cur):
    """Best effort: what the session last tried to run (tool and input, scrubbed, short), read from its transcript."""
    sid = cur.get("session") or ""
    if not re.fullmatch(r"[0-9a-f]{6,}", sid):
        return "unknown"
    try:
        files = list((Path.home() / ".claude" / "projects").glob(f"*/{sid}*.jsonl"))
        if not files:
            return "unknown"
        last = ""
        for line in max(files, key=lambda f: f.stat().st_mtime).read_text(errors="replace").splitlines()[-200:]:
            if '"tool_use"' in line:
                for c in (json.loads(line).get("message") or {}).get("content") or []:
                    if isinstance(c, dict) and c.get("type") == "tool_use":
                        last = f"{c.get('name')} {json.dumps(c.get('input'))}"
        return scrub(last)[:200] or "unknown"
    except (OSError, ValueError, AttributeError, TypeError):
        return "unknown"


def read_verdict(cur):
    """The reason a session gave for changing nothing, or None when it wrote none."""
    try:
        text = (Path(cur["worktree"]) / VERDICT_FILE).read_text(errors="replace")
    except (OSError, KeyError, TypeError):
        return None
    return " ".join(text.split())[:600] or None


def end_without_pr(s, cur, outcome, why, now, run_cmd):
    """A session ended with no pull request. If it left a verdict it looked and found nothing to change; otherwise it just failed to finish."""
    attempt = s["attempts"][cur["finding"]["id"]]
    verdict = read_verdict(cur)
    if verdict:
        attempt.update(outcome="no fix needed", reason=verdict)
        note(s, "investigated", f"{cur['finding']['what']}: no change needed. {verdict}", now)
    else:
        attempt["outcome"] = outcome
        note(s, "gave up", why, now)
    finish(s, run_cmd)


def _step(s, now, run_cmd, test_runner, health):
    cur = s["current"]
    if not cur:
        return
    if cur.get("stage") == "measuring":
        measure_step(s, now, run_cmd)
        return
    try:
        pr = find_pr(cur["branch"], run_cmd)
    except Exception as e:
        note(s, "waiting", f"cannot read pull requests: {e}", now)
        return
    if not pr:
        row = session_row(cur, run_cmd) if now - cur["started"] > BLOCK_GRACE_S else None
        state = (row.get("status") or None) if isinstance(row, dict) else row
        if state in ("idle", "gone") and now - cur["started"] <= IDLE_GRACE_S:
            state = None
        if is_blocked(row):
            cur.setdefault("blocked_since", now)
        else:
            cur.pop("blocked_since", None)
        quiet = quiet_for(cur, now) if state in ("busy", "waiting") else None
        if state in ("idle", "gone"):
            end_without_pr(s, cur, "no pull request", f"the session for {cur['branch']} finished without opening a pull request", now, run_cmd)
        elif cur.get("blocked_since") is not None and now - cur["blocked_since"] > BLOCKED_S:
            what = pending_tool(cur)
            run_cmd(["claude", "stop", cur["session"]], timeout=60)
            end_without_pr(s, cur, "blocked", f"blocked on a permission prompt: {what} ({cur['branch']}); stopped it", now, run_cmd)
        elif quiet is not None and quiet > STALL_S:
            run_cmd(["claude", "stop", cur["session"]], timeout=60)
            end_without_pr(s, cur, "stalled", f"the session for {cur['branch']} was {state} but silent for {int(quiet // 60)} minutes; stopped it", now, run_cmd)
        elif now - cur["started"] > SESSION_TIMEOUT_H * 3600:
            end_without_pr(s, cur, "no pull request", f"no pull request from {cur['branch']} after {SESSION_TIMEOUT_H} hours", now, run_cmd)
        return
    cur["pr"] = pr["number"]
    outcome = s["attempts"][cur["finding"]["id"]]
    if pr["state"] in ("MERGED", "CLOSED"):
        if cur.get("stage") != "deploying":
            outcome["outcome"] = pr["state"].lower()
            note(s, "ended", f"PR #{pr['number']} was {pr['state'].lower()} (by you)", now)
        finish(s, run_cmd)
        return
    if cur.get("decided") == pr["headRefOid"]:
        return                                  # already judged this exact commit; waiting for a person
    if extras.feature_on(s, "review") and not review_step(s, pr, now, run_cmd):
        return                                  # the second session is still reading it (advice only; the wait is capped)
    facts = gather_facts(pr, run_cmd, test_runner)
    decision = gate.decide(facts)
    if decision.allowed and cur["finding"].get("tests_only") and decision.category != "tests_added":
        decision = gate.Decision(False, ["this was meant to be a tests-only change but it touches more than tests"])
    cur["decided"] = pr["headRefOid"]
    note(s, "gate", f"PR #{pr['number']}: {decision.text()}", now)
    if not decision.allowed:
        outcome["outcome"] = "needs review"
        gh_comment(pr["number"], f"Not deployed automatically; needs your review. Gate: {decision.text()}", run_cmd)
        save_state(s)
        return
    result, detail = auto_deploy(s, pr, pr["headRefOid"], now, run_cmd, health)
    outcome["outcome"] = result
    note(s, result, f"PR #{pr['number']}: {detail}", now)
    if result == "held":
        cur["stage"] = "working"
        cur["decided"] = None                   # try the gate again next time
        gh_comment(pr["number"], f"Passed the gate but not deployed yet: {detail}. Merge it yourself, or it will be retried.", run_cmd)
    elif result == "measuring":
        pass                                    # stays in flight until measure_step has judged it
    else:
        finish(s, run_cmd)
        if result == "failed":
            notify("Self-improvement: failed deploy, reverted", f"{detail}. Automatic deploys are stopped until you run: netmon selfimprove resume", "critical")
    save_state(s)


def review_step(s, pr, now, run_cmd=run):
    """Second, separate read-only session reviews the PR. Returns True when the gate may go on (verdict in, or waited long enough).
    The verdict is only written to the log and a comment; the gate never looks at it."""
    cur = s["current"]
    rev = cur.setdefault("review", {})
    if rev.get("sha") != pr["headRefOid"]:
        rev.clear()
        r = run_cmd(extras.review_command(pr["number"], pr["headRefName"]), cwd=cur.get("worktree"), timeout=60)
        rev.update(sha=pr["headRefOid"], started=now, verdict=None, ok=r.returncode == 0)
        note(s, "review", f"PR #{pr['number']}: second session {'started' if r.returncode == 0 else 'could not be started'}", now)
        return r.returncode != 0
    if rev.get("verdict"):
        return True
    c = run_cmd(["gh", "pr", "view", str(pr["number"]), "--json", "comments"], timeout=60)
    verdict = extras.review_verdict(c.stdout) if c.returncode == 0 else None
    if verdict:
        rev["verdict"] = verdict
        note(s, "review", f"PR #{pr['number']}: reviewer says {verdict} (advice only; the gate decides)", now)
        return True
    if now - rev["started"] > extras.REVIEW_WAIT_S:
        rev["verdict"] = "none"
        note(s, "review", f"PR #{pr['number']}: no verdict after {extras.REVIEW_WAIT_S // 60} min; going on to the gate", now)
        return True
    return False


def finish(s, run_cmd=run):
    cur, s["current"] = s["current"], None
    if cur and cur.get("worktree"):
        run_cmd(["git", "-C", str(APP_DIR), "worktree", "remove", "--force", cur["worktree"]], timeout=60)


# --- one tick ------------------------------------------------------------------------------------------------------------------
def tick(now=None, force=False, run_cmd=run, test_runner=None, health=health_checks, find=findings):
    """What the hourly timer runs. Returns a short text for the console."""
    now = now or time.time()
    s = load_state()
    bad = status_problem(s)
    if bad:
        return f"nothing to do: {bad}"
    try:
        if s["current"]:
            process_current(s, now, run_cmd, test_runner, health)
        if not s["current"]:
            hour = datetime.fromtimestamp(now).hour
            started_today = any(a.get("at", 0) >= datetime.combine(datetime.fromtimestamp(now).date(), datetime.min.time()).timestamp()
                                for a in s["attempts"].values())
            if force or (hour >= START_AFTER_HOUR and not started_today):
                item = pick(find(), s, now)
                if item:
                    start_session(s, item, now, run_cmd)
                else:
                    note(s, "idle", "no new problems to work on", now)
    except Exception as e:
        note(s, "error", f"{type(e).__name__}: {e}", now)
    try:
        periodic_extras(s, now, run_cmd)
    except Exception as e:
        note(s, "error", f"extras: {type(e).__name__}: {e}", now)
    s["enabled"] = load_state()["enabled"]          # an `off` typed while this ran must stick
    save_state(s)
    return "done"


def periodic_extras(s, now, run_cmd=run):
    """The loops that only write notes or proposals. None of them changes code, alert rules or reports."""
    done = s["extras_done"]
    if extras.feature_on(s, "measure"):
        units = ("netcheck", "sys_monitor", "alerts", "quality_score")
        if extras.record_performance(extras.sample_performance(run_cmd, units=units), now):
            log("performance sample noted", now)
    if extras.feature_on(s, "thresholds") and now - done.get("thresholds", 0) >= extras.THRESHOLD_EVERY_DAYS * 86400:
        done["thresholds"] = now
        import alerts
        import monitor_health
        from network_id import get_network_id
        nid = get_network_id()
        missed = any(r["count"] for r in monitor_health.missed_alerts(date.today())[-extras.MISSED_BLOCK_DAYS:])
        for p in extras.propose_thresholds(alerts.effective_rules(), alerts.influx_query, f"(network_id = '{nid}' OR network_id = '')", missed, now):
            note(s, "proposal", f"{p['id']}: {p['text']}", now)
    if extras.feature_on(s, "diagnosis"):
        diagnose_new_outages(s, now)


def diagnose_new_outages(s, now):
    import blipmon
    import outage_diag
    import router_analysis
    import router_log
    log_rows = outage_diag.load_log()
    seen = set(s["extras_done"].setdefault("outages", []))
    blips = outage_diag.near(blipmon.load_blips())
    signs = {}
    for e in log_rows[-200:]:
        try:
            start = datetime.fromisoformat(e["start"].replace("Z", "+00:00")).timestamp()
            end = datetime.fromisoformat(e["end"].replace("Z", "+00:00")).timestamp()
        except (KeyError, ValueError):
            continue
        kinds, leaves = extras.router_window(router_log.LOG_DIR, start - extras.DIAG_WINDOW_BEFORE_S, end + extras.DIAG_WINDOW_AFTER_S, router_analysis.parse)
        signs[e["start"]] = extras.outage_signs(e, kinds, outage_diag.offline(e, blips(e)), leaves)
    for p in extras.propose_diagnosis(log_rows[-200:], signs, now):
        note(s, "proposal", f"{p['id']}: {p['text']}", now)
    s["extras_done"]["outages"] = sorted(seen | {e["start"] for e in log_rows[-200:]})[-300:]


# --- digest text, CLI ------------------------------------------------------------------------------------------------------------
def summary_text(now=None):
    """Plain lines for the daily digest: what the loop opened and deployed in the last 24 hours. Empty when it is off and idle."""
    now = now or time.time()
    s = load_state()
    recent = [h for h in s["history"] if h["at"] >= now - 86400]
    lines = [f"- {datetime.fromtimestamp(h['at']).strftime('%H:%M')} {h['event']}: {h['detail']}" for h in recent
             if h["event"] in ("started", "gate", "deployed", "failed", "held", "merged", "gave up", "investigated", "ended", "error", "measured", "review", "proposal")]
    if not s["enabled"] and not lines and not any(p["status"] == "pending" for p in extras.proposals()):
        return ""
    pending = [p for p in extras.proposals() if p["status"] == "pending"]
    if pending:
        lines.append(f"- {len(pending)} proposal(s) waiting for you: netmon selfimprove proposals")
    head = "Self-improvement" + ("" if s["enabled"] else " (switched off)")
    if s["halted"]:
        head += f"; STOPPED after a failed deploy ({s['halted']['reason']})"
    return head + ":\n" + ("\n".join(lines) if lines else "- nothing opened or deployed in the last 24 hours")


def cmd_status(s):
    print(f"switched on:        {'yes' if s['enabled'] else 'no'}")
    print(f"kill switch file:   {'PRESENT (' + str(STOP_FILE) + ')' if STOP_FILE.exists() else 'absent'}")
    print(f"automatic deploys:  {deploy_problem(s) or 'allowed'}  ({len(deploys_today(s, time.time()))}/{MAX_DEPLOYS_PER_DAY} today)")
    cur = s["current"]
    print("in flight:          " + (f"{cur['finding']['what']} -> {cur['branch']} ({cur['stage']}, PR {cur['pr'] or 'not yet'})" if cur else "nothing"))
    print("extra loops:        " + (", ".join(f"{n} {'ON' if extras.feature_on(s, n) else 'off'}" for n in extras.FEATURES)))
    print(f"proposals waiting:  {sum(1 for p in extras.proposals() if p['status'] == 'pending')}")
    print(f"log:                {LOG_FILE}")
    for h in s["history"][-5:]:
        print(f"  {datetime.fromtimestamp(h['at']):%m-%d %H:%M} {h['event']}: {h['detail']}")


def main(argv=None):
    config.setup_logging("selfimprove")
    args = (argv if argv is not None else sys.argv[1:]) or ["status"]
    cmd, s = args[0], load_state()
    if cmd == "on":
        s.update(enabled=True, fingerprint=gate.fingerprint(APP_DIR))
        note(s, "switched on", f"gate fingerprint {s['fingerprint'][:12]}")
        save_state(s)
        print("Self-improvement is ON. The hourly timer will start one fix per day; the gate decides what may deploy.")
        print(f"Stop it at once with: netmon selfimprove off   (or: touch {STOP_FILE})")
    elif cmd == "fingerprint-ok":
        # Exit 0 if self-improve is on, not halted, and the recorded fingerprint matches the code on disk right now.
        sys.exit(0 if s["enabled"] and not s["halted"] and s["fingerprint"] == gate.fingerprint(APP_DIR) else 1)
    elif cmd == "rerecord":
        # Called by `netmon update` after a person deployed a change to the gate or loop files; refuses unless it is on and not halted.
        if not s["enabled"] or s["halted"]:
            sys.exit(1)
        s["fingerprint"] = gate.fingerprint(APP_DIR)
        note(s, "fingerprint re-recorded", f"after a person's update; gate fingerprint {s['fingerprint'][:12]}")
        save_state(s)
    elif cmd == "off":
        s["enabled"] = False
        note(s, "switched off", "by you")
        save_state(s)
        print("Self-improvement is OFF. A fix already in flight stays open as a pull request; nothing more is merged.")
    elif cmd == "resume":
        s["halted"] = None
        note(s, "resumed", "automatic deploys re-allowed by you")
        save_state(s)
        print("Automatic deploys re-allowed.")
    elif cmd == "status":
        cmd_status(s)
    elif cmd == "feature":
        if len(args) != 3 or args[1] not in extras.FEATURES or args[2] not in ("on", "off"):
            print(f"usage: netmon selfimprove feature {'|'.join(extras.FEATURES)} on|off")
            return 2
        s["features"][args[1]] = args[2] == "on"
        note(s, "feature", f"{args[1]} {args[2]} (by you)")
        save_state(s)
        print(f"{args[1]}: {args[2]}. The loop itself must also be on: netmon selfimprove on")
    elif cmd == "proposals":
        items = extras.proposals()
        for p in items[-20:]:
            print(f"{p['id']} [{p['status']}] {p['kind']}: {p['text']}")
        if not items:
            print("(none)")
    elif cmd in ("approve", "reject"):
        try:
            p = extras.decide_proposal(args[1] if len(args) > 1 else "", cmd == "approve")
        except KeyError as e:
            print(e.args[0])
            return 1
        note(s, f"proposal {cmd}d", f"{p['id']} by you")
        save_state(s)
        print(f"{p['id']} {p['status']}." + (" Alert limit changed; its effect is scored by the missed/false alert measures." if cmd == "approve" and p["kind"] == "threshold"
              else " Recorded only: no report or evidence uses this wording until you wire it in." if cmd == "approve" else ""))
    elif cmd == "log":
        print(LOG_FILE.read_text()[-4000:] if LOG_FILE.exists() else "(empty)")
    elif cmd == "run-now":
        if status_problem(s):
            print(f"Not run: {status_problem(s)}. Switch it on first: netmon selfimprove on")
            return 1
        print(tick(force=True))
        cmd_status(load_state())
    elif cmd == "tick":
        print(tick())
    else:
        print("usage: netmon selfimprove on|off|status|run-now|log|resume|feature NAME on|off|proposals|approve ID|reject ID   (the timer runs: tick)")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
