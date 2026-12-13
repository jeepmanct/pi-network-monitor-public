"""The Self-improve page's API: login, the action allowlist, status, pull-request grouping and the one-at-a-time lock.
Nothing real is run: subprocess and gh are replaced."""
import json
import subprocess
import threading
import time

import pytest

import apiauth
import monitor_api
import selfimprove as si
import selfimprove_page as sp

LAN, TAILNET = "192.168.88.20", "100.64.0.110"
LAN_HOST = "192.168.88.188:5050"


@pytest.fixture(autouse=True)
def fresh_cache(monkeypatch):
    monkeypatch.setattr(sp, "_pr_cache", {"at": 0.0, "ttl": 0, "data": None})


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(monitor_api, "_load_credentials", lambda: (None, None))
    monkeypatch.setattr(apiauth.config, "get", lambda k, d=None: d)
    return monitor_api.app.test_client()


@pytest.fixture
def ran(monkeypatch):
    """Replace subprocess.run inside the page module; records every argv."""
    calls = []

    def fake(argv, **kw):
        calls.append((list(argv), kw))
        return subprocess.CompletedProcess(argv, 0, "\x1b[31mhello\x1b[0m\n", "")
    monkeypatch.setattr(sp.subprocess, "run", fake)
    return calls


def post(client, body, ip=TAILNET, host="localhost:5050"):
    return client.post("/netmon/action", json=body, headers={"Host": host}, environ_overrides={"REMOTE_ADDR": ip})


# --- login ---------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("method,path", [("get", "/selfimprove/status"), ("get", "/selfimprove/prs"), ("post", "/netmon/action")])
def test_every_route_needs_the_login_on_the_lan(client, ran, method, path):
    r = getattr(client, method)(path, json={"action": "status"} if method == "post" else None, headers={"Host": LAN_HOST},
                                environ_overrides={"REMOTE_ADDR": LAN})
    assert r.status_code == 401
    assert not ran                                              # nothing ran for an anonymous LAN caller


def test_a_cross_site_page_cannot_post_an_action(client, ran):
    r = client.post("/netmon/action", json={"action": "status"}, headers={"Host": "localhost:5050", "Origin": "https://evil.example.com"},
                    environ_overrides={"REMOTE_ADDR": TAILNET})
    assert r.status_code in (401, 403) and not ran


# --- the allowlist -------------------------------------------------------------------------------------------------------------
def test_unknown_actions_are_rejected_and_nothing_runs(client, ran):
    for body in ({"action": "rm -rf /"}, {"action": "run netcheck"}, {"action": "selfimprove on; id"}, {"action": "restart"}, {"action": ""},
                 {"action": None}, {"action": ["status"]}, {"action": 1}, {}, {"confirm": True}):
        assert post(client, body).status_code == 400, body
    assert not ran


def test_extra_fields_and_odd_bodies_are_rejected(client, ran):
    for body in ({"action": "status", "args": ["--evil"]}, {"action": "status", "env": {"X": "1"}}, {"action": "status", "confirm": "yes"},
                 {"action": "selfimprove on", "confirm": 1}, [], "status", 5):
        assert post(client, body).status_code == 400, body
    assert client.post("/netmon/action", data="action=status", headers={"Host": "localhost:5050"}, environ_overrides={"REMOTE_ADDR": TAILNET}).status_code == 400
    assert not ran


def test_actions_run_a_fixed_argument_list_without_a_shell(client, ran):
    r = post(client, {"action": "selfimprove status"})
    assert r.status_code == 200 and r.json["ok"] and r.json["output"] == "hello"        # colour codes removed
    argv, kw = ran[0]
    assert argv == [sp.NETMON, "selfimprove", "status"]
    assert not kw.get("shell") and kw["timeout"] and kw["stdin"] == subprocess.DEVNULL
    assert set(kw["env"]) <= {"PATH", "HOME", "USER", "LANG", "XDG_RUNTIME_DIR", "NETMON_CONF", "NETMON_DATA_DIR"}


def test_changing_actions_need_confirm_true(client, ran):
    for name in ("selfimprove on", "selfimprove off", "selfimprove resume", "update", "backup"):
        r = post(client, {"action": name})
        assert r.status_code == 400 and r.json["needs_confirm"], name
        assert post(client, {"action": name, "confirm": False}).status_code == 400
    assert not ran
    assert post(client, {"action": "selfimprove off", "confirm": True}).status_code == 200
    assert ran[0][0] == [sp.NETMON, "selfimprove", "off"]


def test_every_action_maps_to_a_known_netmon_subcommand_and_changes_are_marked():
    subs = {"status", "doctor", "config-check", "router-log", "selfimprove", "update", "backup"}
    for name, spec in sp.ACTIONS.items():
        assert spec["argv"][0] in subs and all(isinstance(a, str) for a in spec["argv"]), name
        assert "run" not in spec["argv"][:1] and "restart" not in spec["argv"][:1]
    for name in ("selfimprove on", "selfimprove off", "selfimprove resume", "update", "backup"):
        assert sp.ACTIONS[name]["confirm"]
    for name in ("status", "doctor", "update check"):
        assert not sp.ACTIONS[name].get("confirm")


