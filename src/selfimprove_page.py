"""Backend of the Self-improve page: status, pull requests, and a fixed list of `netmon` actions.

Everything here sits behind the API's login (require_auth is passed in by monitor_api, so nothing is anonymous).

The action endpoint is deliberately tiny: the caller sends only the NAME of an action. The name is looked up in ACTIONS, which maps
it to a fixed argument list; nothing the caller sends is ever put into a command, an environment variable or a path. Anything that
is not in the table is a 400. Actions that change something need {"confirm": true} as well. Only one action runs at a time.
"""
import json
import logging
import os
import re
import subprocess
import threading
import time
from datetime import datetime

from flask import jsonify, request

import config
import selfimprove as si
import selfimprove_extras as extras
import selfimprove_gate as gate

NETMON = str(config.APP_DIR / "bin" / "netmon")
UPDATE_UNIT = "netmon-web-update"                          # the one transient systemd unit an update runs in
UPDATE_LOG = config.DATA_DIR / "web_update.log"
LOG_LINES = 30
OUTPUT_TAIL = 4000
PR_LIMIT = 40
PR_CACHE_S = 60
PR_FAIL_CACHE_S = 15
PR_FIELDS = "number,title,state,isDraft,headRefName,createdAt,mergedAt,closedAt,url"

# name -> what to run. Fixed argument lists only; "confirm" actions change something and need {"confirm": true}.
# "detach" runs in its own systemd unit and returns at once (an update restarts this very API, so it cannot be waited for).
ACTIONS = {
    "status":              {"argv": ["status"], "timeout": 30, "label": "Service status", "help": "What is running and when each check runs next."},
    "doctor":              {"argv": ["doctor"], "timeout": 120, "label": "Doctor", "help": "Test every moving part and say what is wrong."},
    "config-check":        {"argv": ["config-check"], "timeout": 30, "label": "Check settings", "help": "Validate netmon.conf."},
    "router-log":          {"argv": ["router-log"], "timeout": 30, "label": "Router log", "help": "The newest lines the router has sent."},
    "selfimprove status":  {"argv": ["selfimprove", "status"], "timeout": 30, "label": "Self-improve status", "help": "The same text as the command line."},
    "selfimprove log":     {"argv": ["selfimprove", "log"], "timeout": 30, "label": "Self-improve log", "help": "The end of the self-improve log."},
    "selfimprove proposals": {"argv": ["selfimprove", "proposals"], "timeout": 30, "label": "Proposals", "help": "Changes waiting for your yes or no."},
    "update check":        {"argv": ["update", "--check"], "timeout": 120, "label": "Check for update", "help": "Show what an update would bring. Changes nothing."},
    "selfimprove on":      {"argv": ["selfimprove", "on"], "timeout": 30, "confirm": True, "label": "Switch on",
                            "help": "Turn self-improve on and record the gate it was checked against."},
    "selfimprove off":     {"argv": ["selfimprove", "off"], "timeout": 30, "confirm": True, "label": "Switch off",
                            "help": "Turn self-improve off. A pull request already open stays open."},
    "selfimprove resume":  {"argv": ["selfimprove", "resume"], "timeout": 30, "confirm": True, "label": "Resume deploys",
                            "help": "Allow automatic deploys again after a failed one."},
    "backup":              {"argv": ["backup"], "timeout": 300, "confirm": True, "label": "Back up now", "help": "Back up the database and settings."},
    "update":              {"argv": ["update"], "timeout": None, "confirm": True, "detach": True, "label": "Update",
                            "help": "Test, apply and verify the newest version; rolls back if unhealthy. Restarts the API."},
}

_lock = threading.Lock()                                   # one action at a time
_pr_cache = {"at": 0.0, "ttl": 0, "data": None}
_pr_lock = threading.Lock()
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


# --- status --------------------------------------------------------------------------------------------------------------------
def tail_lines(path, n=LOG_LINES, max_bytes=32768):
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read()
    except OSError:
        return []
    return data.decode("utf-8", "replace").splitlines()[-n:]


