"""The five optional loops, with fakes. Every one is off by default; proposals are never applied by the timer."""
import json
import time

import pytest

import selfimprove as si
import selfimprove_extras as ex
import selfimprove_gate as g
from test_selfimprove import FINDING, PR, Fake, happy_runner, on, start_current  # noqa: F401  (fixtures: isolated is autouse there)


@pytest.fixture(autouse=True)
def isolated2(monkeypatch, tmp_path):
    for name in ("PROPOSALS_FILE", "APPROVED_WORDING_FILE", "PERF_FILE"):
        monkeypatch.setattr(ex, name, tmp_path / name.lower())
    monkeypatch.setattr(si, "STATE_FILE", tmp_path / "state_x")
    monkeypatch.setattr(si, "LOG_FILE", tmp_path / "log_x")
    monkeypatch.setattr(si, "STOP_FILE", tmp_path / "stop_x")
    monkeypatch.setattr(si, "notify", lambda *a, **k: si.sent.append(a) if hasattr(si, "sent") else None)
    si.sent = []


def feature(name, value=True):
    s = si.load_state()
    s["features"][name] = value
    si.save_state(s)


# --- off by default, switch, self-protection -----------------------------------------------------------------------------------
def test_every_extra_loop_is_off_by_default():
    s = si.load_state()
    assert not any(ex.feature_on(s, n) for n in ex.FEATURES)
    assert set(ex.FEATURES) == {"thresholds", "tests", "measure", "diagnosis", "review"}


def test_feature_command_and_unknown_name():
    assert si.main(["feature", "measure", "on"]) == 0 and ex.feature_on(si.load_state(), "measure")
    assert si.main(["feature", "measure", "off"]) == 0 and not ex.feature_on(si.load_state(), "measure")
    assert si.main(["feature", "nonsense", "on"]) == 2
    assert si.main(["feature", "measure", "maybe"]) == 2


def test_the_extras_file_and_its_tests_are_on_the_never_automatic_list_and_fingerprinted(tmp_path):
    assert g.denied("src/selfimprove_extras.py") and g.denied("tests/test_selfimprove_extras.py")
    assert not g.decide(g.Facts("selfimprove/x", "master", [g.FileChange("src/selfimprove_extras.py", 1, 1, added_lines=["x = 1"],
                                                                         added_linenos=[1], new_source="x = 1")], True, frozenset())).allowed
    (tmp_path / "src").mkdir()
    for n in ("selfimprove_gate.py", "selfimprove.py", "selfimprove_extras.py"):
        (tmp_path / "src" / n).write_text("a")
    first = g.fingerprint(tmp_path)
    (tmp_path / "src" / "selfimprove_extras.py").write_text("changed constants")
    assert g.fingerprint(tmp_path) != first


# --- 1. thresholds: proposals only ---------------------------------------------------------------------------------------------
RULE = {"id": "high_latency", "name": "High latency", "measurement": "ping_latency_ms", "agg": "mean", "window_min": 5, "op": ">",
        "threshold": 100, "unit": "ms", "enabled": True}


def points(value, hours=range(24), days=28):
    base = time.mktime((2026, 11, 1, 0, 0, 0, 0, 0, -1))
    return [{"time": base + d * 86400 + h * 3600 + i * 300, "v": value} for d in range(days) for h in hours for i in range(3)]


def test_learns_per_hour_and_weekday_buckets():
    normal = ex.learn_normal([(r["time"], r["v"]) for r in points(50)])
    assert len(normal) == 48 and all(v == 50 for v in normal.values())


def test_proposes_raising_a_limit_that_normal_hours_reach_and_never_applies_it():
    added = ex.propose_thresholds([RULE], lambda sql: points(120), "network_id = 'n'", missed_recent=False, now=1000)
    assert len(added) == 1 and added[0]["data"]["proposed"] == 140 and added[0]["status"] == "pending"
    assert ex.proposals()[0]["data"]["current"] == 100


