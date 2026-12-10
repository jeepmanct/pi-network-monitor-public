"""The daily self-check, and only watching a provider hop that really answers pings."""
import json
from types import SimpleNamespace

import blipmon
import selfcheck


def test_a_hop_that_ignores_pings_is_not_watched(tmp_path, monkeypatch):
    monkeypatch.setattr(blipmon.config, "DATA_DIR", tmp_path)
    (tmp_path / "path_snapshot.json").write_text(json.dumps({"hops": [{"ip": "192.168.1.1", "loss": 0}, {"ip": "10.0.0.1", "loss": 0},
                                                                      {"ip": "10.0.0.2", "loss": 0}]}))
    assert blipmon.isp_hop("n", "192.168.1.1", answers=lambda ip: ip == "10.0.0.2") == "10.0.0.2"
    assert blipmon.isp_hop("n", "192.168.1.1", answers=lambda ip: False) is None


def test_hop_must_answer_four_of_five_and_is_retested_later():
    blipmon._hop_cache.clear()
    replies = iter([4, 3, 5])
    run = lambda *a, **k: SimpleNamespace(stdout=f"5 packets transmitted, {next(replies)} received, 20% packet loss")
    assert blipmon.hop_answers("10.9.9.9", now=1000, run=run) is True
    assert blipmon.hop_answers("10.9.9.9", now=1100, run=run) is True            # remembered, no new ping
    assert blipmon.hop_answers("10.9.9.9", now=1000 + blipmon.HOP_RECHECK_S, run=run) is False
    blipmon._hop_cache.clear()


def test_without_a_measurable_hop_drops_are_marked_beyond_the_router():
    gw, net = blipmon.Tracker("gateway"), blipmon.Tracker("internet")
    assert blipmon.attribute({"gateway": gw, "internet": net}, 100, 2) == "upstream"
    assert not blipmon.credible_loss(99.0, 3.0)
    assert blipmon.credible_loss(99.0, 98.0) and blipmon.credible_loss(2.0, 1.0) and blipmon.credible_loss(None, 1.0)


def test_a_target_is_only_dead_if_others_answered():
    def q(values):
        return lambda sql: [{"v": next(v for t, v in values.items() if f"target = '{t}'" in sql)}]
    found = selfcheck.check_targets(q({"gateway": 0.1, "isp": 99.0, "internet": 2.0, "internet2": 1.0}), "1=1")
    assert [p["id"] for p in found] == ["dead_target_isp"]
    assert selfcheck.check_targets(q({"gateway": 100.0, "isp": 100.0, "internet": 100.0, "internet2": 100.0}), "1=1") == []


def test_drop_log_is_flagged_only_when_full_and_short():
    now = 100 * 86400
    blips = [{"t": now - 5 * 86400 + i} for i in range(95)]
    assert selfcheck.check_logs(blips, now, cap=100)[0]["id"] == "drop_log_full"
    assert selfcheck.check_logs(blips[:50], now, cap=100) == []
    assert selfcheck.check_logs([{"t": 0}] + blips, now, cap=100) == []              # already reaches back far enough


def test_stale_data_and_gaps_are_reported():
    now = 1_000_000
    def q(sql):
        if "count(value)" in sql:
            return [{"n": 15}] * 40 + [{"n": 0}] * 6 + [{"n": 15}] * 50
        return [] if "FROM weather" in sql else [{"time": now - 60}]
    assert [p["id"] for p in selfcheck.check_data(q, "1=1", now)] == ["stale_weather", "data_gaps"]


def test_time_before_a_new_network_first_reading_is_not_a_gap():
    now = 1_000_000
    first = now - 20 * 900                                                          # the network id first seen 20 buckets ago
    def q(sql):
        if "first(value)" in sql:
            return [{"time": first}]
        if "count(value)" in sql:
            return [{"time": now - (46 - i) * 900, "n": 0 if now - (46 - i) * 900 < first else 15} for i in range(46)]
        return [] if "FROM weather" in sql else [{"time": now - 60}]
    assert [p["id"] for p in selfcheck.check_data(q, "1=1", now)] == ["stale_weather"]


def test_stopped_and_failed_services_are_listed_once():
    found = selfcheck.check_services({"a.service": "active", "b.service": "inactive", "c.service": "failed"}, ["c.service", "d.service"])
    assert [p["id"] for p in found] == ["stopped_b.service", "failed_c.service", "failed_d.service"]


def test_only_new_problems_are_announced(tmp_path, monkeypatch):
    sent, noted = [], []
    monkeypatch.setattr(selfcheck, "RESULT_FILE", tmp_path / "selfcheck.json")
    monkeypatch.setattr(selfcheck.alerts, "deliver", lambda *a: sent.append(a) or [])
    monkeypatch.setattr(selfcheck.events, "record", lambda *a, **k: noted.append(a))
    a, b = {"id": "a", "text": "A"}, {"id": "b", "text": "B"}
    assert selfcheck.report([a]) == [a]
    assert selfcheck.report([a]) == [] and len(sent) == 1                            # still there: not repeated
    assert selfcheck.report([a, b]) == [b] and sent[-1][1] == "B" and len(noted) == 2
    assert selfcheck.report([]) == [] and selfcheck.load_result()["problems"] == []


def test_a_check_that_cannot_run_is_not_a_pass(monkeypatch):
    monkeypatch.setattr(selfcheck, "unit_states", lambda u: {})
    monkeypatch.setattr(selfcheck, "failed_units", lambda: [])
    monkeypatch.setattr(selfcheck.blipmon, "load_blips", lambda: [])
    def broken(sql):
        raise OSError("database down")
    assert {p["id"] for p in selfcheck.run_checks(net_id="n", query=broken)} == {"check_ping targets", "check_recorded data", "check_collectors"}


def test_old_first_hop_readings_are_left_out_once_marked(tmp_path, monkeypatch):
    monkeypatch.setattr(blipmon.config, "DATA_DIR", tmp_path)
    assert blipmon.segment_clause("isp") == ""
    (tmp_path / "isp_valid_since").write_text("1795734960\n")
    assert blipmon.segment_clause("isp") == " AND time >= 1795734960s" and blipmon.segment_clause("internet") == ""


def test_a_stray_lost_ping_does_not_blame_the_router_or_first_hop_for_a_long_drop():
    gw, isp = blipmon.Tracker("gateway"), blipmon.Tracker("isp")
    trackers = {"gateway": gw, "isp": isp, "internet": blipmon.Tracker("internet")}
    gw.loss(100)
    isp.loss(150)
    assert blipmon.attribute(trackers, 100, 166) == "beyond"
    for t in range(1000, 1100):
        isp.loss(t)
    gw.loss(1050)
    assert blipmon.attribute(trackers, 1000, 100) == "isp"
    for t in range(2000, 2060):
        gw.loss(t)
    assert blipmon.attribute(trackers, 2000, 100) == "gateway"


def test_a_very_long_router_outage_is_still_blamed_on_the_router():
    gw = blipmon.Tracker("gateway")
    for t in range(0, 5000):
        gw.loss(t)
    assert blipmon.attribute({"gateway": gw}, 0, 5000) == "gateway"
