"""Fixes from the 2026-12-12 review: late replies, stricter confirmation, the burst starting at once, archiving instead of
deleting, protection against damaged logs, POST-only actions refused cross-site, and service lists read from systemd/."""
import base64
import json
import threading
import time
from types import SimpleNamespace

import pytest
from werkzeug.security import generate_password_hash

import archive
import blipmon
import config
import drop_probe
import hop_loss


# ------------------------------------------------------------ drop monitor
def test_a_late_reply_stays_lost_and_does_not_end_the_drop():
    tr = blipmon.Tracker("internet")
    s = blipmon.Stream("internet", "x", tr, threading.Lock())
    s.handle("[100.0] no answer yet for icmp_seq=1")
    s.handle("[100.3] 64 bytes from 8.8.8.8: icmp_seq=1 ttl=117 time=1300 ms")      # the reply to packet 1, over a second late
    s.handle("[101.0] no answer yet for icmp_seq=2")
    s.handle("[102.0] 64 bytes from 8.8.8.8: icmp_seq=3 ttl=117 time=12.0 ms")
    stats, blips = tr.flush()
    assert stats["sent"] == 3 and stats["late"] == 1 and blips == [(100.0, 2)]
    assert tr.late_between(100, 102) == 1


def test_one_stray_loss_at_the_second_destination_does_not_confirm_a_long_drop():
    primary, second = blipmon.Tracker("internet"), blipmon.Tracker("internet2")
    for t in range(100, 120):
        primary.loss(t)
    second.loss(105.2)
    trackers = {"internet": primary, "internet2": second}
    assert blipmon.confirm(trackers, 100, 20) is False and blipmon.confirm_lost(trackers, 100, 20) == 1
    for t in range(106, 115):
        second.loss(t + 0.2)
    assert blipmon.confirm(trackers, 100, 20) is True


def test_drop_records_keep_the_confirmation_count_and_late_replies():
    lost = [100.0 + i for i in range(4)]
    internet = blipmon.Tracker("internet")
    for t in lost:
        internet.loss(t)
    internet.late_reply(101.2, 1100)
    e = blipmon.build_entries({"internet": internet, "internet2": blipmon.Tracker("internet2")}, [("internet", [(100.0, 4)])], "n")[0]
    assert e["confirmed"] is False and e["confirm_lost"] == 0 and e["late"] == 1


def test_the_fast_burst_starts_without_waiting_for_the_connection_test(monkeypatch):
    order, release = [], threading.Event()
    monkeypatch.setattr(blipmon.drop_probe, "run_safely", lambda *a, **k: order.append("burst"))

    def slow_tcp(ip):
        release.wait(2)
        order.append("tcp")
        return False
    s = blipmon.Stream("internet", "8.8.8.8", blipmon.Tracker("internet"), threading.Lock(), probe_ips=["8.8.8.8"], tcp=slow_tcp)
    t = threading.Thread(target=s._probe, args=(100.0,))
    t.start()
    for _ in range(100):
        if order:
            break
        time.sleep(0.01)
    assert order == ["burst"]                       # the burst began while the connection test was still waiting
    release.set()
    t.join(3)
    assert order == ["burst", "tcp"]


