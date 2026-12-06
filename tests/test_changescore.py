"""Scoring whether a change to the monitor helped."""
from datetime import date, timedelta

import pytest

import changescore

DAY = date(2026, 3, 20)


def figures(before, after, measure="false_alerts"):
    out = {(DAY - timedelta(days=i + 1)).isoformat(): {measure: v} for i, v in enumerate(before)}
    out.update({(DAY + timedelta(days=i + 1)).isoformat(): {measure: v} for i, v in enumerate(after)})
    return out


def test_only_quickly_cleared_alerts_count_as_false():
    e = lambda t, kind, title: {"t": t, "kind": kind, "title": title}
    log = [e(100, "alert", "A"), e(300, "resolved", "Resolved: A"),                                        # fast
           e(1000, "alert", "B"), e(1500, "alert", "Still: B"), e(5000, "resolved", "Resolved: B"),         # long
           e(9000, "alert", "C"),                                                                          # still open
           e(90000, "alert", "A"), e(90060, "resolved", "Resolved: A")]                                    # another day
    assert changescore.count_false_alerts(log, 0, 86400) == 1


def test_verdicts():
    j = lambda b, a: changescore.judge(figures(b, a), "false_alerts", DAY)["verdict"]
    assert j([5, 6, 4, 5, 7, 5, 6, 4, 5, 6, 5, 5], [1, 0, 2, 1, 1, 0, 1, 2, 1, 0, 1, 1]) == "better"
    assert j([1] * 12, [4] * 12) == "worse"
    assert j([0, 9, 1, 8, 0, 9, 1, 8, 0, 9, 1, 8], [1, 8, 0, 9, 1, 8, 0, 7, 1, 8, 0, 9]) == "no clear difference"
    assert j([2.0] * 12, [1.8] * 12) == "no clear difference"                  # too small to matter
    assert j([5] * 9, [0] * 14) == "not enough data"


def test_the_day_of_the_change_is_left_out():
    m = figures([1] * 14, [1] * 14)
    m[DAY.isoformat()] = {"false_alerts": 500}
    r = changescore.judge(m, "false_alerts", DAY)
    assert (r["days_before"], r["days_after"], r["before"], r["after"]) == (14, 14, 1, 1)


def test_scored_once_and_only_when_complete(monkeypatch):
    noted = []
    monkeypatch.setattr(changescore.events, "record", lambda *a, **k: noted.append(a))
    changescore.add("Quieter alerts", ["false_alerts"], DAY.isoformat())
    changescore._write(changescore.METRICS_FILE, figures([6] * 14, [1] * 14))
    assert changescore.score_due(DAY + timedelta(days=14)) == []
    assert len(changescore.score_due(DAY + timedelta(days=15))) == 1
    assert noted[0][1] == "Change score: Quieter alerts: better"
    assert changescore.score_due(DAY + timedelta(days=16)) == [] and len(noted) == 1
    assert "better" in changescore.listing()


def test_close_changes_are_named(monkeypatch):
    monkeypatch.setattr(changescore.events, "record", lambda *a, **k: None)
    changescore.add("First", ["false_alerts"], DAY.isoformat())
    changescore.add("Second", ["false_alerts"], (DAY + timedelta(days=3)).isoformat())
    assert changescore.score_due(DAY + timedelta(days=15))[0]["shared_with"] == ["Second"]


@pytest.mark.parametrize("title, measures, day", [("", ["false_alerts"], None), ("x", [], None), ("x", ["outages"], None),
                                                  ("x", ["false_alerts"], "2999-01-01"), ("x", ["false_alerts"], "soon")])
def test_bad_entries_are_refused(title, measures, day):
    with pytest.raises(ValueError):
        changescore.add(title, measures, day)


def test_figures_are_saved_once_and_unknowns_left_blank(monkeypatch):
    start = changescore._bounds(DAY - timedelta(days=2))[0]
    monkeypatch.setattr(changescore.events, "_load", lambda: [{"t": start, "kind": "blip", "title": "x"}])
    query = lambda sql: [{"n": 15}] * 94 + [{"n": 0}] * 2
    changescore.collect([{"id": "failed_a.service"}, {"id": "data_gaps"}], DAY, query)
    changescore.collect([], DAY, query)                                              # a second run changes nothing today
    m = changescore._read(changescore.METRICS_FILE, {})
    assert m[DAY.isoformat()] == {"failed_services": 1, "checks_not_run": 0, "selfcheck_problems": 1}
    assert m[(DAY - timedelta(days=1)).isoformat()] == {"false_alerts": 0, "data_gap_minutes": 30}
    assert "false_alerts" not in m[(DAY - timedelta(days=5)).isoformat()]             # older than the event log


def test_a_check_that_did_not_run_leaves_figures_blank():
    changescore.collect([{"id": "check_services"}], DAY, lambda sql: [])
    assert changescore._read(changescore.METRICS_FILE, {}) == {DAY.isoformat(): {"checks_not_run": 1}}


def test_a_damaged_history_is_not_overwritten():
    changescore.CHANGES_FILE.write_text("{broken")
    with pytest.raises(ValueError):
        changescore.add("x", ["false_alerts"])
    assert changescore.CHANGES_FILE.read_text() == "{broken"
