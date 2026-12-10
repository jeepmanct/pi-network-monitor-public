"""Router log watcher: Wi-Fi state, pings and the clock are all faked."""
from datetime import datetime

import pytest

import alerts
import routerlog_watch as watch
import wifilog

T = 1_800_000_000


@pytest.fixture
def link(monkeypatch, tmp_path):
    state = {"up": True, "enabled": True, "fix": False, "reconnects": 0, "events": []}

    def status():
        return {"device": "wlan0", "ssid": "HOME", "internet_on_wifi": False, "connected": state["up"],
                "router": "192.168.88.1", "gateway": "192.168.88.1"}

    def reconnect(only_if_enabled=False):
        state["reconnects"] += 1
        if not state["fix"]:
            raise wifilog.WifiError("no")
        state["up"] = True
        return status()

    monkeypatch.setattr(watch, "STATE", str(tmp_path / "watch.json"))
    monkeypatch.setattr(wifilog, "busy", lambda: False)
    monkeypatch.setattr(wifilog, "status", status)
    monkeypatch.setattr(wifilog, "enabled", lambda: state["enabled"])
    monkeypatch.setattr(wifilog, "reconnect", reconnect)
    monkeypatch.setattr(watch.events, "record", lambda kind, title, *a, **k: state["events"].append(title))
    return state


def run(minutes, ping=True):
    for m in minutes:
        watch.check(now=T + m * 60, ping=lambda *_: ping)


def test_one_missed_check_does_nothing(link):
    link["up"] = False
    run([0])
    assert link["reconnects"] == 0 and not link["events"] and watch.link_down_minutes(T) == 0


def test_reconnects_and_records_the_gap(link):
    link.update(up=False, fix=True)
    run([0, 1])
    assert link["reconnects"] == 1
    assert link["events"] == ["Router Wi-Fi link lost", "Router Wi-Fi link restored"]
    assert watch.link_down_minutes(T + 60) == 0


def test_keeps_trying_every_five_minutes_and_counts_the_time(link):
    link["up"] = False
    run(range(12))
    assert link["reconnects"] == 3                       # minutes 1, 6 and 11
    assert watch.link_down_minutes(T + 11 * 60) == 11
    assert watch.link_down_minutes(T + 60 * 60) == 0     # the watcher stopped running: nothing is claimed


def test_joined_but_router_silent_to_ping_counts_as_down(link):
    run([0, 1], ping=False)
    assert link["reconnects"] == 1


def test_turned_off_is_left_alone(link):
    link.update(up=False, enabled=False)
    run([0, 1, 2])
    assert link["reconnects"] == 0 and not link["events"]


def test_silence_is_counted_only_for_this_location_and_not_after_turn_off(link, monkeypatch):
    line = f"{datetime.fromtimestamp(T).astimezone().isoformat()}\tnet-a\thello"
    monkeypatch.setattr(watch.router_log.Store, "tail", lambda self, n: [line])
    assert watch.silent_minutes("net-a", T + 90 * 60) == 90
    assert watch.silent_minutes("net-b", T + 90 * 60) == 0
    watch.turned_off(T + 60)
    assert watch.silent_minutes("net-a", T + 90 * 60) == 0


def test_alert_rules_use_the_watcher(link):
    rules = {r["id"]: r for r in alerts.DEFAULT_RULES}
    link["up"] = False
    run(range(8))
    value = alerts.measure(rules["router_link"], "net-a", now=T + 7 * 60)
    assert value == 7 and alerts.breached(rules["router_link"], value, 5)
    assert "7 min" in alerts.render(rules["router_link"], value, 5, {"down": 0})
