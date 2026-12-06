"""Notification buttons, weekly summary, trend warnings, backup-path diagnosis and the automatic router restart."""
import time
from datetime import datetime, timezone

import pytest

import alerts
import notify
import outage_diag
import recovery
import trends
import weekly_report


def test_action_buttons_need_a_reachable_base_and_stay_within_ntfys_limit():
    assert notify.action_buttons("packet_loss", base="", dashboard="") == []
    b = notify.action_buttons("service:Zoom", base="https://pi.ts.net:8443", dashboard="https://pi.ts.net")
    assert [x["label"] for x in b] == ["Snooze 1 h", "Acknowledge", "Open dashboard"] and len(b) <= 3
    assert b[1]["url"] == "https://pi.ts.net:8443/alerts/ack/service%3AZoom" and b[0]["method"] == "POST"


def test_push_carries_the_buttons_only_for_firing_alerts(monkeypatch):
    posted = []
    monkeypatch.setattr(notify, "TOPIC", "t")
    monkeypatch.setattr(notify.requests, "post", lambda url, **kw: posted.append(kw["json"]) or type("R", (), {"raise_for_status": lambda s: None})())
    monkeypatch.setattr(notify, "ACTION_URL", "https://pi.ts.net:8443")
    alerts._ctx["actions"] = notify.action_buttons("packet_loss")
    alerts.deliver("Packet loss", "x", "warning", {"channels": {"ntfy": True, "email": False}})
    alerts._ctx["actions"] = None
    alerts.deliver("Resolved: Packet loss", "y", "info", {"channels": {"ntfy": True, "email": False}})
    assert posted[0]["actions"][0]["label"] == "Snooze 1 h" and "actions" not in posted[1]


def _log(entries):
    outage_diag._write(outage_diag.LOG_FILE, entries)


def test_weekly_summary_reports_uptime_causes_and_a_suggestion():
    now = time.time()
    iso = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    mk = lambda ago, secs, cause: {"network_id": "net-test0001", "start": iso(now - ago - secs), "end": iso(now - ago), "seconds": secs, "cause": cause, "summary": ""}
    _log([mk(3600 * 24 * d, 600, "provider") for d in (1, 2, 3)])
    q = lambda sql: [{"v": 0.9984}] if "time <= now() - 0d" in sql else [{"v": 0.9912}]
    subject, body = weekly_report.build(now=now, query=q)
    assert "3 outages" in subject and "99.84" in subject
    assert "previous" not in body and "the week before: 99.12%" in body and "Provider connection (3)" in body and "Report & Export" in body


def test_weekly_summary_with_no_outages_is_short():
    subject, body = weekly_report.build(now=time.time(), query=lambda sql: [{"v": 1.0}])
    assert subject == "Weekly summary: no outages" and "Nothing to do" in body


def test_trends_flag_a_slow_decline_and_ignore_steady_data():
    weeks = {"speedtest_download_mbps": [300, 300, 290, 300, 200], "ping_latency_ms": [12, 12, 12, 12, 12], "modem_uncorrected_delta": [0, 0, 0, 0, 0]}
    def q(sql):
        m = next(k for k in weeks if k in sql)
        w = int(sql.split("now() - ")[1].split("d")[0]) // 7                  # weeks ago of the window start: 5 .. 1
        return [{"v": weeks[m][5 - w]}]
    found = trends.analyse(q, "net-test0001")
    assert [t["id"] for t in found] == ["speed"] and "fallen 33%" in found[0]["text"]
    assert trends.analyse(lambda sql: [{"v": 100}], "net-test0001") == []


def test_backup_connection_result_is_part_of_the_diagnosis():
    snap = outage_diag.diagnose(ping=lambda ip: ip == "192.168.1.1", gateway=lambda: "192.168.1.1", carrier=lambda: True,
                                targets=["8.8.8.8", "1.1.1.1"], backup=lambda iface, ip: True, backup_iface="usb0")
    assert snap["cause"] == "provider" and snap["backup"] == {"iface": "usb0", "ok": True}
    assert "second connection (usb0) reached the internet" in outage_diag.sentence("provider", snap)
    snap["backup"]["ok"] = False
    assert "failed too" in outage_diag.sentence("provider", snap)
    none = outage_diag.diagnose(ping=lambda ip: True, gateway=lambda: "192.168.1.1", carrier=lambda: True, targets=["8.8.8.8"], backup_iface="usb0")
    assert "backup" not in none                                                  # no cause, no probe


class Plug:
    def __init__(self):
        self.calls = []

    def get(self, url, timeout=0):
        self.calls.append(url)
        return type("R", (), {"raise_for_status": lambda s: None})()


def _arm(after_min=10, **extra):
    recovery.save(dict({"enabled": True, "after_min": after_min, "off_url": "http://192.168.1.60/off", "on_url": "http://192.168.1.60/on"}, **extra))


def _outage(since, cause="provider"):
    outage_diag._write(outage_diag.CURRENT, {"checks": [{"t": since, "cause": cause}, {"t": since + 60, "cause": cause}]})


def test_recovery_only_accepts_plugs_on_your_own_network():
    assert recovery.url_ok("http://192.168.1.60/cm?cmnd=Power%20Off") and recovery.url_ok("http://plug.local/off") and recovery.url_ok("http://tasmota/off")
    assert not recovery.url_ok("http://example.com/off") and not recovery.url_ok("http://8.8.8.8/off") and not recovery.url_ok("ftp://192.168.1.5/x")
    with pytest.raises(ValueError):
        recovery.save({"off_url": "http://evil.example.com/x"})


def test_router_is_only_restarted_after_a_long_enough_outage_and_never_when_off():
    plug, now = Plug(), 100000
    assert recovery.maybe_cycle(now, http=plug.get, sleep=lambda s: None) is False          # off by default
    _arm()
    _outage(now - 300)
    assert recovery.maybe_cycle(now, http=plug.get, sleep=lambda s: None) is False          # only 5 minutes in
    _outage(now - 700)
    assert recovery.maybe_cycle(now, http=plug.get, sleep=lambda s: None) is True
    assert plug.calls == ["http://192.168.1.60/off", "http://192.168.1.60/on"]


def test_restart_respects_the_cooldown_the_daily_limit_and_the_cause():
    plug, now = Plug(), 1_000_000
    _arm(cooldown_min=30, max_per_day=2)
    _outage(now - 1200)
    assert recovery.maybe_cycle(now, http=plug.get, sleep=lambda s: None)
    assert not recovery.maybe_cycle(now + 600, http=plug.get, sleep=lambda s: None)          # cool-down
    assert recovery.maybe_cycle(now + 3600, http=plug.get, sleep=lambda s: None)
    assert not recovery.maybe_cycle(now + 7200, http=plug.get, sleep=lambda s: None)         # 2 a day
    recovery.save({"max_per_day": 10, "on_provider": False})
    _outage(now + 7200 - 1200, "provider")
    assert not recovery.maybe_cycle(now + 20000, http=plug.get, sleep=lambda s: None)        # provider side excluded by the setting