def test_the_update_runs_in_its_own_systemd_unit_so_it_survives_the_api_restart(client, ran):
    r = post(client, {"action": "update", "confirm": True})
    assert r.status_code == 200
    argv = ran[0][0]
    assert argv[:3] == ["systemd-run", "--user", "--collect"] and f"--unit={sp.UPDATE_UNIT}" in argv
    assert argv[-2:] == [sp.NETMON, "update"] and "--" in argv


def test_a_failing_or_timed_out_command_is_reported(client, monkeypatch):
    def boom(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 1, output=b"partial")
    monkeypatch.setattr(sp.subprocess, "run", boom)
    r = post(client, {"action": "doctor"})
    assert r.status_code == 200 and r.json["ok"] is False and r.json["exit"] == 124 and "partial" in r.json["output"]
    monkeypatch.setattr(sp.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 3, "x" * 9000, "bad"))
    r = post(client, {"action": "doctor"})
    assert r.json["exit"] == 3 and len(r.json["output"]) <= sp.OUTPUT_TAIL and r.json["output"].endswith("bad")


# --- one at a time -------------------------------------------------------------------------------------------------------------
def test_a_second_action_is_refused_while_one_runs(client, monkeypatch):
    started, release = threading.Event(), threading.Event()

    def slow(argv, **kw):
        started.set()
        release.wait(5)
        return subprocess.CompletedProcess(argv, 0, "done", "")
    monkeypatch.setattr(sp.subprocess, "run", slow)
    first = {}
    t = threading.Thread(target=lambda: first.update(r=post(client, {"action": "doctor"})))
    t.start()
    assert started.wait(5)
    assert post(client, {"action": "status"}).status_code == 409
    release.set()
    t.join(5)
    assert first["r"].status_code == 200
    monkeypatch.setattr(sp.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "ok", ""))
    assert post(client, {"action": "status"}).status_code == 200            # the lock was released


def test_the_lock_is_released_even_when_the_run_raises(client, monkeypatch):
    monkeypatch.setattr(sp.subprocess, "run", lambda argv, **kw: (_ for _ in ()).throw(RuntimeError("x")))
    client.application.config["PROPAGATE_EXCEPTIONS"] = False
    assert post(client, {"action": "status"}).status_code == 500
    assert not sp._lock.locked()


def test_every_action_is_logged_with_who_and_what(client, ran, caplog):
    with caplog.at_level("WARNING"):
        post(client, {"action": "status"})
        post(client, {"action": "nope"})
    text = caplog.text
    assert "START 'status'" in text and "END 'status' exit=0" in text and "refused" in text and "'nope'" in text and "@" in text


# --- status --------------------------------------------------------------------------------------------------------------------
@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(si, "STATE_FILE", tmp_path / "selfimprove.json")
    monkeypatch.setattr(si, "LOG_FILE", tmp_path / "selfimprove.log")
    monkeypatch.setattr(si, "STOP_FILE", tmp_path / "selfimprove.STOP")
    monkeypatch.setattr(sp, "UPDATE_LOG", tmp_path / "web_update.log")
    monkeypatch.setattr(sp.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 3, "inactive\n", ""))
    return tmp_path


def test_status_reports_off_by_default(client, state_dir):
    d = client.get("/selfimprove/status", environ_overrides={"REMOTE_ADDR": TAILNET}, headers={"Host": "localhost:5050"}).json
    assert d["enabled"] is False and d["kill_switch"] is False and d["gate_changed"] is False and d["in_flight"] is None
    assert d["deploys_today"] == 0 and d["deploys_max"] == si.MAX_DEPLOYS_PER_DAY and d["log"] == [] and d["update"] == {"running": False, "log": []}
    assert {a["name"] for a in d["actions"]} == set(sp.ACTIONS) and next(a for a in d["actions"] if a["name"] == "update")["confirm"] is True


def test_status_shows_on_in_flight_deploys_kill_switch_and_the_log_tail(state_dir):
    s = si.load_state()
    s.update(enabled=True, fingerprint=si.gate.fingerprint(si.APP_DIR), deploys=[time.time()],
             current={"finding": {"what": "an error"}, "branch": "selfimprove/x", "stage": "waiting", "pr": 12})
    si.save_state(s)
    si.STOP_FILE.write_text("")
    si.LOG_FILE.write_text("".join(f"line {i}\n" for i in range(100)))
    d = sp.build_status()
    assert d["enabled"] and d["kill_switch"] and d["auto_deploy_allowed"] and d["gate_changed"] is False
    assert d["deploys_today"] == 1 and d["in_flight"] == {"what": "an error", "branch": "selfimprove/x", "stage": "waiting", "pr": 12}
    assert d["log"] == [f"line {i}" for i in range(70, 100)]


def test_status_warns_when_the_gate_changed_and_when_halted(state_dir):
    s = si.load_state()
    s.update(enabled=True, fingerprint="0" * 64)
    si.save_state(s)
    d = sp.build_status()
    assert d["gate_changed"] is True and d["auto_deploy_allowed"] is False and "changed" in d["auto_deploy_problem"]
    s.update(halted={"reason": "health check failed", "at": 1})
    si.save_state(s)
    d = sp.build_status()
    assert d["halted"]["reason"] == "health check failed" and "failed deploy" in d["auto_deploy_problem"]