def test_no_proposal_when_limit_is_comfortable_or_alerts_are_being_missed_or_data_is_thin():
    assert ex.propose_thresholds([RULE], lambda sql: points(40), "x", False, 1000) == []
    assert ex.propose_thresholds([RULE], lambda sql: points(120), "x", True, 1000) == []          # missed alerts: never loosen
    assert ex.propose_thresholds([RULE], lambda sql: points(120, hours=[3], days=2), "x", False, 1000) == []
    assert ex.propose_thresholds([dict(RULE, pct_of_plan=50), dict(RULE, op="<")], lambda sql: points(500), "x", False, 1000) == []


def test_same_proposal_is_not_repeated():
    assert ex.propose_thresholds([RULE], lambda sql: points(120), "x", False, 1000)
    assert ex.propose_thresholds([RULE], lambda sql: points(120), "x", False, 2000) == []


def test_approving_a_threshold_applies_it_and_records_a_change_to_be_judged():
    ex.propose_thresholds([RULE], lambda sql: points(120), "x", False, 1000)
    rules, changes = [], []
    p = ex.decide_proposal("P1", True, 5, apply_rule=lambda r, c: rules.append((r, c)), add_change=lambda t, m: changes.append((t, m)))
    assert rules == [("high_latency", {"threshold": 140})] and changes[0][1] == ["missed_alerts", "false_alerts"] and p["status"] == "approved"
    with pytest.raises(KeyError):
        ex.decide_proposal("P1", True)                  # already decided


def test_rejecting_changes_nothing():
    ex.propose_thresholds([RULE], lambda sql: points(120), "x", False, 1000)
    rules = []
    ex.decide_proposal("P1", False, 5, apply_rule=lambda *a: rules.append(a))
    assert rules == [] and ex.proposals()[0]["status"] == "rejected"


def test_the_timer_never_approves_anything():
    import inspect
    assert "decide_proposal" not in inspect.getsource(si.tick) + inspect.getsource(si.periodic_extras) + inspect.getsource(si._step)


# --- 2. self-testing -----------------------------------------------------------------------------------------------------------
def test_untested_modules_skips_denied_and_already_tested(tmp_path):
    (tmp_path / "src").mkdir(); (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "graphs.py").write_text("x = 1\n" * 100)
    (tmp_path / "src" / "tiny.py").write_text("x = 1\n")
    (tmp_path / "src" / "alerts.py").write_text("x = 1\n" * 100)
    (tmp_path / "src" / "covered.py").write_text("x = 1\n" * 100)
    (tmp_path / "tests" / "test_a.py").write_text("import covered\n")
    out = ex.untested_modules(tmp_path / "src", tmp_path / "tests", g.denied)
    assert [f["id"] for f in out] == ["untested:graphs"] and out[0]["tests_only"]


def test_tests_only_job_prompt_and_a_source_edit_is_not_accepted_as_tests_only(monkeypatch):
    f = {"id": "untested:x", "kind": "untested module", "what": "x", "weight": 0, "tests_only": True}
    assert "TESTS-ONLY" in si.prompt_for(f, "selfimprove/x", "/w") and "TESTS-ONLY" not in si.prompt_for(FINDING, "selfimprove/x", "/w")
    on(); feature("tests")
    s = si.load_state()
    s["current"] = {"finding": f, "branch": "selfimprove/x", "worktree": "/w", "session": "s", "started": time.time(), "pr": None, "stage": "working"}
    s["attempts"][f["id"]] = {"at": time.time(), "outcome": "started"}
    si.save_state(s)
    # a change that also edits a web page: allowed by the gate as a UI change, but this job was meant to be tests only
    facts = g.Facts("selfimprove/x", "master", [g.FileChange("web/a.html", 1, 0, added_lines=["hi"])], True, frozenset())
    monkeypatch.setattr(si, "gather_facts", lambda *a, **k: facts)
    fk = happy_runner()
    si.process_current(si.load_state(), time.time(), fk)
    assert not fk.ran("pr merge") and si.load_state()["attempts"]["untested:x"]["outcome"] == "needs review"


