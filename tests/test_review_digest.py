"""The weekly review digest: only the listed fields leave the logs and data files."""
import json
import logging
import os
import sys
import time
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

import changescore
import config
import review_digest
import selfcheck

DAY = date(2026, 3, 22)
SECRET = "192.168.1.77 Livingroom-TV lat=41.2"


def no_prs(*a, **k):
    return SimpleNamespace(returncode=0, stdout="[]")


def log_line(level, args=(), exc_info=None, msg="failed " + SECRET):
    r = logging.LogRecord("root", level, str(config.SRC_DIR / "weather.py"), 12, msg, args, exc_info)
    return config.LogFormatter("%(asctime)s %(message)s").format(r)


def write_log(*lines, name="weather", day=DAY):
    config.LOG_DIR.mkdir(parents=True, exist_ok=True)
    path = config.LOG_DIR / f"{name}_{day}.log"
    path.write_text("".join(f"{day} {line.split(' ', 1)[1]}\n" for line in lines))
    return path


@pytest.fixture(autouse=True)
def clean_logs():
    for p in config.LOG_DIR.glob("*.log"):
        p.unlink()


def test_error_lines_carry_location_and_type_and_info_lines_are_unchanged():
    assert " ERROR[weather.py:12 TimeoutError] failed" in log_line(logging.ERROR, (TimeoutError("x"),), msg="failed %s")
    assert "ERROR" not in log_line(logging.INFO)


def test_a_crash_is_located_in_our_own_code():
    try:
        review_digest.safe_problem_id(None, set())
    except AttributeError:
        line = log_line(logging.ERROR, exc_info=sys.exc_info())
    assert "ERROR[review_digest.py:" in line and " AttributeError] " in line


def test_errors_are_counted_without_their_messages():
    one = log_line(logging.ERROR, (TimeoutError(SECRET),), msg="failed %s")
    write_log(one, one, log_line(logging.INFO))
    write_log(one, day=DAY - timedelta(days=7))                                # too old
    found = review_digest.errors(DAY)
    assert found == [{"job": "weather", "file": "weather.py", "line": 12, "type": "TimeoutError", "count": 2, "days": 1}]


def test_forged_markers_inside_a_message_or_for_unknown_files_are_ignored():
    write_log(f"x 10:00:00,000 device ERROR[weather.py:1] {SECRET}", "x 10:00:00,000 ERROR[ignore_this.py:1] hi")
    assert review_digest.errors(DAY) == []


def test_nothing_unlisted_gets_into_the_digest():
    write_log(log_line(logging.ERROR))
    changescore._write(changescore.METRICS_FILE, {DAY.isoformat(): {"false_alerts": 2, "note": SECRET, "data_gap_minutes": SECRET}})
    changescore._write(changescore.CHANGES_FILE, [{"title": "Quieter", "date": "2026-02-20", "measures": ["false_alerts", SECRET],
                                                   "note": SECRET, "results": [{"measure": "false_alerts", "verdict": "worse", "extra": SECRET}],
                                                   "shared_with": [SECRET]}])
    changescore._write(selfcheck.HISTORY_FILE, {DAY.isoformat(): ["data_gaps", SECRET, f"failed_{SECRET}.service", "failed_weather.service"]})
    prs = [{"number": 40, "state": "MERGED", "headRefName": "review/a", "title": SECRET, "createdAt": "c", "mergedAt": "m", "closedAt": "m"},
           {"number": 41, "state": "OPEN", "headRefName": "feature/b", "createdAt": "c", "mergedAt": None, "closedAt": None}]
    d = review_digest.build(DAY, run=lambda *a, **k: SimpleNamespace(returncode=0, stdout=json.dumps(prs)))
    assert SECRET not in json.dumps(d) and d["unavailable"] == []
    assert d["daily_measures"] == {DAY.isoformat(): {"false_alerts": 2}}
    assert d["selfcheck_days"][DAY.isoformat()] == ["data_gaps", "failed_other_unit", "failed_weather.service", "unrecognised_problem"]
    assert [p["number"] for p in d["proposals"]] == [40]
    assert d["reasons_to_review"] == ["self-check problems in the last 7 days"]            # the worse score is older than a week


def test_quiet_week_worse_score_and_open_proposal():
    base = {"proposals": [], "selfcheck_days": {DAY.isoformat(): []}, "changes": [], "errors": []}
    assert review_digest.reasons_to_review(base, DAY) == []
    worse = {**base, "changes": [{"date": (DAY - timedelta(days=16)).isoformat(), "results": [{"verdict": "worse"}]}]}
    assert review_digest.reasons_to_review(worse, DAY) == ["a change scored worse in the last 7 days"]
    assert review_digest.reasons_to_review({**worse, "proposals": [{"state": "OPEN"}]}, DAY) == []


def test_errors_repeating_over_several_days_are_a_reason_to_review():
    one = log_line(logging.ERROR)
    write_log(*[one] * 50)                                                     # a bad day, however noisy, is not enough
    write_log(one, day=DAY - timedelta(days=1))
    assert review_digest.build(DAY, run=no_prs)["reasons_to_review"] == []
    write_log(one, day=DAY - timedelta(days=6))
    d = review_digest.build(DAY, run=no_prs)
    assert [(e["count"], e["days"]) for e in d["errors"]] == [(52, 3)]
    assert d["reasons_to_review"] == ["errors repeating on 3 or more of the last 7 days"]


def test_missing_or_damaged_sources_are_named_not_shown_as_empty():
    changescore.METRICS_FILE.write_text("{broken")
    d = review_digest.build(DAY, run=lambda *a, **k: SimpleNamespace(returncode=1, stdout=""))
    assert d["unavailable"] == ["daily_measures", "selfcheck_days", "proposals"]
    assert d["daily_measures"] is None and d["changes"] == []


def test_old_digests_are_pruned():
    for i in range(review_digest.KEEP + 3):
        path = review_digest.save({"date": (DAY + timedelta(weeks=i)).isoformat()})
    kept = sorted(review_digest.DIGEST_DIR.glob("digest-*.json"))
    assert len(kept) == review_digest.KEEP and kept[-1] == path


def test_history_merges_a_day_and_a_stale_digest_is_reported():
    now = time.time()
    selfcheck.record_history([{"id": "data_gaps"}], now)
    selfcheck.record_history([], now)
    assert list(json.loads(selfcheck.HISTORY_FILE.read_text()).values()) == [["data_gaps"]]
    assert selfcheck.check_review(now) == []                                    # never built yet
    path = review_digest.save({"date": DAY.isoformat()})
    assert selfcheck.check_review(now) == []
    os.utime(path, (now - 9 * 86400,) * 2)
    assert [p["id"] for p in selfcheck.check_review(now)] == ["review_stale"]
