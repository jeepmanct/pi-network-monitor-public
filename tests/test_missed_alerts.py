"""The missed-alert measure and the checks that alert rules and collectors still work."""
from datetime import datetime, timezone

import alerts
import changescore
import monitor_health
import outage_diag
import review_digest
import selfcheck

DAY = datetime(2026, 11, 20).timestamp()


def outage(at, seconds=300, cause="provider", **extra):
    iso = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"start": iso(at), "end": iso(at + seconds), "seconds": seconds, "cause": cause, "network_id": "n", **extra}


def ev(t, title, kind="alert"):
    return {"t": t, "kind": kind, "title": title}


def count(outages=(), blips=(), log=()):
    return changescore.count_missed_alerts(list(outages), list(blips), list(log), DAY, DAY + 86400)


def test_a_serious_outage_nobody_heard_about_is_missed():
    assert count([outage(DAY + 3600)]) == 1
    assert count([outage(DAY + 3600, notified=True)]) == 0
    assert count([outage(DAY + 3600, seconds=60), outage(DAY + 7200, cause="route"), outage(DAY - 3600)]) == 0


def test_only_a_connection_alert_near_the_time_covers_it():
    o = [outage(DAY + 36000)]
    assert count(o, log=[ev(DAY + 36200, "Packet loss")]) == 0
    assert count(o, log=[ev(DAY + 36200, "Pi running hot")]) == 1
    assert count(o, log=[ev(DAY + 100, "Packet loss"), ev(DAY + 900, "Resolved: Packet loss", "resolved")]) == 1
    assert count(o, log=[ev(DAY + 30000, "Packet loss")]) == 0                      # still open
    assert count(o, log=[ev(DAY + 100, "Packet loss")]) == 1                        # never resolved, but too old to count


def test_a_drop_burst_counts_once_and_not_beside_its_outage():
    blips = [{"t": DAY + 3600 + 30 * i, "seconds": 10, "target": "internet", "where": "upstream", "confirmed": True} for i in range(8)]
    assert count(blips=blips) == 1
    assert count(blips=blips[:3]) == 0
    assert count([outage(DAY + 3600)], blips) == 1
    assert count(blips=[{**b, "confirmed": False} for b in blips]) == 0


def test_outage_message_is_recorded():
    start = datetime(2026, 11, 20, 12, 0)
    entry = outage_diag.finish(start, datetime(2026, 11, 20, 12, 5), 300, network_id="n")
    outage_diag.mark_notified(entry, True)
    assert outage_diag.load_log()[-1]["notified"] is True


def rule(**extra):
    return {"id": "packet_loss", "name": "Packet loss", "measurement": "packet_loss_percent", "enabled": True, "network": True, **extra}


def rules_found(h, arriving=5, r=None, now=1_000_000):
    found = selfcheck.check_rules(lambda q: [{"n": arriving}], "n", now, [r or rule()], {"_network": "n", "packet_loss": h})
    return [p["id"] for p in found]


def test_failing_and_silent_rules_are_reported():
    now = 1_000_000
    old = now - 3 * 86400
    assert rules_found({"first": old, "tried": now, "ok": now - 7 * 3600}) == ["rule_failing_packet_loss"]
    assert rules_found({"first": old, "tried": now, "ok": now}) == ["rule_silent_packet_loss"]
    assert rules_found({"first": old, "tried": now, "ok": now}, arriving=0) == []
    assert rules_found({"first": old, "tried": now, "ok": now, "value": now - 60}) == []
    assert rules_found({"first": now - 3600, "tried": now}) == []
    assert rules_found({"first": old, "tried": now - 7200}) == []
    assert rules_found({"first": old, "tried": now, "ok": now}, r=rule(type="baseline")) == []
    assert rules_found({"first": old, "tried": now}, r=rule(enabled=False)) == []


def test_alert_run_records_rule_health(monkeypatch):
    def query(sql):
        if "packet_loss_percent" in sql:
            raise ValueError("broken")
        return [{"v": 1, "time": 0}]
    monkeypatch.setattr(alerts, "uptime_seconds", lambda: 10 ** 6)
    alerts.run(query=query, send=lambda *a: [], now_ts=1000, watch_checks=lambda *a: [])
    health = selfcheck.load_rule_health()
    assert health["packet_loss"] == {"first": 1000, "tried": 1000}
    assert health["high_latency"]["value"] == 1000 and "bufferbloat" not in health


def test_stopped_collectors_and_impossible_values():
    now = 1_000_000
    def q(sql):
        if "last(" in sql:
            return [{"time": now - 3600 * 2, "v": 1}] if "FROM cpu_temp_c" in sql else []
        return [{"lo": -5, "hi": 40}] if "FROM ping_latency_ms" in sql else []
    assert [p["id"] for p in selfcheck.check_collectors(q, "1=1", now)] == ["stale_cpu_temp_c", "bad_value_ping_latency_ms"]


def test_health_page_summary_survives_a_damaged_file():
    state = lambda **h: monitor_health.rule_state({"first": 0, "tried": 100_000, **h}, 100_000)
    assert state(ok=100_000, value=100_000) == "working"
    assert state(ok=100_000) == "no_data"
    assert state(ok=99_000, value=99_000) == "failing"          # the latest run raised
    assert monitor_health.rule_state(None, 100_000) == "not_checked"
    changescore.CHANGES_FILE.write_text("not json")
    out = monitor_health.summary()
    assert out["unavailable"] == ["changes"] and out["changes"] is None
    assert len(out["missed_alerts"]) == monitor_health.DAYS and out["digest"] is None and out["selfcheck"] is None


def test_new_problem_ids_reach_the_digest_without_typed_names():
    safe = lambda i: review_digest.safe_problem_id(i, set())
    for i in ("stale_cpu_temp_c", "bad_value_service_up", "rule_failing_packet_loss", "rule_silent_speed_anomaly", "check_alert rules"):
        assert safe(i) == i
    assert safe("rule_failing_service:my_nas") == "rule_failing_other_rule"
    assert safe("stale_something") == "unrecognised_problem"