def test_findings_include_untested_modules_only_when_the_feature_is_on(monkeypatch, tmp_path):
    import selfcheck
    monkeypatch.setattr(selfcheck, "load_result", lambda: {"problems": []})
    monkeypatch.setattr(ex, "untested_modules", lambda *a: [{"id": "untested:graphs", "kind": "untested module", "what": "w", "weight": 0}])
    assert not [f for f in si.findings(run_cmd=Fake(), run_tests=lambda *a: True) if f["kind"] == "untested module"]
    feature("tests")
    assert [f for f in si.findings(run_cmd=Fake(), run_tests=lambda *a: True) if f["kind"] == "untested module"]


# --- 3. measure after deploy -----------------------------------------------------------------------------------------------------
def history(page=0.2, cpu=0.3, job=2.0, n=8, now=1_000_000):
    return [{"t": now - (i + 1) * 20000, "page_load_s": page, "cpu_load": cpu, "job_s": {"netcheck": job}} for i in range(n)]


def test_comparison_needs_history_and_both_a_ratio_and_an_absolute_rise():
    now = 1_000_000
    assert ex.compare_performance({"page_load_s": 9}, history(n=2), now)[0] is False                 # too little history
    assert ex.compare_performance({"page_load_s": 0.2, "cpu_load": 0.3, "job_s": {"netcheck": 2}}, history(), now)[0] is False
    assert ex.compare_performance({"page_load_s": 0.4}, history(), now)[0] is False                  # 2x but only +0.2 s
    assert ex.compare_performance({"page_load_s": 0.9}, history(), now)[0] is True
    assert ex.compare_performance({"cpu_load": 1.5}, history(), now)[0] is True
    assert ex.compare_performance({"job_s": {"netcheck": 12}}, history(), now)[0] is True
    assert ex.compare_performance({"job_s": {"newjob": 99}}, history(), now)[0] is False             # nothing to compare it with


def test_performance_is_noted_at_most_every_six_hours():
    assert ex.record_performance({"page_load_s": 1}, 1000) and not ex.record_performance({"page_load_s": 1}, 2000)
    assert ex.record_performance({"page_load_s": 1}, 1000 + ex.PERF_SAMPLE_EVERY_S + 1)


def test_sample_performance_reads_page_load_cpu_and_job_times():
    systemd = "Id=netcheck.service\nExecMainStartTimestampMonotonic=1000000\nExecMainExitTimestampMonotonic=4000000\n"
    s = ex.sample_performance(Fake({"systemctl": (0, systemd)}), fetch=lambda page: 0.1, loadavg=lambda: 0.4, units=["netcheck"])
    assert s == {"page_load_s": 0.1, "cpu_load": 0.4, "job_s": {"netcheck": 3.0}}
    assert "page_load_s" not in ex.sample_performance(Fake(), fetch=lambda p: 1 / 0, loadavg=lambda: 0.4)


def deploy_with_measure(monkeypatch, sample, now=1_000_000):
    f = happy_runner()
    heads = iter(["prev0000", "new1111"])
    monkeypatch.setattr(si, "live_head", lambda rc=si.run: next(heads))
    monkeypatch.setattr(si, "preflight", lambda rc=si.run: None)
    monkeypatch.setattr(si, "gather_facts", lambda *a, **k: g.Facts("selfimprove/x", "master", [g.FileChange("web/a.html", 1, 1, added_lines=["hi"])], True, frozenset()))
    monkeypatch.setattr(si, "measure_sample", lambda rc=si.run: sample)
    on(); feature("measure"); start_current()
    ex._write(ex.PERF_FILE, history(now=now))
    si.process_current(si.load_state(), now, f, None, lambda rc: (True, ""))
    return f


def test_deploy_waits_to_be_measured_then_passes_when_not_slower(monkeypatch):
    now = 1_000_000
    f = deploy_with_measure(monkeypatch, {"page_load_s": 0.2, "cpu_load": 0.3, "job_s": {"netcheck": 2}}, now)
    s = si.load_state()
    assert s["current"]["stage"] == "measuring" and s["halted"] is None
    si.process_current(s, now + 60, f)                                   # too early: nothing happens
    assert si.load_state()["current"]["stage"] == "measuring"
    si.process_current(si.load_state(), now + ex.MEASURE_SETTLE_S + 1, f)
    s = si.load_state()
    assert s["current"] is None and s["halted"] is None and s["attempts"][FINDING["id"]]["outcome"] == "deployed"
    assert not f.ran("reset -q --hard")


