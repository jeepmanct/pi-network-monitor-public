"""CI watch: a failed run is reported once, and the first pass after a failure says so."""
import ci_watch


def run(n, conclusion="success"):
    return {"databaseId": n, "conclusion": conclusion, "displayTitle": "Merge pull request #9", "url": "https://example.invalid/r",
            "headSha": "abcdef1234"}


def test_a_failure_is_reported_once_then_the_fix():
    state, msg = ci_watch.decide(run(1, "failure"), {})
    assert msg[0] == "Tests failed on GitHub" and "failure" in msg[1] and "abcdef1" in msg[1] and state == {"run": 1, "failing": True}
    assert ci_watch.decide(run(1, "failure"), state) == (state, None)
    state, msg = ci_watch.decide(run(2, "failure"), state)
    assert msg[0] == "Tests failed on GitHub"                                    # a new failing run is news
    state, msg = ci_watch.decide(run(3), state)
    assert msg[0] == "Tests pass again on GitHub" and state == {"run": 3, "failing": False}
    assert ci_watch.decide(run(4), state)[1] is None                            # passing as usual says nothing


def test_nothing_to_read_or_off_says_nothing(monkeypatch):
    assert ci_watch.decide(None, {"run": 1}) == ({"run": 1}, None)
    monkeypatch.setattr(ci_watch.config, "get", lambda k, d=None: "off" if k == "CI_WATCH" else d)
    monkeypatch.setattr(ci_watch, "latest_run", lambda: (_ for _ in ()).throw(AssertionError("must not run when off")))
    ci_watch.main()


def test_gh_failing_is_quiet(monkeypatch):
    monkeypatch.setattr(ci_watch.config, "get", lambda k, d=None: "on" if k == "CI_WATCH" else d)
    monkeypatch.setattr(ci_watch, "latest_run", lambda: (_ for _ in ()).throw(RuntimeError("not signed in")))
    ci_watch.main()                                                              # logs and returns; tries again next hour
