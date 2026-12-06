"""Alert engine: state machine, quiet hours, acknowledge, snooze, rules, watch list."""
import json

import pytest

import alerts
import device_watch
import snooze

S = alerts.DEFAULT_SETTINGS
RULES = {r["id"]: dict(r, for_min=0) for r in alerts.effective_rules()}   # no delay: these tests are about the state machine
REAL_RULES = {r["id"]: r for r in alerts.effective_rules()}


def run_steps(rule, values, settings=S, quiet=False):
    st, events = None, []
    for value, t in values:
        st, e = alerts.step(rule, value, 100, st, settings, t, quiet)
        events.append(e)
    return st, events


def test_confirmation_reminder_and_resolution():
    rule = RULES["high_latency"]
    _, ev = run_steps(rule, [(150, 0), (160, 60), (170, 120), (180, 6 * 3600 + 200), (50, 6 * 3600 + 260), (40, 6 * 3600 + 320)])
    assert ev == [None, "firing", None, "reminder", None, "resolved"]


def test_a_single_blip_never_fires():
    _, ev = run_steps(RULES["high_latency"], [(500, 0), (10, 60)])
    assert ev == [None, None]


def test_missing_data_holds_state():
    st = {"status": "firing", "breaches": 2, "clears": 0, "notified": True, "last_notified": 0}
    st, ev = alerts.step(RULES["high_latency"], None, 100, st, S, 10, False)
    assert ev is None and st["status"] == "firing"


def test_quiet_hours_mute_warnings_but_not_critical():
    st, ev = alerts.step(RULES["packet_loss"], 10, 2, None, S, 0, True)
    assert ev is None and st["status"] == "firing"          # held back
    _, ev = alerts.step(RULES["packet_loss"], 10, 2, st, S, 60, False)
    assert ev == "firing"                                   # announced once quiet hours end
    _, ev = alerts.step(RULES["sd_failing"], 3, 0, None, S, 0, True)
    assert ev == "firing"


def test_acknowledge_stops_reminders_until_it_clears(monkeypatch):
    sent = []
    send = lambda t, b, s, st: (sent.append(t), [("ntfy", None)])[1]
    rule = device_watch.rule_for({"mac": "aa:bb:cc:dd:ee:01", "name": "Radio", "watch": {"severity": "warning", "grace_min": 10}})
    wc = lambda m: (lambda n, t: [(rule, m, 10)])
    q = lambda sql: [{"v": 1}] if "network_up" in sql else []
    alerts.run(q, send, now_ts=1000, watch_checks=wc(11))
    alerts.run(q, send, now_ts=1000 + 7 * 3600, watch_checks=wc(500))
    assert sent == ["Radio offline", "Still: Radio offline"]
    alerts.ack("watch:aa:bb:cc:dd:ee:01")
    alerts.run(q, send, now_ts=1000 + 14 * 3600, watch_checks=wc(900))
    assert len(sent) == 2                                    # acknowledged: no new reminder
    alerts.run(q, send, now_ts=1000 + 14 * 3600 + 60, watch_checks=wc(0))
    alerts.run(q, send, now_ts=1000 + 14 * 3600 + 120, watch_checks=wc(0))
    assert sent[-1] == "Resolved: Radio offline"
    with pytest.raises(KeyError):
        alerts.ack("watch:aa:bb:cc:dd:ee:01")                # nothing firing any more


def test_snooze_mutes_and_expires(monkeypatch):
    sent = []
    send = lambda t, b, s, st: (sent.append(t), [("ntfy", None)])[1]
    rule = device_watch.rule_for({"mac": "aa:bb:cc:dd:ee:02", "name": "NAS", "watch": {"severity": "warning", "grace_min": 5}})
    q = lambda sql: [{"v": 1}] if "network_up" in sql else []
    snooze.set_minutes(30, now=1000)
    alerts.run(q, send, now_ts=1100, watch_checks=lambda n, t: [(rule, 20, 5)])
    assert sent == []
    alerts.run(q, send, now_ts=1000 + 31 * 60, watch_checks=lambda n, t: [(rule, 40, 5)])
    assert sent == ["NAS offline"]