def test_status_includes_the_web_update_log(state_dir, monkeypatch):
    (state_dir / "web_update.log").write_text("\x1b[1;36m==> Applying\x1b[0m\n")
    monkeypatch.setattr(sp.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "active\n", ""))
    assert sp.build_status()["update"] == {"running": True, "log": ["==> Applying"]}


# --- pull requests -------------------------------------------------------------------------------------------------------------
def pr(n, branch, state, **kw):
    return {"number": n, "title": f"PR {n}", "state": state, "isDraft": False, "headRefName": branch, "createdAt": "2026-12-06T10:00:00Z",
            "mergedAt": "2026-12-06T11:00:00Z" if state == "MERGED" else None, "closedAt": None, "url": f"https://github.com/o/r/pull/{n}", **kw}


ROWS = [pr(1, "selfimprove/a", "OPEN"), pr(2, "selfimprove/b", "MERGED"), pr(3, "selfimprove/c", "CLOSED"), pr(4, "feature/x", "OPEN"),
        pr(5, "selfimprove/revert-abc", "OPEN", isDraft=True), pr(6, "fix/y", "MERGED"), pr(7, "myselfimprove/z", "OPEN")]


def test_prs_are_grouped_by_branch_and_state():
    g = sp.group_prs(ROWS)
    assert [p["number"] for p in g["waiting"]] == [1, 5] and g["waiting"][1]["draft"] is True
    assert [p["number"] for p in g["merged"]] == [2] and [p["number"] for p in g["closed"]] == [3]
    assert [p["number"] for p in g["other"]] == [4, 6, 7]                      # not a selfimprove/ branch, even if the name contains it
    assert g["merged"][0]["merged"] == "2026-12-06T11:00:00Z" and g["waiting"][0]["url"].endswith("/pull/1")


def fake_gh(monkeypatch, out="[]", code=0, err=""):
    calls = []

    def run(cmd, cwd=None, timeout=120, check=False):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, code, out, err)
    monkeypatch.setattr(si, "run", run)
    return calls


def test_the_prs_route_asks_gh_and_caches_for_a_minute(client, monkeypatch):
    calls = fake_gh(monkeypatch, json.dumps(ROWS))
    url = dict(environ_overrides={"REMOTE_ADDR": TAILNET}, headers={"Host": "localhost:5050"})
    d = client.get("/selfimprove/prs", **url).json
    assert d["ok"] and len(d["waiting"]) == 2 and calls[0][:5] == ["gh", "pr", "list", "--state", "all"] and "40" in calls[0]
    client.get("/selfimprove/prs", **url)
    assert len(calls) == 1                                                        # the second call came from the cache
    sp._pr_cache["at"] -= sp.PR_CACHE_S + 1
    client.get("/selfimprove/prs", **url)
    assert len(calls) == 2


def test_gh_failing_gives_an_empty_answer_not_an_error(client, monkeypatch):
    calls = fake_gh(monkeypatch, "", 1, "gh: not logged in")
    r = client.get("/selfimprove/prs", environ_overrides={"REMOTE_ADDR": TAILNET}, headers={"Host": "localhost:5050"})
    assert r.status_code == 200 and r.json["ok"] is False and "not logged in" in r.json["error"] and r.json["waiting"] == []
    client.get("/selfimprove/prs", environ_overrides={"REMOTE_ADDR": TAILNET}, headers={"Host": "localhost:5050"})
    assert len(calls) == 1                                                        # a failure is also held briefly: no hammering


def test_gh_failing_after_a_good_answer_keeps_the_last_list_marked_stale(monkeypatch):
    fake_gh(monkeypatch, json.dumps(ROWS))
    assert sp.pr_data(now=1000)["ok"]
    fake_gh(monkeypatch, "not json")
    d = sp.pr_data(now=1000 + sp.PR_CACHE_S + 1)
    assert d["ok"] is False and d["stale"] is True and len(d["waiting"]) == 2 and d["error"]


def test_gh_missing_is_handled(monkeypatch):
    monkeypatch.setattr(si, "run", lambda cmd, cwd=None, timeout=120, check=False: subprocess.CompletedProcess(cmd, 127, "", "FileNotFoundError: gh"))
    d = sp.pr_data(now=5)
    assert d["ok"] is False and d["other"] == []


def test_status_lists_what_was_looked_at_newest_first_with_the_reason():
    import selfimprove_page as page
    s = {"attempts": {"a": {"at": 1, "outcome": "deployed", "kind": "slow spot", "what": "x"},
                      "b": {"at": 2, "outcome": "no fix needed", "kind": "repeating error", "what": "y", "reason": "link was down"},
                      "old": {"at": 0, "outcome": "started"}}}
    out = page.recent_attempts(s)
    assert [a["id"] for a in out] == ["b", "a", "old"]
    assert out[0]["reason"] == "link was down" and out[2]["what"] == "old"
