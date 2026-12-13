#!/usr/bin/env python3
"""Tell the owner when GitHub's automatic tests fail on the main branch, and again when they pass after a failure.

Off unless netmon.conf has CI_WATCH=on. Uses the `gh` command (signed in as this user) to read the latest finished run for the
branch this folder is on, and sends through the alert channels (phone and/or email). Each run is reported at most once.
State in data/ci_watch.json: {"run": id, "failing": bool}.
"""
import json
import logging
import os
import subprocess

import config

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def enabled():
    return str(config.get("CI_WATCH", "off")).strip().lower() in ("on", "1", "yes", "true")


def _file():
    return config.DATA_DIR / "ci_watch.json"


def _load():
    try:
        with open(_file()) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save(state):
    tmp = f"{_file()}.tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, _file())


def _git(*args):
    return subprocess.run(["git", "-C", APP_DIR, *args], capture_output=True, text=True, timeout=30).stdout.strip()


def latest_run():
    """The newest finished run on this folder's branch: {"databaseId", "conclusion", "displayTitle", "url", "headSha"}, or None."""
    branch = _git("symbolic-ref", "--short", "-q", "HEAD") or "master"
    out = subprocess.run(["gh", "run", "list", "--branch", branch, "--limit", "10", "--json",
                          "databaseId,status,conclusion,displayTitle,url,headSha,event"],
                         capture_output=True, text=True, timeout=60, cwd=APP_DIR)
    if out.returncode:
        raise RuntimeError(out.stderr.strip() or "gh run list failed")
    runs = [r for r in json.loads(out.stdout or "[]") if r.get("status") == "completed" and r.get("event") == "push"]
    return runs[0] if runs else None


def decide(run, state):
    """(new state, (title, text) or None). Reports a failure once per run, and the first pass after a failure."""
    if not run or run["databaseId"] == state.get("run"):
        return state, None
    failed = run["conclusion"] not in ("success", "skipped", "neutral")
    new = {"run": run["databaseId"], "failing": failed}
    if failed:
        return new, ("Tests failed on GitHub", f"The automatic tests {run['conclusion']} for \"{run['displayTitle']}\" "
                                               f"({run['headSha'][:7]}). The live Pi is not affected until it is updated. {run['url']}")
    if state.get("failing"):
        return new, ("Tests pass again on GitHub", f"The automatic tests pass again for \"{run['displayTitle']}\" ({run['headSha'][:7]}).")
    return new, None


def main():
    if not enabled():
        return
    state = _load()
    try:
        run = latest_run()
    except Exception as e:                       # no network, gh missing or signed out: try again next hour
        logging.warning("ci watch: %s", e)
        return
    state, message = decide(run, state)
    if message:
        import alerts
        for channel, error in alerts.deliver(*message, "warning" if message[0].startswith("Tests failed") else "info"):
            if error:
                logging.warning("ci watch: %s alert failed: %s", channel, error)
    _save(state)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
