"""The Flask API: authentication and the main endpoints, against a fake InfluxDB."""
import time

import pytest
from werkzeug.security import generate_password_hash

import config


@pytest.fixture
def client(register_networks, net, influx):
    register_networks(net)
    with open(config.API_CREDENTIALS_FILE, "w") as f:
        f.write("admin:" + generate_password_hash("secret"))
    import monitor_api
    monitor_api.app.config["TESTING"] = True
    return monitor_api.app.test_client()


AUTH = {"Authorization": "Basic " + __import__("base64").b64encode(b"admin:secret").decode()}
PROTECTED = ["/devices", "/networks", "/incidents", "/alerts", "/events", "/diagnostics/services", "/talking-points", "/insights/wifi",
             "/mail/settings", "/settings/intervals"]


@pytest.mark.parametrize("path", PROTECTED)
def test_private_endpoints_require_login(client, path):
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"Authorization": "Basic " + __import__("base64").b64encode(b"admin:wrong").decode()}).status_code == 401


@pytest.mark.parametrize("path", ["/report/status", "/network/list", "/insights/plan", "/insights/blips", "/diagnostics/lan", "/report/spark", "/report/connectivity", "/report/patterns", "/insights/trends", "/integrations/homeassistant", "/network/overview"])
def test_read_only_endpoints_are_open(client, path):
    assert client.get(path).status_code == 200


def test_mutating_endpoints_require_login(client):
    for method, path in [("post", "/incidents"), ("post", "/alerts/snooze"), ("post", "/insights/plan"), ("post", "/devices/scan"),
                         ("post", "/callmode/start"), ("post", "/networks/net-test0001/settings"), ("delete", "/incidents/x")]:
        assert getattr(client, method)(path, json={}).status_code == 401, path


def test_incident_crud_over_the_api(client):
    r = client.post("/incidents", json={"title": "Drops", "start": time.time() - 3600}, headers=AUTH)
    assert r.status_code == 200
    iid = r.get_json()["incident"]["id"]
    assert client.post("/incidents", json={"start": 1}, headers=AUTH).status_code == 400
    assert client.post(f"/incidents/{iid}/contacts", json={"channel": "phone", "ticket": "T1", "outcome": "ok"}, headers=AUTH).status_code == 200
    assert client.post(f"/incidents/{iid}/notes", json={"text": "hello"}, headers=AUTH).status_code == 200
    got = client.get("/incidents", headers=AUTH).get_json()["incidents"]
    assert got[0]["tickets"] == ["T1"] and len(got[0]["notes"]) == 1
    assert client.post(f"/incidents/{iid}", json={"status": "bogus"}, headers=AUTH).status_code == 400
    assert client.delete(f"/incidents/{iid}", headers=AUTH).status_code == 200
    assert client.delete(f"/incidents/{iid}", headers=AUTH).status_code == 404


def test_location_settings_over_the_api(client, net):
    r = client.post(f"/networks/{net}/settings", json={"plan": {"down": 300, "up": 20}, "provider": {"name": "GammaNet"}}, headers=AUTH)
    assert r.status_code == 200 and r.get_json()["settings"]["plan"]["down"] == 300
    assert client.get("/insights/plan").get_json() == {"down": 300, "up": 20}
    assert client.post(f"/networks/{net}/settings", json={"lan_peer": "bad host"}, headers=AUTH).status_code == 400
    assert client.post("/networks/nope/settings", json={}, headers=AUTH).status_code == 404
    nets = client.get("/networks", headers=AUTH).get_json()["networks"]
    assert nets[0]["settings"]["provider"]["name"] == "GammaNet" and nets[0]["is_current"]