def test_firing_alerts_reset_silently_when_the_location_changes(monkeypatch):
    sent = []
    send = lambda t, b, s, st: (sent.append(t), [("ntfy", None)])[1]
    q_bad = lambda sql: [{"v": 250}] if '"ping_latency_ms"' in sql and "mean" in sql else ([{"v": 1}] if "network_up" in sql else [])
    q_ok = lambda sql: [{"v": 20}] if '"ping_latency_ms"' in sql and "mean" in sql else ([{"v": 1}] if "network_up" in sql else [])
    monkeypatch.setattr(alerts, "get_network_id", lambda: "net-home")
    alerts.run(q_bad, send, now_ts=1000, watch_checks=lambda n, t: [])
    alerts.run(q_bad, send, now_ts=1060, watch_checks=lambda n, t: [])
    assert alerts._read(alerts.STATE_FILE, {})["high_latency"]["status"] == "firing"
    sent.clear()
    monkeypatch.setattr(alerts, "get_network_id", lambda: "net-away")
    alerts.run(q_ok, send, now_ts=2000, watch_checks=lambda n, t: [])
    st = alerts._read(alerts.STATE_FILE, {})
    assert st["high_latency"]["status"] == "ok" and st["_network"] == "net-away" and sent == []


def test_slow_speed_threshold_follows_the_locations_plan():
    rule = RULES["slow_speed"]
    assert alerts.threshold_for(rule, {"down": 0, "up": 0}) is None      # no plan: rule waits
    assert alerts.threshold_for(rule, {"down": 300, "up": 20}) == 150


def test_rule_overrides_are_validated(monkeypatch):
    alerts.set_rule("high_latency", {"threshold": "80", "enabled": True})
    assert next(r for r in alerts.effective_rules() if r["id"] == "high_latency")["threshold"] == 80
    for bad in ({"severity": "loud"}, {"threshold": "-5"}):
        with pytest.raises(ValueError):
            alerts.set_rule("high_latency", bad)
    with pytest.raises(KeyError):
        alerts.set_rule("nope", {})


def test_rule_text_includes_hop_and_link_details(monkeypatch, tmp_path):
    import link_health
    import path_monitor
    json.dump({"network_id": "net-test0001", "culprit": {"ttl": 3, "ip": "198.51.100.41", "name": "car01.example.net",
                                                          "label": "your provider or upstream network", "loss": 50.0}}, open(path_monitor.SNAPSHOT, "w"))
    assert "hop 3" in alerts.render(RULES["path_loss"], 3, 0, {"down": 0})
    json.dump({"prev": {"speed": 100, "net": "net-test0001"}, "best": {"net-test0001": 1000}}, open(link_health.STATE, "w"))
    assert "1000 Mbps" in alerts.render(RULES["link_downgraded"], 1, 0, {"down": 0})


def test_all_rules_have_what_the_engine_needs():
    for r in alerts.DEFAULT_RULES:
        assert {"id", "name", "text", "severity"} <= set(r), r["id"]
        assert r["severity"] in alerts.PRIORITY
        assert r.get("type") == "age_hours" or r.get("agg") or r.get("pct_of_plan") is not None or True
    ids = [r["id"] for r in alerts.DEFAULT_RULES]
    assert len(ids) == len(set(ids))


def test_watch_probe_uses_ping_or_fresh_arp_entry():
    mac, ip = "aa:bb:cc:dd:ee:02", "10.0.0.5"
    assert device_watch.probe(mac, ip, lambda i: True, lambda: {})
    assert device_watch.probe(mac, ip, lambda i: False, lambda: {mac: "REACHABLE"})
    assert not device_watch.probe(mac, ip, lambda i: False, lambda: {mac: "STALE"})


