"""The loop around the gate, with fake git/gh/systemd/claude. Nothing is deployed, mailed or started."""
import os
import json
import subprocess
import time
from datetime import date

import pytest

import selfimprove as si
import selfimprove_gate as g


REAL_PREFLIGHT = si.preflight


class Fake:
    """Records every command; answers from a table keyed by a prefix of the command."""
    def __init__(self, answers=None):
        self.calls, self.cwds, self.answers = [], [], answers or {}

    def __call__(self, cmd, cwd=None, timeout=120, check=False):
        self.calls.append([str(c) for c in cmd])
        self.cwds.append(cwd)
        text = " ".join(map(str, cmd))
        for key, val in self.answers.items():
            if key in text:
                code, out = val(text) if callable(val) else val
                return subprocess.CompletedProcess(cmd, code, out, "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def ran(self, needle):
        return [c for c in self.calls if needle in " ".join(c)]


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    for name in ("STATE_FILE", "LOG_FILE", "STOP_FILE"):
        monkeypatch.setattr(si, name, tmp_path / name.lower())
    sent = []
    monkeypatch.setattr(si, "notify", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(si, "APP_DIR", tmp_path / "app")
    (tmp_path / "app" / "src").mkdir(parents=True)
    for n in ("selfimprove_gate.py", "selfimprove.py"):
        (tmp_path / "app" / "src" / n).write_text("x")
    si.sent = sent
    return tmp_path


def on(extra=None):
    s = si.load_state()
    s.update(enabled=True, fingerprint=g.fingerprint(si.APP_DIR), **(extra or {}))
    si.save_state(s)
    return s


FINDING = {"id": "selfcheck:data_gaps", "kind": "failed check", "what": "data_gaps", "weight": 3}
PR = {"number": 7, "state": "OPEN", "isDraft": False, "headRefOid": "a" * 40, "headRefName": "selfimprove/x", "baseRefName": "master",
      "isCrossRepository": False, "url": "u"}


def start_current(branch="selfimprove/x"):
    s = si.load_state()
    s["current"] = {"finding": FINDING, "branch": branch, "worktree": "/w", "session": "s", "started": time.time(), "pr": None, "stage": "working"}
    s["attempts"][FINDING["id"]] = {"at": time.time(), "outcome": "started"}
    si.save_state(s)


def facts_ok(*a, **k):
    return g.Facts("selfimprove/x", "master", [g.FileChange("web/a.html", 2, 1, added_lines=["hi"])], True, frozenset())


def facts_bad(*a, **k):
    return g.Facts("selfimprove/x", "master", [g.FileChange("src/alerts.py", 2, 1)], True, frozenset())


def happy_runner(**over):
    ans = {"gh pr list": (0, json.dumps([PR])), "rev-parse HEAD": (0, "prev0000"), "rev-parse origin": (0, "prev0000"),
           "symbolic-ref": (0, "master"), "status --porcelain": (0, "")}
    ans.update(over)
    return Fake(ans)


# --- switch, kill switch, limits ---------------------------------------------------------------------------------------------
def test_off_by_default_and_tick_does_nothing():
    f = Fake()
    assert si.load_state()["enabled"] is False
    assert "switched off" in si.tick(run_cmd=f, find=lambda: [FINDING])
    assert f.calls == []


def test_kill_switch_stops_everything(isolated):
    on()
    si.STOP_FILE.write_text("")
    f = Fake()
    assert "kill switch" in si.tick(run_cmd=f, find=lambda: [FINDING])
    assert f.calls == []


def test_on_off_commands_and_fingerprint():
    assert si.main(["on"]) == 0
    s = si.load_state()
    assert s["enabled"] and s["fingerprint"] == g.fingerprint(si.APP_DIR)
    si.main(["off"])
    assert not si.load_state()["enabled"]


def test_changed_gate_stops_automatic_deploys_until_switched_on_again():
    s = on()
    assert si.deploy_problem(s) is None
    (si.APP_DIR / "src" / "selfimprove_gate.py").write_text("edited")
    assert "changed since it was switched on" in si.deploy_problem(si.load_state())


def _exit_code(args):
    try:
        si.main(args)
    except SystemExit as e:
        return e.code
    return 0


def test_rerecord_after_a_persons_update_only_when_on_and_healthy():
    assert _exit_code(["fingerprint-ok"]) == 1  # off
    assert _exit_code(["rerecord"]) == 1
    on()
    assert _exit_code(["fingerprint-ok"]) == 0
    (si.APP_DIR / "src" / "selfimprove_gate.py").write_text("edited")
    assert _exit_code(["fingerprint-ok"]) == 1  # changed outside an update: stays blocked
    assert si.deploy_problem(si.load_state())
    assert _exit_code(["rerecord"]) == 0
    assert si.deploy_problem(si.load_state()) is None
    s = si.load_state()
    s["halted"] = {"reason": "x"}
    si.save_state(s)
    assert _exit_code(["rerecord"]) == 1


def test_run_now_refuses_when_off(capsys):
    assert si.main(["run-now"]) == 1


# --- starting a session ------------------------------------------------------------------------------------------------------
def test_tick_starts_one_session_in_a_fresh_worktree():
    on()
    f = Fake({"claude --bg": (0, "abc123")})
    si.tick(now=time.mktime((2026, 12, 6, 9, 0, 0, 0, 0, -1)), run_cmd=f, find=lambda: [FINDING])
    s = si.load_state()
    assert s["current"]["branch"].startswith("selfimprove/")
    assert f.ran("worktree add") and f.ran("claude --bg")
    cmd = f.ran("claude --bg")[0]
    assert "Bash(gh pr merge*)" in " ".join(cmd) and "--disallowedTools" in cmd
    allow, deny = cmd[cmd.index("--allowedTools") + 1].split(","), cmd[cmd.index("--disallowedTools") + 1].split(",")
    assert "Bash(journalctl*)" in allow and "Bash(journalctl*--vacuum*)" in deny  # logs readable, log deletion denied
    assert not any("checkout" in " ".join(c) for c in f.calls)


def test_session_prompt_follows_double_dash_and_uses_the_one_trusted_worktree():
    """--disallowedTools takes many values and swallowed the prompt; a new worktree path is never trusted, so every run reuses one path."""
    on()
    f = Fake({"claude --bg": (0, "abc123")})
    si.tick(now=time.mktime((2026, 12, 6, 9, 0, 0, 0, 0, -1)), run_cmd=f, find=lambda: [FINDING])
    i = next(n for n, c in enumerate(f.calls) if c[:2] == ["claude", "--bg"])
    cmd = f.calls[i]
    assert cmd[-2] == "--" and cmd[-1].startswith("You are fixing ONE problem")
    wt = si.load_state()["current"]["worktree"]
    assert wt.endswith("/" + si.WORK_NAME) and f.cwds[i] == wt
    assert f.ran("worktree remove") and f.ran("worktree prune")


def test_no_new_session_before_the_digest_hour_or_twice_a_day():
    on()
    f = Fake({"claude --bg": (0, "id")})
    si.tick(now=time.mktime((2026, 12, 6, 6, 0, 0, 0, 0, -1)), run_cmd=f, find=lambda: [FINDING])
    assert not f.ran("claude --bg")
    s = si.load_state()
    s["attempts"]["old"] = {"at": time.mktime((2026, 12, 6, 8, 30, 0, 0, 0, -1)), "outcome": "x"}
    si.save_state(s)
    si.tick(now=time.mktime((2026, 12, 6, 12, 0, 0, 0, 0, -1)), run_cmd=f, find=lambda: [FINDING])
    assert not f.ran("claude --bg")


def test_pick_skips_recently_tried_findings():
    s = si.load_state()
    s["attempts"][FINDING["id"]] = {"at": 10_000_000, "outcome": "merged"}
    other = dict(FINDING, id="x")
    assert si.pick([FINDING, other], s, 10_000_000 + 86400) == other
    assert si.pick([FINDING], s, 10_000_000 + 15 * 86400) == FINDING


def test_findings_use_ids_not_log_text(monkeypatch):
    import selfcheck, review_digest, monitor_health
    monkeypatch.setattr(selfcheck, "load_result", lambda: {"problems": [{"id": "data_gaps", "text": "SECRET text"}]})
    monkeypatch.setattr(review_digest, "errors", lambda today: [{"job": "j", "file": "a.py", "line": 3, "type": "KeyError", "count": 9, "days": 4}])
    monkeypatch.setattr(monitor_health, "missed_alerts", lambda today: [{"date": "2026-12-05", "count": 2}])
    out = si.findings(run_cmd=Fake(), run_tests=lambda *a: True)
    kinds = {f["kind"] for f in out}
    assert {"failed check", "repeating error", "missed alert"} <= kinds
    assert "SECRET" not in json.dumps(out)


# --- gate decides; refused change is left for a person ------------------------------------------------------------------------
def test_refused_change_is_not_merged_or_deployed():
    on()
    start_current()
    f = happy_runner()
    s = si.load_state()
    orig = si.gather_facts
    si.gather_facts = facts_bad
    try:
        si.process_current(s, time.time(), f)
    finally:
        si.gather_facts = orig
    assert not f.ran("pr merge") and not f.ran("netmon update") and not f.ran("backup.sh")
    assert f.ran("pr comment")
    assert si.load_state()["attempts"][FINDING["id"]]["outcome"] == "needs review"


def run_allowed(monkeypatch, f, health, now=None, extra_state=None):
    on(extra_state)
    start_current()
    monkeypatch.setattr(si, "gather_facts", facts_ok)
    monkeypatch.setattr(si, "preflight", lambda rc=si.run: None)
    s = si.load_state()
    si.process_current(s, now or time.time(), f, None, health)
    return si.load_state()


def test_allowed_change_is_backed_up_merged_pinned_to_its_commit_and_updated(monkeypatch):
    f = happy_runner()
    heads = iter(["prev0000", "new1111"])
    monkeypatch.setattr(si, "live_head", lambda rc=si.run: next(heads))
    s = run_allowed(monkeypatch, f, lambda rc: (True, ""))
    order = [" ".join(c) for c in f.calls]
    iback, imerge, iupd = (next(i for i, c in enumerate(order) if k in c) for k in ("backup.sh", "pr merge", "bin/netmon update"))
    assert iback < imerge < iupd
    assert f"--match-head-commit {'a' * 40}" in order[imerge]
    assert s["attempts"][FINDING["id"]]["outcome"] == "deployed" and len(s["deploys"]) == 1 and s["halted"] is None


def test_failed_health_check_reverts_labels_stops_and_alerts(monkeypatch):
    f = happy_runner()
    heads = iter(["prev0000", "new1111", "new1111"])
    monkeypatch.setattr(si, "live_head", lambda rc=si.run: next(heads))
    monkeypatch.setattr(si, "open_revert_pr", lambda *a, **k: ("https://x/pr/9", "opened and merged"))
    s = run_allowed(monkeypatch, f, lambda rc: (False, "the API does not answer"))
    assert f.ran("reset -q --hard prev0000") and f.ran("install.sh --no-system")
    assert f.ran("--add-label failed deploy")
    assert s["halted"] and "API" in s["halted"]["reason"]
    assert s["attempts"][FINDING["id"]]["outcome"] == "failed"
    assert si.sent and si.sent[0][2] == "critical"
    assert "stopped after a failed deploy" in si.deploy_problem(s)


def test_revert_refuses_to_reset_if_live_moved_on(monkeypatch):
    f = Fake()
    monkeypatch.setattr(si, "live_head", lambda rc=si.run: "someone-else")
    ok, why = si.revert("prev", "deployed", f)
    assert not ok and not f.ran("reset")


def test_update_that_changes_nothing_counts_as_failure(monkeypatch):
    f = happy_runner(**{"bin/netmon update": (1, "")})
    monkeypatch.setattr(si, "live_head", lambda rc=si.run: "prev0000")
    monkeypatch.setattr(si, "open_revert_pr", lambda *a, **k: (None, "none"))
    s = run_allowed(monkeypatch, f, lambda rc: (True, ""))
    assert s["halted"] and s["attempts"][FINDING["id"]]["outcome"] == "failed"


def test_no_deploy_after_halt_or_when_two_already_deployed_today(monkeypatch):
    f = happy_runner()
    s = run_allowed(monkeypatch, f, lambda rc: (True, ""), extra_state={"halted": {"reason": "x", "at": 1}})
    assert not f.ran("pr merge") and s["attempts"][FINDING["id"]]["outcome"] == "held"
    f2 = happy_runner()
    s = run_allowed(monkeypatch, f2, lambda rc: (True, ""), extra_state={"deploys": [time.time() - 10, time.time() - 5]})
    assert not f2.ran("pr merge")


def test_no_deploy_when_backup_fails_or_live_folder_not_clean(monkeypatch):
    f = happy_runner(**{"backup.sh": (1, "")})
    run_allowed(monkeypatch, f, lambda rc: (True, ""))
    assert not f.ran("pr merge") and not f.ran("bin/netmon update")
    f2 = happy_runner(**{"status --porcelain": (0, " M x")})
    assert "uncommitted" in REAL_PREFLIGHT(f2)
    assert "not level" in REAL_PREFLIGHT(happy_runner(**{"rev-parse origin": (0, "other")}))
    assert "not master" in REAL_PREFLIGHT(happy_runner(**{"symbolic-ref": (0, "feature")}))
    assert REAL_PREFLIGHT(happy_runner()) is None


def test_kill_switch_between_gate_and_merge_holds(monkeypatch):
    f = happy_runner()
    on(); start_current()
    monkeypatch.setattr(si, "gather_facts", facts_ok)
    monkeypatch.setattr(si, "preflight", lambda rc=si.run: None)
    orig_save = si.save_state

    def save_and_stop(s):
        orig_save(s)
        if s["current"] and s["current"].get("stage") == "deploying":
            si.STOP_FILE.write_text("")
    monkeypatch.setattr(si, "save_state", save_and_stop)
    si.process_current(si.load_state(), time.time(), f, None, lambda rc: (True, ""))
    assert not f.ran("pr merge")


def test_the_loop_has_no_way_to_merge_except_through_auto_deploy():
    import inspect
    src = inspect.getsource(si)
    assert src.count('"pr", "merge"') == 2          # the gated merge and the identical-tree revert merge only
    assert "git\", \"-C\", str(APP_DIR), \"checkout" not in src


def test_a_pr_closed_by_the_user_ends_the_flight():
    on(); start_current()
    f = Fake({"gh pr list": (0, json.dumps([dict(PR, state="CLOSED")]))})
    si.process_current(si.load_state(), time.time(), f)
    assert si.load_state()["current"] is None


def test_session_with_no_pr_is_abandoned_after_the_timeout():
    on(); start_current()
    s = si.load_state(); s["current"]["started"] = time.time() - 5 * 3600; si.save_state(s)
    si.process_current(si.load_state(), time.time(), Fake({"gh pr list": (0, "[]")}))
    assert si.load_state()["current"] is None


# --- health checks -------------------------------------------------------------------------------------------------------------
def test_health_checks_each_part(monkeypatch):
    monkeypatch.setattr(si, "data_is_fresh", lambda now: True)
    ok, _ = si.health_checks(Fake(), sleep=lambda s: None, tries=1)
    assert ok
    for key, why in (("is-active", "service"), ("report/status", "API"), ("doctor", "doctor")):
        ok, msg = si.health_checks(Fake({key: (1, "")}), sleep=lambda s: None, tries=2)
        assert not ok and why in msg
    monkeypatch.setattr(si, "data_is_fresh", lambda now: False)
    ok, msg = si.health_checks(Fake(), sleep=lambda s: None, tries=1)
    assert not ok and "data" in msg


def test_data_freshness():
    now = 1_000_000
    assert si.data_is_fresh(now, lambda q: [{"time": now - 60}])
    assert not si.data_is_fresh(now, lambda q: [{"time": now - 600}])
    assert not si.data_is_fresh(now, lambda q: [])
    assert not si.data_is_fresh(now, lambda q: 1 / 0)


# --- summary and log -------------------------------------------------------------------------------------------------------------
def test_summary_is_empty_when_off_and_idle_and_plain_when_on():
    assert si.summary_text() == ""
    s = on()
    si.note(s, "deployed", "PR #7: aaa -> bbb")
    si.save_state(s)
    text = si.summary_text()
    assert text.startswith("Self-improvement:") and "deployed: PR #7" in text
    s["halted"] = {"reason": "PR #7: x", "at": 1}
    si.save_state(s)
    assert "STOPPED" in si.summary_text()
    assert "deployed: PR #7" in si.LOG_FILE.read_text()


def test_log_is_trimmed(monkeypatch):
    monkeypatch.setattr(si, "LOG_MAX_BYTES", 100)
    for i in range(3000):
        si.LOG_FILE.parent.mkdir(exist_ok=True)
        with open(si.LOG_FILE, "a") as fh:
            fh.write("x" * 5 + "\n")
    si.log("hello")
    assert len(si.LOG_FILE.read_text().splitlines()) <= 2001


def test_daily_digest_includes_the_summary(monkeypatch):
    import daily_summary
    sent = {}
    monkeypatch.setattr(daily_summary.mailer, "load_config", lambda: {"daily_summary_enabled": True})
    monkeypatch.setattr(daily_summary.mailer, "is_configured", lambda c: True)
    monkeypatch.setattr(daily_summary.mailer, "send_email", lambda subj, body, cfg: sent.update(body=body))
    monkeypatch.setattr(daily_summary, "build_summary", lambda h: dict(uptime_pct=100, outage_count=0, total_downtime_s=0, avg_latency=1,
                        max_latency=1, avg_jitter=1, avg_loss=0, avg_download=1, avg_upload=1))
    monkeypatch.setattr(si, "summary_text", lambda now=None: "Self-improvement:\n- nothing")
    daily_summary.main()
    assert "Self-improvement" in sent["body"]
    monkeypatch.setattr(si, "summary_text", lambda now=None: 1 / 0)
    daily_summary.main()
    assert "Network performance" in sent["body"]


# --- facts gathered from git, with fakes ----------------------------------------------------------------------------------------
def test_gather_facts_reads_line_numbers_sources_scripts_and_ruff(monkeypatch):
    numstat = "0\t2\tsrc/devices.py\n1\t0\tweb/a.html\n"
    raw = ":100644 100644 a b M\tsrc/devices.py\n:100644 100644 a b M\tweb/a.html\n"
    patch = ("diff --git a/src/devices.py b/src/devices.py\n--- a/src/devices.py\n+++ b/src/devices.py\n@@ -4,2 +3,0 @@\n-import os\n-import re\n"
             "diff --git a/web/a.html b/web/a.html\n--- a/web/a.html\n+++ b/web/a.html\n@@ -2,0 +3 @@\n+el.innerHTML = x\n")
    html = "<p>a</p>\n<script>\nlet y;\nel.innerHTML = x\n</script>\n"
    ruff_rows = json.dumps([{"location": {"row": 4}, "end_location": {"row": 4}}, {"location": {"row": 5}, "end_location": {"row": 5}}])

    def show(text):
        return (0, html) if "web/a.html" in text else (0, "import sys\n")
    f = Fake({"--numstat": (0, numstat), "--raw": (0, raw), "diff --no-renames -U0": (0, patch), "show a": show, "show origin": (0, "import os\nimport re\n"),
              "ruff": (0, ruff_rows), "git grep": (0, ""), "merge-base": (0, "MB1\n"), "show MB1": (0, "import os\nimport re\n")})
    facts = si.gather_facts(dict(PR, headRefOid="a" * 40), f, test_runner=lambda sha, rc: True)
    py, page = facts.files
    assert py.deleted_linenos == [4, 5] and py.new_source is not None
    assert facts.unused["src/devices.py"] == {4, 5}
    assert page.script_added == 1 and facts.tests_passed
    assert g.decide(facts).allowed is False         # two kinds of change, and script logic


def test_ruff_runs_on_the_merge_base_not_on_where_master_is_now():
    """If master moved after the branch started, deleted line numbers belong to the merge-base version."""
    ruff_rows = json.dumps([{"location": {"row": 4}, "end_location": {"row": 4}}])
    f = Fake({"show MERGEBASE:src/devices.py": (0, "import os\n"), "show origin/master:src/devices.py": (0, "moved master version\n"), "ruff": (0, ruff_rows)})
    assert si.unused_lines("src/devices.py", "MERGEBASE", f) == {4}
    assert f.ran("show MERGEBASE:src/devices.py") and not f.ran("show origin/master")
    assert si.unused_lines("src/devices.py", "", f) == set()                       # no merge base: nothing is trusted
    sel = f.ran("--select")[0]
    assert sel[sel.index("--select") + 1] == "F401"


def test_gather_facts_asks_git_for_the_merge_base():
    f = Fake({"--numstat": (0, "0\t1\tsrc/devices.py\n"), "--raw": (0, ":100644 100644 a b M\tsrc/devices.py\n"),
              "diff --no-renames -U0": (0, "diff --git a/src/devices.py b/src/devices.py\n--- a/src/devices.py\n+++ b/src/devices.py\n@@ -4 +3,0 @@\n-import os\n"),
              "merge-base": (0, "MB123\n"), "show MB123:src/devices.py": (0, "import os\n"), "show a": (0, "x = 1\n"), "ruff": (0, "[]"), "git grep": (0, "")})
    si.gather_facts(dict(PR, headRefOid="a" * 40), f, test_runner=lambda sha, rc: True)
    assert f.ran("merge-base origin/master") and f.ran("show MB123:src/devices.py")


def test_session_id_is_read_from_the_claude_hint_lines():
    out = "backgrounded\n  claude attach 7e53c483      open it\n  claude logs 7e53c483      show recent output\n  claude stop 7e53c483      stop this session\n"
    assert si.session_id(out) == "7e53c483"
    assert si.session_id("") == "" and si.session_id(None) == "" and si.session_id("no hints here") == ""


def _fake(code, out=""):
    return lambda cmd, **k: subprocess.CompletedProcess(cmd, code, out, "")


def test_unit_still_failed_only_drops_a_unit_systemd_calls_fine():
    assert si.unit_still_failed("x.service", _fake(0, "failed")) is True
    assert si.unit_still_failed("x.service", _fake(1, "inactive")) is False
    assert si.unit_still_failed("x.service", _fake(1, "active")) is False
    assert si.unit_still_failed("x.service", _fake(127, "")) is True       # could not ask: keep it


def test_prompt_tells_the_session_to_use_journalctl_user():
    assert "journalctl --user -u NAME" in si.prompt_for(FINDING, "selfimprove/x", "/w")


def _unfinished(age_s, status, code=0):
    """A run with no PR, started age_s ago, whose session `claude agents` reports as `status` (None = not listed)."""
    on()
    start_current("selfimprove/x")
    s = si.load_state()
    s["current"]["started"] = time.time() - age_s
    s["current"]["worktree"] = "/w"
    si.save_state(s)
    rows = [] if status is None else [{"name": "selfimprove-x", "status": status}]
    fake = Fake({"claude agents": (code, json.dumps(rows))})
    s = si.load_state()
    si._step(s, time.time(), fake, None, None)
    return s


@pytest.mark.parametrize("status", ["idle", None])
def test_run_ends_when_the_session_finished_without_a_pull_request(status):
    s = _unfinished(1200, status)
    assert s["current"] is None and s["attempts"][FINDING["id"]]["outcome"] == "no pull request"


@pytest.mark.parametrize("age,status,code", [(1200, "busy", 0), (1200, "waiting", 0), (60, "idle", 0), (60, None, 0), (1200, "idle", 1)])
def test_run_keeps_waiting_when_the_session_may_still_be_working(age, status, code):
    s = _unfinished(age, status, code)
    assert s["current"] is not None


def test_session_state_reads_the_agents_list():
    cur = {"branch": "selfimprove/x", "worktree": "/w"}
    assert si.session_state(cur, Fake({"claude agents": (0, '[{"name": "selfimprove-x", "status": "waiting"}]')})) == "waiting"
    assert si.session_state(cur, Fake({"claude agents": (0, "[]")})) == "gone"
    assert si.session_state(cur, Fake({"claude agents": (0, "not json")})) is None


@pytest.mark.parametrize("status", ["busy", "waiting"])
def test_run_ends_and_session_is_stopped_when_it_is_silent_for_too_long(status, monkeypatch):
    monkeypatch.setattr(si, "quiet_for", lambda cur, now: si.STALL_S + 60)
    on()
    start_current("selfimprove/x")
    s = si.load_state()
    s["current"]["started"] = time.time() - 7200
    si.save_state(s)
    fake = Fake({"claude agents": (0, json.dumps([{"name": "selfimprove-x", "status": status}]))})
    s = si.load_state()
    si._step(s, time.time(), fake, None, None)
    assert s["current"] is None and s["attempts"][FINDING["id"]]["outcome"] == "stalled"
    assert any(c[:2] == ["claude", "stop"] for c in fake.calls)


@pytest.mark.parametrize("quiet", [None, 60])
def test_busy_session_that_is_still_writing_keeps_its_run(quiet, monkeypatch):
    monkeypatch.setattr(si, "quiet_for", lambda cur, now: quiet)
    s = _unfinished(7200, "busy")
    assert s["current"] is not None


def test_quiet_for_needs_a_real_session_id_and_a_transcript(tmp_path, monkeypatch):
    monkeypatch.setattr(si.Path, "home", classmethod(lambda cls: tmp_path))
    assert si.quiet_for({"session": ""}, 1000.0) is None
    assert si.quiet_for({"session": "../x"}, 1000.0) is None
    assert si.quiet_for({"session": "abcdef12"}, 1000.0) is None
    d = tmp_path / ".claude" / "projects" / "p"
    d.mkdir(parents=True)
    f = d / "abcdef12-0000.jsonl"
    f.write_text("{}")
    os.utime(f, (400.0, 400.0))
    assert si.quiet_for({"session": "abcdef12"}, 1000.0) == 600.0


# --- a run that looked and found nothing to change ---------------------------------------------------------------------------------
def test_errors_from_a_down_link_are_not_worked_on(monkeypatch):
    import selfcheck, review_digest, monitor_health
    monkeypatch.setattr(selfcheck, "load_result", lambda: {"problems": []})
    monkeypatch.setattr(monitor_health, "missed_alerts", lambda today: [])
    monkeypatch.setattr(review_digest, "errors", lambda today: [
        {"job": "j", "file": "a.py", "line": 1, "type": "ConnectionError", "count": 40, "days": 5},
        {"job": "j", "file": "b.py", "line": 2, "type": "KeyError", "count": 9, "days": 5}])
    ids = [f["id"] for f in si.findings(run_cmd=Fake(), run_tests=lambda *a: True)]
    assert ids == ["error:b.py:2:KeyError"]


def test_the_prompt_tells_the_session_where_to_leave_a_no_change_verdict():
    assert f"/w/{si.VERDICT_FILE}" in si.prompt_for(FINDING, "selfimprove/x", "/w")


def _end_with_verdict(tmp_path, text):
    on(); start_current()
    wt = tmp_path / "wt"; wt.mkdir()
    s = si.load_state(); s["current"]["worktree"] = str(wt); s["current"]["started"] = time.time() - 3600
    s["attempts"][FINDING["id"]].update(kind="k", what="w"); si.save_state(s)
    if text is not None:
        (wt / si.VERDICT_FILE).write_text(text)
    f = Fake({"gh pr list": (0, "[]"), "claude agents": (0, "[]")})
    si.process_current(si.load_state(), time.time(), f)
    return si.load_state()


def test_a_session_that_leaves_a_verdict_is_recorded_as_investigated(isolated):
    s = _end_with_verdict(isolated, "Only fails while the internet is down.\n")
    a = s["attempts"][FINDING["id"]]
    assert s["current"] is None and a["outcome"] == "no fix needed" and a["reason"] == "Only fails while the internet is down."
    assert any(h["event"] == "investigated" for h in s["history"])


def test_a_session_with_no_verdict_still_counts_as_no_pull_request(isolated):
    s = _end_with_verdict(isolated, None)
    assert s["current"] is None and s["attempts"][FINDING["id"]]["outcome"] == "no pull request"


# --- evidence inside the worktree, no live-folder access, blocked sessions -----------------------------------------------------
ERR = {"id": "error:net_advanced.py:36:KeyError", "kind": "repeating error", "weight": 2,
       "what": "net_advanced.py line 36 KeyError on 4 of the last 7 days (9 times, job net_advanced)"}


def _logs(tmp_path, monkeypatch, day="2026-12-05"):
    import config
    logs = tmp_path / "logs"
    logs.mkdir()
    monkeypatch.setattr(config, "LOG_DIR", logs)
    (logs / f"net_advanced_{day}.log").write_text(
        f"{day} 10:00:00,123 ERROR[net_advanced.py:36 KeyError] boom for me@example.com token=abc123\n"
        "Traceback (most recent call last):\n  File \"x.py\", line 1\nKeyError: 'a'\n"
        f"{day} 10:00:01,000 INFO[other.py:5] fine\n"
        f"{day} 11:00:00,000 ERROR[other.py:9 ValueError] unrelated\n")
    return logs


def test_evidence_is_written_into_the_worktree_scrubbed_and_ignored_by_git(tmp_path, monkeypatch):
    _logs(tmp_path, monkeypatch)
    wt = tmp_path / "wt"
    wt.mkdir()
    f = Fake({"journalctl": (0, "Dec 06 job started\nDec 06 owner@example.com failed\n")})
    d = si.write_evidence(ERR, wt, f, today=date(2026, 12, 6))
    assert d == wt / si.EVIDENCE_DIR and (d / ".gitignore").read_text().strip() == "*"
    logs = (d / "log-lines.txt").read_text()
    assert "KeyError: 'a'" in logs and "unrelated" not in logs
    assert "me@example.com" not in logs and "abc123" not in logs and "<email>" in logs
    assert "owner@example.com" not in (d / "journal.txt").read_text()
    assert "net_advanced: 1 time" in (d / "stats.txt").read_text()
    assert f.ran("journalctl --user -u net_advanced -n 80 --no-pager")
    assert "OFF LIMITS" not in (d / "README.txt").read_text() and "off limits" in (d / "README.txt").read_text()
    assert subprocess.run(["git", "init", "-q", str(wt)]).returncode == 0
    assert subprocess.run(["git", "-C", str(wt), "status", "--porcelain"], capture_output=True, text=True).stdout.strip() == ""


def test_evidence_is_size_capped_and_survives_missing_logs(tmp_path, monkeypatch):
    import config
    monkeypatch.setattr(config, "LOG_DIR", tmp_path / "nologs")
    wt = tmp_path / "wt"
    wt.mkdir()
    d = si.write_evidence(ERR, wt, Fake({"journalctl": (0, "x\n" * 100_000)}), today=date(2026, 12, 6))
    assert (d / "journal.txt").stat().st_size <= si.EVIDENCE_MAX_BYTES
    assert "log lines unavailable" in (d / "README.txt").read_text() and (d / "problem.txt").exists()


def test_evidence_for_a_failed_unit_reads_that_units_journal(tmp_path):
    f = Fake({"journalctl": (0, "line")})
    si.write_evidence({"id": "selfcheck:failed_netmon-x.service", "kind": "failed check", "what": "failed_netmon-x.service"}, tmp_path, f)
    assert f.ran("-u netmon-x ")


def test_session_start_writes_evidence_before_launch_and_prompt_points_at_it():
    on()
    f = Fake({"claude --bg": (0, "abc123")})
    si.tick(now=time.mktime((2026, 12, 6, 9, 0, 0, 0, 0, -1)), run_cmd=f, find=lambda: [FINDING])
    wt = si.load_state()["current"]["worktree"]
    prompt = f.ran("claude --bg")[0][-1]
    assert f"{wt}/{si.EVIDENCE_DIR}/" in prompt and "OFF LIMITS" in prompt and str(si.APP_DIR) in prompt


def test_live_folder_is_denied_not_prompted_and_other_prompt_commands_are_allowed():
    cmd = si.claude_command("p", "n")
    allow, deny = cmd[cmd.index("--allowedTools") + 1].split(","), cmd[cmd.index("--disallowedTools") + 1].split(",")
    app = str(si.APP_DIR)
    assert cmd[cmd.index("--permission-mode") + 1] == "dontAsk"  # never prompt: nobody can answer a prompt in a background session
    assert f"Read(/{app}/**)" in deny and f"Bash(*{app}/data*)" in deny and f"Bash(*{app}/logs*)" in deny
    assert f"Bash({app}/.venv/bin/python*)" in allow          # the pytest run the prompt asks for
    for needed in ("Bash(git *)", "Bash(gh pr create*)", "Bash(journalctl*)", "Read", "Edit", "Write",
                   "Bash(cd *)", "Bash(cat*)", "Bash(head*)", "Bash(tail*)"):  # read-only helpers: a prompt for them hangs the session
        assert needed in allow
    # every command the prompt tells the session to run is covered by an allow rule
    prompt = si.prompt_for(FINDING, "selfimprove/x", "/w")
    for word in ("journalctl --user", "git push", "gh pr create", f"{app}/.venv/bin/python -m pytest"):
        assert word in prompt


def _blocked_run(age, since, monkeypatch, waiting="permission prompt", tool="unknown"):
    monkeypatch.setattr(si, "quiet_for", lambda cur, now: 10)
    monkeypatch.setattr(si, "pending_tool", lambda cur: tool)
    on()
    start_current("selfimprove/x")
    s = si.load_state()
    s["current"]["started"] = time.time() - age
    if since is not None:
        s["current"]["blocked_since"] = time.time() - since
    si.save_state(s)
    row = {"name": "selfimprove-x", "status": "waiting", "waitingFor": waiting, "state": "blocked"}
    fake = Fake({"claude agents": (0, json.dumps([row]))})
    s = si.load_state()
    si._step(s, time.time(), fake, None, None)
    return s, fake


def test_session_blocked_on_a_permission_prompt_is_stopped_with_a_clear_log_line(monkeypatch):
    s, fake = _blocked_run(900, si.BLOCKED_S + 30, monkeypatch, tool="Bash {\"command\": \"ls /live/data\"}")
    assert s["current"] is None and s["attempts"][FINDING["id"]]["outcome"] == "blocked"
    assert any(c[:2] == ["claude", "stop"] for c in fake.calls)
    assert "blocked on a permission prompt: Bash" in si.LOG_FILE.read_text()


def test_a_fresh_permission_wait_is_timed_not_stopped_yet(monkeypatch):
    s, fake = _blocked_run(900, None, monkeypatch)
    assert s["current"] is not None and s["current"]["blocked_since"] and not fake.ran("claude stop")


def test_blocked_timer_resets_when_the_session_moves_on(monkeypatch):
    s, _ = _blocked_run(900, si.BLOCKED_S + 30, monkeypatch, waiting="input")
    assert s["current"] is not None and "blocked_since" not in s["current"]


def test_pending_tool_reads_the_last_tool_use_and_scrubs_it(tmp_path, monkeypatch):
    d = tmp_path / ".claude" / "projects" / "p"
    d.mkdir(parents=True)
    line = json.dumps({"message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "ls /x mail me@example.com"}}]}})
    (d / "abcdef12-0000.jsonl").write_text('{"type":"x"}\n' + line + "\n")
    monkeypatch.setattr(si.Path, "home", lambda: tmp_path)
    out = si.pending_tool({"session": "abcdef12"})
    assert out.startswith("Bash") and "ls /x" in out and "example.com" not in out
    assert si.pending_tool({"session": ""}) == "unknown"


def test_findings_skip_errors_in_files_the_gate_denies(monkeypatch):
    import selfcheck, review_digest, monitor_health
    monkeypatch.setattr(selfcheck, "load_result", lambda: {"problems": []})
    monkeypatch.setattr(monitor_health, "missed_alerts", lambda today: [])
    row = {"job": "j", "line": 3, "type": "KeyError", "count": 9, "days": 4}
    monkeypatch.setattr(review_digest, "errors", lambda today: [dict(row, file="net_advanced.py"), dict(row, file="netcheck.py"), dict(row, file="some_ui.py")])
    out = [f["id"] for f in si.findings(run_cmd=Fake(), run_tests=lambda *a: True) if f["kind"] == "repeating error"]
    assert out == ["error:some_ui.py:3:KeyError"]


def test_prompt_has_sessions_open_the_pr_with_a_body_file():
    """An inline multi-line --body was refused under dontAsk (2026-12-06, session 558bc670); the body goes in a file instead."""
    prompt = si.prompt_for(FINDING, "selfimprove/x", "/w")
    assert f"--body-file /w/{si.PR_BODY_FILE}" in prompt
    assert "--body \"" not in prompt and "--body '" not in prompt
    cmd = si.claude_command(prompt, "n")
    assert "Bash(gh pr create*)" in cmd[cmd.index("--allowedTools") + 1].split(",")