def test_alert_endpoints(client):
    d = client.get("/alerts", headers=AUTH).get_json()
    assert len(d["rules"]) >= 20 and "settings" in d and "history" in d
    assert client.post("/alerts/rules/high_latency", json={"threshold": 80}, headers=AUTH).status_code == 200
    assert client.post("/alerts/rules/high_latency", json={"threshold": "abc"}, headers=AUTH).status_code == 400
    assert client.post("/alerts/rules/nope", json={}, headers=AUTH).status_code == 404
    assert client.post("/alerts/ack/high_latency", json={}, headers=AUTH).status_code == 404       # not firing
    assert client.post("/alerts/snooze", json={"minutes": 5}, headers=AUTH).status_code == 200
    assert client.get("/alerts", headers=AUTH).get_json()["snooze_until"]
    assert client.post("/alerts/snooze", json={"minutes": 0}, headers=AUTH).status_code == 200


def test_events_respect_the_location_filter(client, net):
    import events
    events.record("outage", "Home", network_id=net, influx=False)
    events.record("alert", "Elsewhere", network_id="net-other", influx=False)
    titles = [e["title"] for e in client.get("/events?days=1", headers=AUTH).get_json()["events"]]
    assert titles == ["Home"]
    assert len(client.get("/events?days=1&network=all", headers=AUTH).get_json()["events"]) == 2


def test_evidence_and_case_pdfs_download(client):
    r = client.get("/report/evidence.pdf?days=7", headers=AUTH)
    assert r.status_code == 200 and r.data[:5] == b"%PDF-"
    iid = client.post("/incidents", json={"title": "T", "start": time.time() - 600}, headers=AUTH).get_json()["incident"]["id"]
    r = client.get(f"/incidents/{iid}/case.pdf", headers=AUTH)
    assert r.status_code == 200 and r.data[:5] == b"%PDF-"


def test_saving_coordinates_for_the_current_location_fetches_a_reading_straight_away(client, net, monkeypatch):
    import threading
    import weather
    got = threading.Event()
    monkeypatch.setattr(weather, "collect", lambda net_id=None: got.set())
    r = client.post(f"/networks/{net}/settings", json={"coords": {"text": "41.5, -72.5"}}, headers=AUTH)
    assert r.status_code == 200 and r.get_json()["settings"]["coords"]["lat"] == 41.5
    assert got.wait(2)
    assert client.post(f"/networks/{net}/settings", json={"coords": {"text": "junk"}}, headers=AUTH).status_code == 400


def test_status_while_down_reports_since_when_and_the_diagnosis(client, influx):
    import outage_diag
    influx.on_query("FROM network_up", [("2026-11-21T10:00:00Z", 0)], columns=("time", "last"))
    influx.on_query("value >= 1", [("2026-11-21T09:40:00Z", 1)], columns=("time", "last"))
    outage_diag.record_check({"cause": "provider", "gateway": "192.168.1.1", "reachable": []})
    body = client.get("/report/status").get_json()
    assert body["up"] is False and body["down_since"] == "2026-11-21T09:40:00Z"
    assert body["diagnosis"]["cause"] == "provider"


def test_spark_returns_latency_and_loss_series(client, influx):
    influx.on_query("FROM ping_latency_ms", [("2026-11-21T09:00:00Z", 12.3456), ("2026-11-21T09:30:00Z", 14)], columns=("time", "v"))
    body = client.get("/report/spark").get_json()
    assert body["latency"] == [12.35, 14] and body["loss"] == []


def test_connectivity_buckets_merge_the_series_and_include_short_drops(client, influx, monkeypatch):
    import blipmon
    influx.on_query("FROM network_up", [("2026-11-21T09:00:00Z", 1.0), ("2026-11-21T09:10:00Z", 0.5)], columns=("time", "v"))
    influx.on_query("FROM packet_loss_percent", [("2026-11-21T09:10:00Z", 12.0)], columns=("time", "v"))
    monkeypatch.setattr(blipmon, "load_blips", lambda net, since: [{"t": 1000, "seconds": 4, "target": "internet", "confirmed": True, "felt": False}, {"t": 2000, "seconds": 3, "target": "isp"}])
    body = client.get("/report/connectivity?days=1").get_json()
    assert [b["t"] for b in body["buckets"]] == ["2026-11-21T09:00:00Z", "2026-11-21T09:10:00Z"]
    assert body["buckets"][1]["loss"] == 12.0 and body["buckets"][0]["loss"] is None
    assert body["blips"] == [{"t": 1000, "s": 4, "c": True, "f": False}] and body["step_min"] >= 5