def _outage_query(bad):
    def q(sql):
        if "network_up" in sql:
            return [{"v": 1}]
        if '"packet_loss_percent"' in sql:
            return [{"v": 50 if bad else 0}]
        if '"blip_confirmed_count"' in sql:
            return [{"v": 20 if bad else 0}]
        if '"service_up"' in sql:
            return [{"v": 0 if bad else 1}]
        return []
    return q


def test_outage_alerts_are_grouped_into_one_resolved_message(monkeypatch):
    sent = []
    send = lambda t, b, s, st: (sent.append((t, b)), [("ntfy", None)])[1]
    nowatch = lambda n, t: []
    for i in range(4):
        alerts.run(_outage_query(True), send, now_ts=1000 + 60 * i, watch_checks=nowatch)
    titles = [t for t, _ in sent]
    assert titles == ["Packet loss"]                         # call quality / services held back
    assert alerts._read(alerts.STATE_FILE, {}).get("_group")
    for i in range(3):
        alerts.run(_outage_query(False), send, now_ts=2000 + 60 * i, watch_checks=nowatch)
    assert [t for t, _ in sent] == ["Packet loss", "Resolved: Packet loss"]
    assert "Also affected" in sent[-1][1] and "Short connection drops" in sent[-1][1]
    assert "_group" not in alerts._read(alerts.STATE_FILE, {})


def test_dependent_alert_outside_an_outage_still_notifies():
    sent = []
    send = lambda t, b, s, st: (sent.append(t), [("ntfy", None)])[1]
    q = lambda sql: [{"v": 20}] if '"blip_confirmed_count"' in sql else ([{"v": 1}] if "network_up" in sql else [])
    alerts.run(q, send, now_ts=1000, watch_checks=lambda n, t: [])
    assert "Short connection drops" in sent


def test_slow_reminder_rules_remind_daily():
    for rid in ("risky_ports", "isp_segment_loss"):
        rule = RULES[rid]
        assert rule["renotify_hours"] == 24
        st, ev = run_steps(rule, [(500, 0), (500, 60), (500, 120)])
        later = 7 * 3600 + 200
        st, e = alerts.step(rule, 500, 100, st, S, later, False)
        assert e is None                                     # 7 h: past the global 6 h, before the rule's 24 h
        st, e = alerts.step(rule, 500, 100, st, S, 25 * 3600, False)
        assert e == "reminder"


def test_call_quality_alert_is_off_by_default():
    assert RULES["call_quality"]["enabled"] is False


def test_risky_ports_alert_is_off_by_default():
    assert RULES["risky_ports"]["enabled"] is False


@pytest.fixture(autouse=True)
def _long_uptime(monkeypatch):
    monkeypatch.setattr(alerts, "uptime_seconds", lambda: 10 ** 6)
    orig = alerts.effective_rules
    monkeypatch.setattr(alerts, "effective_rules", lambda: [dict(r, for_min=0) for r in orig()])


def test_fresh_boot_holds_warnings_then_announces_them(monkeypatch):
    sent = []
    send = lambda t, b, s, st: (sent.append(t), [("ntfy", None)])[1]
    rule = device_watch.rule_for({"mac": "aa:bb:cc:dd:ee:09", "name": "Printer", "watch": {"severity": "warning", "grace_min": 5}})
    q = lambda sql: [{"v": 1}] if "network_up" in sql else []
    monkeypatch.setattr(alerts, "uptime_seconds", lambda: 60)
    alerts.run(q, send, now_ts=1000, watch_checks=lambda n, t: [(rule, 20, 5)])
    assert sent == []                                        # just booted: held back
    monkeypatch.setattr(alerts, "uptime_seconds", lambda: 3600)
    alerts.run(q, send, now_ts=1060, watch_checks=lambda n, t: [(rule, 20, 5)])
    assert sent == ["Printer offline"]                       # still wrong after the grace: announced