def test_slower_after_deploy_reverts_halts_alerts_and_logs_what_was_learned(monkeypatch):
    now = 1_000_000
    f = deploy_with_measure(monkeypatch, {"page_load_s": 2.0}, now)
    heads = iter(["new1111", "new1111"])
    monkeypatch.setattr(si, "live_head", lambda rc=si.run: next(heads))
    monkeypatch.setattr(si, "open_revert_pr", lambda *a, **k: ("https://x/pr/9", "opened and merged"))
    si.process_current(si.load_state(), now + ex.MEASURE_SETTLE_S + 1, f)
    s = si.load_state()
    assert f.ran("reset -q --hard prev0000") and f.ran("--add-label failed deploy")
    assert s["halted"] and "slower" in s["halted"]["reason"] and s["current"] is None
    assert any("learned:" in line and "slower" in line for line in si.LOG_FILE.read_text().splitlines())
    assert si.sent and si.sent[-1][2] == "critical"


def test_without_the_feature_a_deploy_finishes_at_once(monkeypatch):
    f = happy_runner()
    heads = iter(["prev0000", "new1111"])
    monkeypatch.setattr(si, "live_head", lambda rc=si.run: next(heads))
    monkeypatch.setattr(si, "preflight", lambda rc=si.run: None)
    monkeypatch.setattr(si, "gather_facts", lambda *a, **k: g.Facts("selfimprove/x", "master", [g.FileChange("web/a.html", 1, 1, added_lines=["hi"])], True, frozenset()))
    on(); start_current()
    si.process_current(si.load_state(), time.time(), f, None, lambda rc: (True, ""))
    assert si.load_state()["current"] is None


# --- 5. outage diagnosis: proposals only ---------------------------------------------------------------------------------------------
def outages(n, cause="modem", prefix="2026-11-"):
    return [{"start": f"{prefix}{i + 1:02d}T10:00:00Z", "end": f"{prefix}{i + 1:02d}T10:05:00Z", "cause": cause} for i in range(n)]


def test_signs_from_router_drop_and_wifi_behaviour():
    from collections import Counter
    assert ex.outage_signs({}, Counter(wan_lost=1), None, 0) == {"wan_lost"}
    assert ex.outage_signs({}, Counter(logstart=2), {"drops": 1}, 9) == {"router_restarted", "wifi_storm", "drops_seen"}
    assert ex.outage_signs({}, Counter(), None, 4) == set()


def test_wording_proposal_needs_enough_similar_outages_that_agree():
    log = outages(6)
    signs = {e["start"]: {"wan_lost"} for e in log}
    added = ex.propose_diagnosis(log, signs, 1000)
    assert len(added) == 1 and "'modem' in 6 of 6" in added[0]["text"] and "Proposal only" in added[0]["text"]
    assert ex.propose_diagnosis(outages(3), {e["start"]: {"wan_lost"} for e in outages(3)}, 1000) == []
    mixed = outages(3) + outages(3, "router", "2026-12-")
    assert ex.propose_diagnosis(mixed, {e["start"]: {"wan_lost"} for e in mixed}, 2000) == []       # causes disagree


def test_wording_approval_is_recorded_but_changes_no_report(monkeypatch):
    log = outages(6)
    ex.propose_diagnosis(log, {e["start"]: {"wan_lost"} for e in log}, 1000)
    ex.decide_proposal("P1", True, 5)
    assert json.loads(ex.APPROVED_WORDING_FILE.read_text())[0]["id"] == "P1"
    import inspect, outage_diag, outage_pdf
    assert "diagnosis_wording_approved" not in inspect.getsource(outage_diag) + inspect.getsource(outage_pdf)


def test_proposal_text_uses_only_fixed_phrases_no_router_text():
    log = outages(6)
    added = ex.propose_diagnosis(log, {e["start"]: {"wan_lost", "wifi_storm"} for e in log}, 1000)
    assert "the router reported the internet link lost" in added[0]["text"] and "many devices left Wi-Fi" in added[0]["text"]