def test_connectivity_step_is_finer_for_short_ranges_and_bounded_in_count():
    import monitor_api
    step = monitor_api.connectivity_step
    assert step(1 / 24) == 2 and step(3 / 24) == 2          # last hours: 2-minute buckets
    assert step(6 / 24) == 3 and step(1) == 10
    assert step(0.001) == 2                                  # never finer than the per-minute checks can fill
    for days in (0.05, 0.25, 1, 3, 7, 30, 365):
        assert 1440 * days / step(days) <= 150 + 1


def test_connectivity_uses_the_step_for_burst_slots(client, influx, monkeypatch):
    import blipmon
    t0 = 1_800_000_000 - 1_800_000_000 % 600                  # a 10-minute boundary
    influx.on_query("FROM network_up", [("2026-11-21T09:00:00Z", 1.0), ("2026-11-21T09:10:00Z", 1.0)], columns=("time", "v"))
    drops = [{"t": t0 + 10 + i * 30, "seconds": 3, "target": "internet", "confirmed": True, "felt": False} for i in range(5)]
    monkeypatch.setattr(blipmon, "load_blips", lambda net, since: drops)
    monkeypatch.setattr(blipmon, "trusted", lambda b: True)
    body = client.get("/report/connectivity?days=0.1").get_json()
    assert body["step_min"] == 2 and len(body["blips"]) == 5


def test_service_health_reports_stopped_units_and_stale_data(client, influx, monkeypatch):
    import monitor_api, time
    def fake_state(system, units):
        return {u: {"Id": u, "ActiveState": "inactive" if u == "weather.timer" else ("failed" if u == "alerts.service" else "active"), "Result": "exit-code"} for u in units}
    monkeypatch.setattr(monitor_api, "_systemctl_state", fake_state)
    old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 1800))
    influx.on_query("FROM network_up", [(old, 1)], columns=("time", "last"))
    h = client.get("/health/services", headers=AUTH).get_json()
    assert h["ok"] is False
    texts = " | ".join(f"{p['unit']} {p['problem']}" for p in h["problems"])
    assert "weather.timer is inactive" in texts and "alerts.service last run failed" in texts and "nothing recorded for 30 min" in texts


def test_service_health_requires_login(client):
    assert client.get("/health/services").status_code == 401


def test_service_health_matches_systemd_ids_that_carry_the_service_suffix(client, influx, monkeypatch):
    """systemd reports Id=influxdb.service even when asked for influxdb: that must not look like a missing unit."""
    import monitor_api, time
    asked = []
    def fake_state(system, units):
        asked.extend(units)
        return {u: {"Id": u, "ActiveState": "active", "Result": "success"} for u in units}
    monkeypatch.setattr(monitor_api, "_systemctl_state", fake_state)
    influx.on_query("FROM network_up", [(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), 1)], columns=("time", "last"))
    h = client.get("/health/services", headers=AUTH).get_json()
    assert h["ok"] is True and h["problems"] == [] and h["data_age_s"] is not None and h["data_age_s"] < 60
    assert "influxdb.service" in asked


def test_patterns_spread_an_outage_over_the_hours_it_covered(client, influx, monkeypatch):
    import blipmon, monitor_api
    from datetime import datetime
    # an outage 10:50-11:10 local time: 10 minutes in hour 10 and 10 minutes in hour 11 on that weekday
    start = datetime(2026, 11, 18, 10, 50).astimezone().astimezone(__import__("datetime").timezone.utc)
    end = datetime(2026, 11, 18, 11, 10).astimezone().astimezone(__import__("datetime").timezone.utc)
    fmt = lambda d: d.strftime("%Y-%m-%d %H:%M:%S") + " UTC"
    monkeypatch.setattr(monitor_api, "_fetch_outages", lambda days: [{"start": fmt(start), "end": fmt(end), "duration_seconds": 1200}])
    monkeypatch.setattr(blipmon, "load_blips", lambda net, since: [{"t": datetime(2026, 11, 18, 10, 55).timestamp(), "seconds": 3, "target": "internet"}])
    body = client.get("/report/patterns?days=30").get_json()
    wd = datetime(2026, 11, 18).weekday()
    assert body["down_min"][wd][10] == 10 and body["down_min"][wd][11] == 10 and body["drops"][wd][10] == 1 and body["outages"] == 1