def update_state():
    """Whether a web-started update is running, and the end of its output (an update restarts the API, so the page reads it from here)."""
    try:
        r = subprocess.run(["systemctl", "--user", "is-active", UPDATE_UNIT], capture_output=True, text=True, timeout=5)
        running = r.stdout.strip() in ("active", "activating")
    except (OSError, subprocess.TimeoutExpired):
        running = False
    return {"running": running, "log": [_ANSI.sub("", l) for l in tail_lines(UPDATE_LOG, 20)]}


def recent_attempts(s, limit=12):
    """What the loop worked on lately and how each ended, newest first, including runs that looked and found nothing to change."""
    out = []
    for fid, a in s["attempts"].items():
        out.append({"id": fid, "at": a.get("at"), "outcome": a.get("outcome") or "", "kind": a.get("kind") or "",
                    "what": a.get("what") or fid, "reason": a.get("reason") or ""})
    out.sort(key=lambda a: a["at"] or 0, reverse=True)
    return out[:limit]


def build_status(now=None):
    """The `netmon selfimprove status` facts as data."""
    now = now or time.time()
    s = si.load_state()
    try:
        gate_changed = bool(s["enabled"] and s["fingerprint"] != gate.fingerprint(si.APP_DIR))
    except OSError:
        gate_changed = True
    cur = s["current"]
    return {
        "enabled": bool(s["enabled"]),
        "kill_switch": si.STOP_FILE.exists(),
        "halted": s["halted"],
        "auto_deploy_allowed": si.deploy_problem(s) is None,
        "auto_deploy_problem": si.deploy_problem(s),
        "deploys_today": len(si.deploys_today(s, now)),
        "deploys_max": si.MAX_DEPLOYS_PER_DAY,
        "gate_changed": gate_changed,
        "in_flight": None if not cur else {"what": cur["finding"]["what"], "branch": cur["branch"], "stage": cur["stage"], "pr": cur["pr"]},
        "features": {n: bool(extras.feature_on(s, n)) for n in extras.FEATURES},
        "proposals_waiting": sum(1 for p in extras.proposals() if p["status"] == "pending"),
        "attempts": recent_attempts(s),
        "history": [{"at": h["at"], "event": h["event"], "detail": h["detail"]} for h in s["history"][-5:]],
        "log": tail_lines(si.LOG_FILE),
        "update": update_state(),
        "actions": [{"name": n, "label": a["label"], "help": a["help"], "confirm": bool(a.get("confirm"))} for n, a in ACTIONS.items()],
        "time": now,
    }


# --- pull requests ---------------------------------------------------------------------------------------------------------------
def group_prs(rows):
    """Split `gh pr list` rows: self-improve branches into waiting / merged / closed, everything else into other."""
    out = {"waiting": [], "merged": [], "closed": [], "other": []}
    for r in rows:
        branch = str(r.get("headRefName") or "")
        state = str(r.get("state") or "").upper()
        pr = {"number": r.get("number"), "title": r.get("title") or "", "state": state, "draft": bool(r.get("isDraft")), "branch": branch,
              "created": r.get("createdAt"), "merged": r.get("mergedAt"), "closed": r.get("closedAt"), "url": r.get("url") or "",
              "selfimprove": branch.startswith(gate.BRANCH_PREFIX)}
        if not pr["selfimprove"]:
            out["other"].append(pr)
        elif state == "OPEN":
            out["waiting"].append(pr)
        elif state == "MERGED":
            out["merged"].append(pr)
        else:
            out["closed"].append(pr)
    return out


def _fetch_prs():
    r = si.run(["gh", "pr", "list", "--state", "all", "--limit", str(PR_LIMIT), "--json", PR_FIELDS], timeout=30)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout or "gh failed").strip()[-200:])
    rows = json.loads(r.stdout or "[]")
    if not isinstance(rows, list):
        raise ValueError("unexpected gh output")
    return rows


