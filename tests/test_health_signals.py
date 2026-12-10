"""Second-destination outage check, outside check-in, wider "degraded" rules and the TCP resend figure."""
import subprocess

import degraded
import link_health
import netcheck
import outage_diag


def _pinger(answering):
    def run(cmd, **_):
        if cmd[-1] in answering:
            return b"64 bytes: time=12.5 ms"
        raise subprocess.CalledProcessError(1, cmd)
    return run


def test_one_silent_server_is_not_an_outage_but_two_are():
    main = netcheck.ping_target
    check = lambda answering: netcheck.ping(attempts=2, run=_pinger(answering), sleep=lambda s: None, second="192.0.2.2")
    assert check({main, "192.0.2.2"}) == (True, 12.5)
    assert check({"192.0.2.2"}) == (True, None)            # up, but no latency figure for the main target
    assert check(set()) == (False, 0)


def test_check_in_is_off_unless_set_and_never_raises(monkeypatch, caplog):
    called = []
    monkeypatch.setattr(netcheck.config, "get", lambda k, d=None: "")
    netcheck.heartbeat(get=lambda *a, **k: called.append(a))
    assert called == []
    monkeypatch.setattr(netcheck.config, "get", lambda k, d=None: "https://example.invalid/secret-token")

    def fail(url, timeout):
        raise OSError(url)
    netcheck.heartbeat(get=fail)
    assert "secret-token" not in caplog.text


def test_a_check_that_found_it_back_does_not_name_a_route_or_outvote_a_cause(tmp_path, monkeypatch):
    monkeypatch.setattr(outage_diag, "CURRENT", str(tmp_path / "current.json"))
    monkeypatch.setattr(outage_diag, "LOG_FILE", str(tmp_path / "log.json"))
    from datetime import datetime
    when = datetime(2026, 12, 1, 12, 0)
    outage_diag.record_check({"cause": None}, now=1)
    assert outage_diag.finish(when, when, 60, network_id="n")["cause"] == "brief"
    for cause, now in (("provider", 1), (None, 2), (None, 3)):
        outage_diag.record_check({"cause": cause}, now=now)
    assert outage_diag.finish(when, when, 180, network_id="n")["cause"] == "provider"


def test_degraded_reasons():
    quiet = {"t": "2026-12-01T12:00:00Z", "loss": 0, "lat": 11, "jitter": 1, "mos": 4.4, "dns": 1, "sites": 5 / 6}
    assert degraded.reasons(quiet) == []                    # one site of six down is not the line
    bad = dict(quiet, loss=5, lat=200, jitter=40, mos=3.0, dns=0.5, sites=0.5, burst=True)
    assert degraded.reasons(bad) == ["packet loss", "high latency", "jitter", "poor call quality", "repeated short drops",
                                     "DNS lookups failing", "websites failing"]
    usual = {f"{day}-{hour}": {"median": 11, "sigma": 1.5, "n": 10} for day in ("wd", "we", "all") for hour in range(24)}
    assert degraded.reasons(dict(quiet, lat=60), usual) == ["latency far above usual"]
    assert degraded.reasons({"t": quiet["t"]}) == []


def test_only_clustered_drops_count_as_a_burst():
    assert degraded.burst_times([0, 1000, 2000, 3000, 4000]) == []
    assert degraded.burst_times([5000, 0, 100, 200, 300, 600]) == [0, 100, 200, 300, 600]
    assert degraded.burst_times([0, 100, 200, 300]) == []          # only 4: short of BURST_DROPS


def test_tcp_resend_share(tmp_path):
    snmp = tmp_path / "snmp"
    snmp.write_text("Tcp: OutSegs RetransSegs\nTcp: 1000 10\n")
    cur = link_health.read_tcp(str(snmp))
    assert cur == {"OutSegs": 1000, "RetransSegs": 10}
    assert link_health.tcp_retransmit_percent(cur, {"OutSegs": 500, "RetransSegs": 0}) == 2.0
    assert link_health.tcp_retransmit_percent(cur, {"OutSegs": 990, "RetransSegs": 9}) is None
    assert link_health.tcp_retransmit_percent(cur, None) is None