# ------------------------------------------------------------------ archive
def test_entries_pushed_out_of_the_drop_log_are_archived_and_read_back(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(blipmon, "BLIPS_FILE", tmp_path / "blips.json")
    monkeypatch.setattr(blipmon, "BLIPS_MAX", 3)
    jan, feb = 1767268800, 1769947200                     # 2026-01-01 and 2026-02-01, local noon-ish either way
    blipmon.log_blips([{"t": jan + i, "seconds": 2, "target": "internet"} for i in range(3)])
    blipmon.log_blips([{"t": feb + i, "seconds": 3, "target": "internet"} for i in range(2)])
    assert [b["t"] for b in json.loads((tmp_path / "blips.json").read_text())] == [jan + 2, feb, feb + 1]
    assert sorted(p.name for p in (tmp_path / "archive").iterdir()) == ["blips-2026-01.jsonl"]
    assert [b["t"] for b in blipmon.load_blips(since=jan)] == [jan, jan + 1, jan + 2, feb, feb + 1]
    assert [b["t"] for b in blipmon.load_blips()] == [jan + 2, feb, feb + 1]              # "everything" stays the quick live log
    assert [b["t"] for b in blipmon.load_blips(since=feb)] == [feb, feb + 1]


def test_burst_and_hop_logs_archive_too(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(drop_probe, "LOG_FILE", tmp_path / "drop_probes.json")
    monkeypatch.setattr(drop_probe, "LOG_MAX", 2)
    monkeypatch.setattr(drop_probe, "HOP_MAX", 1)
    for i, src in enumerate(["hop", "drop", "hop", "drop", "drop"]):
        drop_probe._save({"t": 1767268800 + i, "source": src})
    live = json.loads((tmp_path / "drop_probes.json").read_text())
    assert [r["t"] - 1767268800 for r in live] == [3, 4]
    assert sorted(r["t"] - 1767268800 for r in archive.read("drop_probes")) == [0, 1, 2]

    monkeypatch.setattr(hop_loss, "LOG_FILE", tmp_path / "hop_log.json")
    monkeypatch.setattr(hop_loss, "LOG_MAX", 1)
    hop_loss.save({"t": 1767268800})
    hop_loss.save({"t": 1767268801})
    assert [r["t"] for r in hop_loss.load_log(since=1767268800)] == [1767268800, 1767268801]


def test_a_damaged_log_is_kept_aside_instead_of_being_overwritten(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(blipmon, "BLIPS_FILE", tmp_path / "blips.json")
    (tmp_path / "blips.json").write_text('[{"t": 1, "seconds": 2')                          # cut short
    blipmon.log_blips([{"t": 5, "seconds": 2, "target": "internet"}])
    kept = list(tmp_path.glob("blips.json.damaged-*"))
    assert len(kept) == 1 and kept[0].read_text().startswith('[{"t": 1')
    assert json.loads((tmp_path / "blips.json").read_text()) == [{"t": 5, "seconds": 2, "target": "internet"}]


def test_a_half_written_archive_line_is_skipped(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    archive.spill("blips", [{"t": 1767268800}, {"t": 1767268801}])
    with open(tmp_path / "archive" / "blips-2026-01.jsonl", "a") as f:
        f.write('{"t": 17672')
    assert [e["t"] for e in archive.read("blips")] == [1767268800, 1767268801]


# --------------------------------------------------------------------- API
AUTH = {"Authorization": "Basic " + base64.b64encode(b"admin:secret").decode()}


@pytest.fixture
def api(register_networks, net, influx, monkeypatch):
    register_networks(net)
    with open(config.API_CREDENTIALS_FILE, "w") as f:
        f.write("admin:" + generate_password_hash("secret"))
    import monitor_api
    monitor_api.app.config["TESTING"] = True
    calls = []
    monkeypatch.setattr(monitor_api.subprocess, "run", lambda cmd, **k: calls.append(cmd) or SimpleNamespace(returncode=0, stdout="", stderr=""))
    monkeypatch.setattr(monitor_api, "monitor_units", lambda: ["hop_loss.timer", "netmon-api.service", "netmon-capture.service"])
    return monitor_api.app.test_client(), calls


@pytest.mark.parametrize("path", ["/reboot", "/shutdown", "/restart/all", "/mail/send-report", "/run/speedtest", "/run/ping", "/run/traceroute"])
def test_actions_that_change_things_do_not_answer_get(api, path):
    client, calls = api
    assert client.get(path, headers=AUTH).status_code == 405 and calls == []


def test_a_signed_in_request_from_another_website_is_refused(api):
    client, calls = api
    assert client.post("/reboot", headers={**AUTH, "Origin": "https://evil.example"}).status_code == 403
    assert client.post("/reboot", headers={**AUTH, "Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert calls == []
    ok = client.post("/reboot", headers={**AUTH, "Origin": "http://localhost:8080", "Sec-Fetch-Site": "same-site"})
    assert ok.status_code == 200 and calls == [["sudo", "-n", "/usr/sbin/reboot"]]


def test_restart_all_covers_every_switched_on_unit_and_ends_with_the_api(api):
    client, calls = api
    assert client.post("/restart/all", headers=AUTH).status_code == 200
    restarted = [c[-1] for c in calls]
    assert restarted == ["influxdb", "hop_loss.timer", "netmon-capture.service", "netmon-api.service"]


def test_monitor_units_come_from_the_systemd_folder_and_skip_switched_off_ones():
    import monitor_api
    names = sorted(p.name[:-3] for p in (config.APP_DIR / "systemd").glob("*.in"))
    timed = {n[:-6] for n in names if n.endswith(".timer")}
    expected = [n for n in names if n.endswith(".timer")] + [n for n in names if n.endswith(".service") and n[:-8] not in timed]
    assert "hop_loss.timer" in expected and "netmon-capture.service" in expected and "hop_loss.service" not in expected
    off = lambda cmd, **k: SimpleNamespace(stdout="\n".join("disabled" if u == "netmon-share.service" else "enabled" for u in cmd[3:]))
    got = monitor_api.monitor_units(run=off)
    assert "netmon-share.service" not in got and len(got) == len(expected) - 1
    broken = lambda cmd, **k: SimpleNamespace(stdout="")
    assert monitor_api.monitor_units(run=broken) == expected                     # systemctl could not say: check them all