def pr_data(now=None, fetch=None):
    """Grouped pull requests, cached for a minute. If GitHub cannot be reached the last good answer is returned (marked stale), or an empty one with the reason."""
    now = now or time.time()
    fetch = fetch or _fetch_prs
    with _pr_lock:
        c = _pr_cache
        if c["data"] is not None and now - c["at"] < c["ttl"]:
            return c["data"]
        try:
            data = {"ok": True, "stale": False, "error": None, "fetched": now, **group_prs(fetch())}
            c.update(at=now, ttl=PR_CACHE_S, data=data)
        except Exception as e:                              # gh missing, signed out, offline, bad JSON: the page still loads
            old = c["data"]
            data = {**old, "ok": False, "stale": True, "error": str(e)[:200]} if old and old.get("fetched") else \
                   {"ok": False, "stale": False, "error": str(e)[:200], "fetched": None, "waiting": [], "merged": [], "closed": [], "other": []}
            c.update(at=now, ttl=PR_FAIL_CACHE_S, data=data)
        return data


# --- actions -------------------------------------------------------------------------------------------------------------------
def _env():
    """A fixed, minimal environment: nothing from the request, nothing secret from ours."""
    return {k: os.environ[k] for k in ("PATH", "HOME", "USER", "LANG", "XDG_RUNTIME_DIR", "NETMON_CONF", "NETMON_DATA_DIR") if k in os.environ}


def _tail(text):
    text = _ANSI.sub("", text or "").strip()
    return text[-OUTPUT_TAIL:]


def _who():
    auth = request.authorization
    return f"{auth.username if auth and auth.username else 'trusted-network'}@{request.remote_addr}"


def run_action(name):
    """Run one allowlisted action. Returns (http_status, body)."""
    spec = ACTIONS[name]
    argv = [NETMON, *spec["argv"]]
    if spec.get("detach"):
        # Own transient unit (not a child of this API, which the update restarts). The fixed unit name stops a second one starting.
        UPDATE_LOG.parent.mkdir(parents=True, exist_ok=True)
        argv = ["systemd-run", "--user", "--collect", f"--unit={UPDATE_UNIT}", f"--property=StandardOutput=file:{UPDATE_LOG}",
                f"--property=StandardError=file:{UPDATE_LOG}", "--", *argv]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=spec["timeout"] or 30, stdin=subprocess.DEVNULL,
                           cwd=str(config.APP_DIR), env=_env())
        code, out = r.returncode, (r.stdout or "") + (r.stderr or "")
    except subprocess.TimeoutExpired as e:
        partial = e.stdout.decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        code, out = 124, f"Timed out after {spec['timeout']} s.\n{partial}"
    except OSError as e:
        code, out = 127, f"Could not start: {e}"
    if spec.get("detach"):
        out = ("Update started in the background. The page shows its progress below; the API restarts when it is applied."
               if code == 0 else f"Could not start the update (is one already running?): {out}")
    return 200, {"ok": code == 0, "action": name, "exit": code, "output": _tail(out), "ran": " ".join(["netmon", *spec["argv"]])}


def status_route():
    return jsonify(build_status())


def prs_route():
    return jsonify(pr_data())


def action_route():
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or set(body) - {"action", "confirm"}:
        return jsonify({"error": "Send JSON with only 'action' (and 'confirm')."}), 400
    name, confirm = body.get("action"), body.get("confirm", False)
    if not isinstance(name, str) or name not in ACTIONS or not isinstance(confirm, bool):
        logging.warning("netmon action refused (not allowed) by %s: %r", _who(), str(name)[:60])
        return jsonify({"error": "That action is not allowed."}), 400
    if ACTIONS[name].get("confirm") and confirm is not True:
        return jsonify({"error": "This action changes something. Send confirm: true.", "needs_confirm": True}), 400
    if not _lock.acquire(blocking=False):
        return jsonify({"error": "Another action is still running. Try again in a moment."}), 409
    try:
        logging.warning("netmon action START %r by %s at %s", name, _who(), datetime.now().isoformat(timespec="seconds"))
        status, result = run_action(name)
        logging.warning("netmon action END %r exit=%s", name, result["exit"])
        return jsonify(result), status
    finally:
        _lock.release()


def register(app, require_auth):
    """Attach the three routes to the API, every one of them behind the login."""
    app.add_url_rule("/selfimprove/status", "selfimprove_status", require_auth(status_route), methods=["GET"])
    app.add_url_rule("/selfimprove/prs", "selfimprove_prs", require_auth(prs_route), methods=["GET"])
    app.add_url_rule("/netmon/action", "netmon_action", require_auth(action_route), methods=["POST"])
