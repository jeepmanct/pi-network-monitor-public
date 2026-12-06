"""Power loss vs internet outage: the Pi being switched off must not count as the internet being down."""
import os
from datetime import datetime

import pytest

import powerwatch

BOOT = 1_800_000_000.0


def hb(t, boot=BOOT - 86400):
    return {"t": t, "boot": boot}


def test_no_heartbeat_or_no_reboot_means_nothing_to_report():
    assert powerwatch.assess(None, BOOT) is None
    assert powerwatch.assess(hb(BOOT - 500, boot=BOOT), BOOT) is None
    assert powerwatch.assess(hb(BOOT - 500, boot=BOOT - 30), BOOT) is None      # clock wobble, same boot


def test_a_long_gap_is_a_power_loss_and_a_short_one_a_restart():
    long_gap = powerwatch.assess(hb(BOOT - 1800), BOOT)
    assert long_gap["power_loss"] and long_gap["off_seconds"] == 1800 and long_gap["last_seen"] == BOOT - 1800
    restart = powerwatch.assess(hb(BOOT - 60), BOOT)
    assert restart is not None and not restart["power_loss"]


def test_startup_check_waits_for_the_clock_then_measures_the_gap(monkeypatch):
    monkeypatch.setattr(powerwatch, "_boot_time", lambda: BOOT)
    powerwatch.beat(BOOT - 3600, BOOT - 86400)
    monkeypatch.setattr(powerwatch, "clock_synced", lambda: False)
    assert powerwatch.startup_check(BOOT + 30) is None                           # stale clock: don't guess...
    monkeypatch.setattr(powerwatch, "clock_synced", lambda: True)
    gap = powerwatch.startup_check(BOOT + 90)                                    # ...measure once it is right
    assert gap["power_loss"] and gap["off_seconds"] == 3600
    assert powerwatch.startup_check(BOOT + 150) is None                          # reported only once


@pytest.fixture
def netcheck_mod(monkeypatch, tmp_path):
    import netcheck
    monkeypatch.setattr(netcheck, "state_file", str(tmp_path / "down.txt"))
    monkeypatch.setattr(netcheck, "_network_id", "net-test0001")
    posted, recorded = [], []
    monkeypatch.setattr(netcheck.requests, "post", lambda url, data=None, **kw: posted.append(data))
    monkeypatch.setattr(netcheck.events, "record", lambda kind, title, detail="", sev="info", **kw: recorded.append((kind, title, kw)))
    return netcheck, posted, recorded


def test_power_loss_is_recorded_as_such(netcheck_mod, monkeypatch):
    netcheck, posted, recorded = netcheck_mod
    monkeypatch.setattr(netcheck.powerwatch, "startup_check", lambda: {"last_seen": BOOT - 1800, "boot": BOOT, "off_seconds": 1800, "power_loss": True})
    netcheck.handle_power_gap()
    assert any(p.startswith("pi_power_off_seconds") and "value=1800 " in p for p in posted)
    assert [r[0] for r in recorded] == ["power"] and "30 minutes" in recorded[0][1]


def test_an_outage_open_when_power_died_ends_at_the_last_check(netcheck_mod, monkeypatch):
    netcheck, posted, recorded = netcheck_mod
    last_seen = BOOT - 7200                                                      # power died 2 h before the boot
    start = datetime.utcfromtimestamp(last_seen - 600)                           # internet had been down 10 min by then
    open(netcheck.state_file, "w").write(start.isoformat())
    monkeypatch.setattr(netcheck.powerwatch, "startup_check", lambda: {"last_seen": last_seen, "boot": BOOT, "off_seconds": 7200, "power_loss": True})
    netcheck.handle_power_gap()
    outage = [p for p in posted if p.startswith("network_outage_duration")]
    assert len(outage) == 1 and "value=600.0 " in outage[0]                           # 10 min, not 2 h 10 min
    assert outage[0].split()[-1] == str(int(last_seen * 1e9))                    # stamped when it was last seen, so availability maths lines up
    assert not os.path.exists(netcheck.state_file)
    assert {r[0] for r in recorded} == {"outage", "power"}


def test_a_plain_reboot_still_closes_an_open_outage_but_raises_no_power_event(netcheck_mod, monkeypatch):
    netcheck, posted, recorded = netcheck_mod
    open(netcheck.state_file, "w").write(datetime.utcfromtimestamp(BOOT - 200).isoformat())
    monkeypatch.setattr(netcheck.powerwatch, "startup_check", lambda: {"last_seen": BOOT - 60, "boot": BOOT, "off_seconds": 60, "power_loss": False})
    netcheck.handle_power_gap()
    assert not os.path.exists(netcheck.state_file)
    assert [r[0] for r in recorded] == ["outage"]


def test_a_failure_in_the_power_check_never_stops_the_ping(netcheck_mod, monkeypatch):
    netcheck, _, _ = netcheck_mod
    monkeypatch.setattr(netcheck.powerwatch, "startup_check", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    netcheck.handle_power_gap()                                                  # must not raise


def test_one_lost_ping_is_not_an_outage_but_three_in_a_row_are(netcheck_mod):
    import subprocess
    netcheck, posted, recorded = netcheck_mod
    answers = iter([subprocess.CalledProcessError(1, "ping"), subprocess.CalledProcessError(1, "ping"), b"64 bytes from 8.8.8.8: icmp_seq=1 ttl=117 time=11.4 ms"])
    sleeps = []
    def run(cmd, **kw):
        a = next(answers)
        if isinstance(a, Exception):
            raise a
        return a
    assert netcheck.ping(attempts=3, run=run, sleep=sleeps.append) == (True, 11.4)          # answered on the third try
    assert sleeps == [1, 1]
    def always_fail(cmd, **kw):
        raise subprocess.CalledProcessError(1, "ping")
    assert netcheck.ping(attempts=3, run=always_fail, sleep=lambda s: None) == (False, 0)
    calls = []
    def first_works(cmd, **kw):
        calls.append(cmd)
        return b"64 bytes from 8.8.8.8: icmp_seq=1 ttl=117 time=9.9 ms"
    assert netcheck.ping(attempts=3, run=first_works, sleep=lambda s: calls.append("slept")) == (True, 9.9) and len(calls) == 1    # no needless retries
    assert netcheck.ping(attempts=1, run=always_fail) == (False, 0)
