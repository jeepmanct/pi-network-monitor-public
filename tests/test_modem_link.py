"""Modem reachability ping: which address is used, and the metrics it writes."""
import modem_link
import modem_stats
import netsettings


def test_modem_host_prefers_the_saved_url_then_falls_back(register_networks, net):
    register_networks(net)
    assert modem_stats.modem_host(net) == "192.168.100.1"          # nothing saved: the common default
    netsettings.update(net, {"modem": {"url": "http://10.0.0.1/status", "user": "", "password": ""}})
    assert modem_stats.modem_host(net) == "10.0.0.1"
    netsettings.update(net, {"modem": {"url": "", "user": "", "password": ""}})
    assert modem_stats.modem_host(net) == "192.168.100.1"


def test_lines_report_down_only_on_total_loss():
    base = "host=pi,network_id=n1"
    up = modem_link.lines("192.168.100.1", {"loss": 0.0, "avg": 3.2, "jitter": 0.1}, base)
    assert f"modem_reachable,{base} value=1" in up
    assert f"modem_ping_loss_percent,{base} value=0.0" in up
    assert f"modem_ping_ms,{base} value=3.2" in up

    flaky = modem_link.lines("192.168.100.1", {"loss": 40.0, "avg": 5.0, "jitter": 1.0}, base)
    assert f"modem_reachable,{base} value=1" in flaky           # some replies still got through

    down = modem_link.lines("192.168.100.1", {"loss": 100.0, "avg": None, "jitter": None}, base)
    assert f"modem_reachable,{base} value=0" in down
    assert not any(line.startswith("modem_ping_ms,") for line in down)   # no latency to report


def test_collector_end_to_end(monkeypatch, register_networks, net, influx):
    register_networks(net)
    monkeypatch.setattr(modem_link.pingutil, "run_ping", lambda ip, count=10, interval=0.2: {"loss": 0.0, "avg": 4.4, "jitter": 0.2})
    modem_link.main()
    assert influx.written("modem_reachable") and influx.written("modem_ping_ms")

    def boom(ip, count=10, interval=0.2):
        raise ValueError("no ping summary")
    monkeypatch.setattr(modem_link.pingutil, "run_ping", boom)
    modem_link.main()                                           # a ping failure is still reported, as fully down
    assert influx.written("modem_reachable")[-1].endswith("value=0")


def test_probe_returns_result_and_writes_metrics(monkeypatch, register_networks, net, influx):
    register_networks(net)
    seen = {}
    def fake(ip, count=10, interval=0.2):
        seen["count"] = count
        return {"loss": 100.0, "avg": None, "jitter": None}
    monkeypatch.setattr(modem_link.pingutil, "run_ping", fake)
    ip, result = modem_link.probe(count=modem_link.DROP_SAMPLES)
    assert seen["count"] == modem_link.DROP_SAMPLES < modem_link.PING_SAMPLES
    assert result["loss"] == 100.0
    assert influx.written("modem_reachable")


def test_failed_netcheck_also_probes_the_modem(monkeypatch, tmp_path):
    import netcheck
    calls = []
    monkeypatch.setattr(netcheck, "ping", lambda **k: (False, None))
    monkeypatch.setattr(netcheck, "second_target", lambda: None)
    monkeypatch.setattr(netcheck, "report", lambda *a, **k: None)
    monkeypatch.setattr(netcheck, "handle_power_gap", lambda: None)
    monkeypatch.setattr(netcheck.network_change, "check", lambda: None)
    monkeypatch.setattr(netcheck.outage_diag, "diagnose", lambda: {"cause": "provider"})
    monkeypatch.setattr(netcheck.outage_diag, "record_check", lambda snap: None)
    monkeypatch.setattr(netcheck, "state_file", str(tmp_path / "state"))
    monkeypatch.setattr(netcheck.modem_link, "probe", lambda count=10, nid=None: calls.append(count) or ("m", {"loss": 0.0}))
    netcheck.main()
    assert calls == [netcheck.modem_link.DROP_SAMPLES]