# --- 6. second-session review: advice only -------------------------------------------------------------------------------------------
def comments(body):
    return json.dumps({"comments": [{"body": "hello"}, {"body": body}]})


def test_review_verdict_parsing():
    assert ex.review_verdict(comments("SELF-REVIEW VERDICT: approve\nlooks fine")) == "approve"
    assert ex.review_verdict(comments("SELF-REVIEW VERDICT: concerns\nx")) == "concerns"
    assert ex.review_verdict(comments("SELF-REVIEW VERDICT: banana")) == "concerns"
    assert ex.review_verdict(comments("no marker")) is None and ex.review_verdict("not json") is None


def test_review_session_is_read_only_and_cannot_merge():
    cmd = ex.review_command(7, "selfimprove/x")
    joined = " ".join(cmd)
    assert "--disallowedTools" in cmd and "Edit" in cmd[cmd.index("--disallowedTools") + 1].split(",") and "Bash(gh pr merge*)" in joined
    assert cmd[-2] == "--" and cmd[-1].startswith("Review pull request #7")
    assert "Edit" not in cmd[cmd.index("--allowedTools") + 1].split(",") and "Write" not in cmd[cmd.index("--allowedTools") + 1].split(",")


def review_run(monkeypatch, comments_out, now, gate_allows=True):
    monkeypatch.setattr(si, "gather_facts", lambda *a, **k: g.Facts("selfimprove/x", "master", [g.FileChange("web/a.html", 1, 1, added_lines=["hi"])] if gate_allows
                        else [g.FileChange("src/alerts.py", 1, 1)], True, frozenset()))
    monkeypatch.setattr(si, "preflight", lambda rc=si.run: "held for test")
    f = happy_runner(**{"--json comments": (0, comments_out), "claude --bg": (0, "id")})
    si.process_current(si.load_state(), now, f)
    return f


def test_review_starts_waits_then_gate_runs_and_the_verdict_never_overrides_it(monkeypatch):
    on(); feature("review"); start_current()
    now = time.time()
    f = review_run(monkeypatch, "{}", now)
    assert f.ran("claude --bg") and not [c for c in f.calls if c[:3] == ["gh", "pr", "comment"]]                      # started; the gate has not run yet
    f2 = review_run(monkeypatch, "{}", now + 60)
    assert not f2.ran("claude --bg")                                              # not started twice
    assert si.load_state()["current"].get("decided") is None
    f3 = review_run(monkeypatch, comments("SELF-REVIEW VERDICT: approve"), now + 120, gate_allows=False)
    s = si.load_state()
    assert s["current"]["review"]["verdict"] == "approve"
    assert s["attempts"][FINDING["id"]]["outcome"] == "needs review"             # reviewer approved, the gate still refused
    assert not f3.ran("pr merge")


def test_review_that_never_answers_does_not_block_the_gate_forever(monkeypatch):
    on(); feature("review"); start_current()
    now = time.time()
    review_run(monkeypatch, "{}", now)
    review_run(monkeypatch, "{}", now + ex.REVIEW_WAIT_S + 5)
    assert si.load_state()["current"]["review"]["verdict"] == "none"


def test_a_concerned_review_does_not_stop_a_gate_pass_either(monkeypatch):
    on(); feature("review"); start_current()
    now = time.time()
    review_run(monkeypatch, "{}", now)
    review_run(monkeypatch, comments("SELF-REVIEW VERDICT: concerns"), now + 120)
    assert si.load_state()["attempts"][FINDING["id"]]["outcome"] == "held"         # gate allowed it (held only by the test's preflight)


# --- digest / CLI ----------------------------------------------------------------------------------------------------------------------
def test_pending_proposals_show_in_the_digest_and_cli(capsys):
    ex.propose_thresholds([RULE], lambda sql: points(120), "x", False, 1000)
    assert "proposal(s) waiting" in si.summary_text()
    si.main(["proposals"])
    assert "High latency" in capsys.readouterr().out
    assert si.main(["reject", "P1"]) == 0 and si.main(["approve", "P9"]) == 1