def test_homeassistant_endpoint_is_flat_and_open(client, influx):
    influx.on_query("FROM network_up", [("2026-11-21T09:00:00Z", 1)], columns=("time", "last"))
    body = client.get("/integrations/homeassistant").get_json()
    assert body["internet_up"] is True and {"latency_ms", "uptime_percent_24h", "alerts_firing", "outages_24h", "location"} <= set(body)


def test_recovery_settings_validate_urls_and_need_confirmation(client, monkeypatch):
    import recovery
    assert client.post("/recovery", json={"off_url": "http://example.com/off"}, headers=AUTH).status_code == 400
    ok = client.post("/recovery", json={"off_url": "http://192.168.1.60/cm?cmnd=Power%20Off", "on_url": "http://192.168.1.60/cm?cmnd=Power%20On", "enabled": True}, headers=AUTH)
    assert ok.status_code == 200 and ok.get_json()["configured"] is True
    assert client.post("/recovery/cycle", json={}, headers=AUTH).status_code == 400          # no confirm
    calls = []
    monkeypatch.setattr(recovery, "power_cycle", lambda reason="manual", **kw: calls.append(reason) or {"status": "success", "output": "ok"})
    assert client.post("/recovery/cycle", json={"confirm": True}, headers=AUTH).status_code == 200 and calls == ["manual"]
    assert client.get("/recovery").status_code == 401


def test_quiet_access_log_keeps_warnings_but_drops_request_lines():
    import logging
    import monitor_api
    lg = logging.getLogger("werkzeug")
    before = lg.level
    try:
        monitor_api.quiet_access_log()
        assert not lg.isEnabledFor(logging.INFO)
        assert lg.isEnabledFor(logging.WARNING)
    finally:
        lg.setLevel(before)


def test_monitor_units_keep_all_when_systemd_knows_none_of_them():
    import monitor_api
    from types import SimpleNamespace
    def run(states):
        return lambda cmd, **kw: SimpleNamespace(stdout="\n".join(states(cmd[3:])))
    every = monitor_api.monitor_units(run(lambda units: ["not-found"] * len(units)))
    assert "weather.timer" in every and len(every) > 3
    some = monitor_api.monitor_units(run(lambda units: ["disabled" if u == "weather.timer" else "enabled" for u in units]))
    assert "weather.timer" not in some and len(some) == len(every) - 1


def test_known_causes_can_be_marked_listed_and_removed_from_the_page(client):
    import known_causes
    assert client.get("/known-causes").status_code == 401
    assert client.get("/known-causes", headers=AUTH).get_json() == {"periods": []}
    r = client.post("/known-causes", headers=AUTH, json={"from": "2026-12-12T08:55", "to": "2026-12-12T09:04", "reason": "Moved the modem"})
    rows = r.get_json()["periods"]
    assert r.status_code == 200 and [p["reason"] for p in rows] == ["Moved the modem"] and rows[0]["end"] - rows[0]["start"] == 540
    bad = client.post("/known-causes", headers=AUTH, json={"from": "2026-12-12T09:04", "to": "2026-12-12T08:55", "reason": "x"})
    assert bad.status_code == 400 and "after the start" in bad.get_json()["output"]
    assert client.post("/known-causes", headers=AUTH, data="x").status_code == 400
    assert client.post("/known-causes/zzz/remove", headers=AUTH).status_code == 404
    assert client.post("/known-causes/abcdef/remove", headers=AUTH).status_code == 404
    assert client.get(f"/known-causes/{rows[0]['id']}/remove", headers=AUTH).status_code == 405
    assert client.post(f"/known-causes/{rows[0]['id']}/remove", headers=AUTH).get_json() == {"periods": []}
    assert known_causes.load() == []