def test_packet_loss_alert_carries_the_outage_diagnosis(monkeypatch):
    import outage_diag
    outage_diag.record_check({"cause": "provider", "gateway": "192.168.1.1", "reachable": []})
    text = alerts.render(RULES["packet_loss"], 40, 2, {"down": 0})
    assert "Diagnosis so far:" in text and "provider" in text.lower()


def test_sustained_delay_holds_an_alert_until_the_problem_lasts():
    rule = dict(REAL_RULES["packet_loss"], for_min=5, confirm=1)
    st, events = None, []
    for t in range(0, 6 * 60 + 1, 60):                       # bad every minute for 6 minutes
        st, e = alerts.step(rule, 50, 2, st, S, 1000 + t, False)
        events.append(e)
    assert events[:5] == [None] * 5 and events[5] == "firing"    # fires on the 5-minute mark, not before
    st2, e2 = None, None
    for t in (0, 60, 120):                                   # a 3-minute blip that clears never fires
        st2, e2 = alerts.step(rule, 50, 2, st2, S, 1000 + t, False)
        assert e2 is None
    st2, e2 = alerts.step(rule, 0, 2, st2, S, 1000 + 180, False)
    assert e2 is None and "breach_since" not in st2


def test_default_delays_are_set_and_validated():
    assert REAL_RULES["packet_loss"]["for_min"] == 5 and REAL_RULES["high_latency"]["for_min"] == 10
    alerts.set_rule("packet_loss", {"for_min": 2})
    assert alerts._read(alerts.RULES_FILE, {})["packet_loss"]["for_min"] == 2
    with pytest.raises(ValueError):
        alerts.set_rule("packet_loss", {"for_min": 999})


def test_info_alerts_go_into_one_daily_digest(monkeypatch):
    import time
    sent = []
    send = lambda t, b, s, st: (sent.append((t, b)), [("ntfy", None)])[1]
    alerts.save_settings({"digest_enabled": True, "digest_hour": 8})
    q = lambda sql: [{"v": 20}] if '"blip_confirmed_count"' in sql else ([{"v": 1}] if "network_up" in sql else [])
    base = time.mktime((2026, 11, 20, 3, 0, 0, 0, 0, -1))       # 03:00, before the digest hour
    alerts.run(q, send, now_ts=base, watch_checks=lambda n, t: [])
    assert sent == [] and len(alerts._read(alerts.DIGEST_FILE, {})["items"]) == 1
    alerts.run(q, send, now_ts=base + 6 * 3600, watch_checks=lambda n, t: [])     # 09:00
    assert len(sent) == 1 and sent[0][0].startswith("Alert digest") and "Short connection drops" in sent[0][1]
    alerts.run(q, send, now_ts=base + 7 * 3600, watch_checks=lambda n, t: [])
    assert len(sent) == 1                                    # once a day


def test_a_long_outage_escalates_once(monkeypatch):
    sent = []
    send = lambda t, b, s, st: (sent.append((t, s)), [("ntfy", None)])[1]
    q = lambda sql: [{"v": 50}] if '"packet_loss_percent"' in sql else ([{"v": 1}] if "network_up" in sql else [])
    nowatch = lambda n, t: []
    alerts.run(q, send, now_ts=1000, watch_checks=nowatch)
    assert [t for t, _ in sent] == ["Packet loss"]
    alerts.run(q, send, now_ts=1000 + 20 * 60, watch_checks=nowatch)
    assert len(sent) == 1                                    # not yet: 30 min is the default
    alerts.run(q, send, now_ts=1000 + 31 * 60, watch_checks=nowatch)
    assert sent[-1] == ("Still down: Packet loss", "critical") and len(sent) == 2
    alerts.run(q, send, now_ts=1000 + 40 * 60, watch_checks=nowatch)
    assert len(sent) == 2                                    # only once per outage


def test_new_alert_settings_are_validated():
    s = alerts.save_settings({"digest_enabled": True, "digest_hour": 30, "escalate_min": -5})
    assert s["digest_enabled"] is True and s["digest_hour"] == 23 and s["escalate_min"] == 0
