"""Short drops: listed on the Outage Summary beside the outages, never counted as outages."""
import time
from datetime import datetime, timezone

import pytest

import blipmon
import outage_diag
import outage_summary
import share

NET = "net-test0001"
NOW = datetime(2026, 12, 11, 12, 0).timestamp()
T = NOW - 3600


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def blip(t=T, seconds=9, where="isp", **extra):
    return {"t": t, "seconds": seconds, "target": "internet", "where": where, "network_id": NET, "confirmed": True, "felt": True, **extra}


def outage(start, end, net=NET):
    return {"network_id": net, "start": iso(start), "end": iso(end), "seconds": round(end - start), "cause": "provider"}


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(outage_diag, "LOG_FILE", tmp_path / "outage_log.json")
    monkeypatch.setattr(outage_diag, "CURRENT", tmp_path / "current.json")
    monkeypatch.setattr(blipmon, "BLIPS_FILE", tmp_path / "blips.json")
    return lambda outages=(): outage_diag._write(outage_diag.LOG_FILE, list(outages))


def found(*blips, since=0):
    return outage_summary.short_drops(list(blips), since, NOW)


@pytest.mark.parametrize("kw, listed", [
    ({}, True),
    ({"seconds": 5}, True), ({"seconds": 4}, False),
    ({"where": "beyond"}, True), ({"where": "upstream"}, True),
    ({"where": "gateway"}, False), ({"where": "unknown"}, False),
    ({"confirmed": False}, False), ({"felt": False}, False),
    ({"confirmed": None}, True),                          # no second destination configured
    ({"felt": None}, True),                               # no connection test recorded
    ({"target": "gateway"}, False),
])
def test_what_qualifies(data, kw, listed):
    data()
    assert bool(found(blip(**kw))) is listed


def test_older_records_without_the_test_fields_count_and_say_what_was_not_tested(data):
    data()
    old = blip()
    del old["confirmed"], old["felt"]
    [d] = found(old)
    assert "not tested" in d["detail"] and "second destination" not in d["detail"]


def test_a_drop_an_outage_covers_is_not_listed_twice(data):
    data([outage(T, T + 60, net="net-elsewhere")])
    assert not found(blip(T + 10)) and not found(blip(T - 40))                      # inside it; just before it was noticed
    assert not found(blip(T + 55, seconds=20))                                      # runs past its end
    assert found(blip(T - 80)) and found(blip(T + 61))


def test_the_outage_in_progress_covers_its_drops(data):
    data()
    outage_diag.record_check({"cause": "provider"}, now=T)
    assert not found(blip(T - 30), blip(T + 100)) and found(blip(T - 200))


def test_nothing_before_the_start_day(data):
    data()
    first = datetime(2026, 12, 8).timestamp()
    assert [d["start_ts"] for d in found(blip(first - 100), blip(first + 100))] == [first + 100]


def test_nothing_older_than_a_full_outage_log(data, monkeypatch):
    """Entries that fell off the log must not turn their drops into short drops."""
    monkeypatch.setattr(outage_diag, "LOG_MAX", 2)
    data([outage(T - 5000, T - 4900), outage(T - 3000, T - 2900)])
    assert [d["start_ts"] for d in found(blip(T - 6000), blip(T - 4000))] == [T - 4000]


@pytest.mark.parametrize("move, name", [("", "router"), ("2026-12-08T16:06", "modem")])
def test_where_it_broke_names_the_gateway(data, monkeypatch, move, name):
    data()
    real = outage_summary.config.get
    monkeypatch.setattr(outage_summary.config, "get", lambda k, d="": move if k == "MODEM_MOVE_AT" else real(k, d))
    [d] = found(blip(where="beyond"))
    assert d["where_label"] == f"past the {name}" and d["detail"].startswith(f"Your {name} ")


def test_build_keeps_outage_figures_the_same_and_reports_leave_short_drops_out(data):
    now = time.time()
    outage_summary.SHORT_SINCE, was = "2000-01-01", outage_summary.SHORT_SINCE
    try:
        data([outage(now - 7200, now - 7100)])
        before = outage_summary.build(7, NET, now=now)
        blipmon.log_blips([blip(now - 7190), blip(now - 3000, seconds=12), blip(now - 9 * 86400)])
        after = outage_summary.build(7, NET, now=now)
    finally:
        outage_summary.SHORT_SINCE = was
    for key in ("count", "total_seconds", "longest_seconds", "quiet_days", "episodes"):
        assert after[key] == before[key]
    assert [d["count"] for d in after["day_list"]] == [1]
    assert (after["short_drops"]["count"], after["short_drops"]["total_seconds"]) == (1, 12)
    assert "short_drops" not in share.sanitize(after)
    assert outage_summary.digest(after)["total_outages"] == 1
