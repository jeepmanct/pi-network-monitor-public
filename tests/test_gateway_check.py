import json
from collections import Counter

import pytest

import blipmon  # noqa: F401  (imports cleanly with the cross-check)
import callmode
import case
import config
import events
import gateway_check
import path_monitor
from conftest import NET

GW, T = "192.168.1.1", 1_796_921_000.0


def _snap(losses=(40, 40, 40, 40), **extra):
    ips = [GW, "10.9.181.49", "198.51.100.38", "8.8.8.8"]
    hops = [{"ttl": i + 1, "ip": ip, "ips": [ip] if ip else [], "loss": loss, "label": f"hop{i + 1}", "name": ""}
            for i, (ip, loss) in enumerate(zip(ips, losses))]
    return {"time": T, "network_id": NET, "target": "8.8.8.8", "gateway": GW, "hops": hops, "culprit": hops[0], **extra}


def _log(loss, t=T - 30, name="hop_log.json"):
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    (config.DATA_DIR / name).write_text(json.dumps([{"t": t, "network_id": NET, "gateway": {"ip": GW, "loss": loss}}]))


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for name in ("hop_log.json", "drop_probes.json", "events.json"):
        (config.DATA_DIR / name).unlink(missing_ok=True)
    monkeypatch.setattr(path_monitor, "get_network_id", lambda: NET)


def _text(snap):
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    path_monitor.SNAPSHOT.write_text(json.dumps(snap))
    return path_monitor.culprit_text()


def test_clean_direct_pings_move_the_blame_to_the_next_hop():
    _log(0.0)
    snap = gateway_check.review(_snap())
    assert snap["gateway_cleared"] and snap["culprit"]["ttl"] == 2 and snap["hops"][0]["unconfirmed"]
    text = _text(_snap())
    assert text.startswith("Loss begins at hop 2 (10.9.181.49)") and "Hop 1 is not blamed" in text


def test_lossy_direct_pings_keep_the_blame():
    for kw in ({"name": "drop_probes.json"}, {}):
        _log(25.0, **kw)
        assert _text(_snap()).startswith(f"Loss begins at hop 1 ({GW})")
    _log(0.0)
    assert gateway_check.review(_snap(gateway_ping={"loss": 10.0}))["culprit"]["ttl"] == 1


def test_no_direct_reading_or_one_from_another_time_does_not_blame_the_gateway():
    assert gateway_check.review(_snap())["culprit"]["ttl"] == 2
    _log(80.0, t=T - 3600)
    assert gateway_check.review(_snap())["culprit"]["ttl"] == 2


def test_next_hop_without_an_address_is_not_pinned_down():
    snap = _snap()
    snap["hops"][1].update(ip=None, ips=[], loss=100)
    assert "could not be pinned down" in _text(snap)


def test_call_mode_does_not_blame_the_gateway(monkeypatch):
    def hop(ttl, ip, lost):
        return {"ttl": ttl, "ips": Counter({ip: 10 - lost}), "rtts": [5.0] * (10 - lost), "lost": lost, "probes": 10}
    monkeypatch.setattr(config, "PING_TARGET", "8.8.8.8")
    monkeypatch.setattr(path_monitor, "trace_checked", lambda gw, target=None: ([hop(1, GW, 4), hop(2, "8.8.8.8", 4)], {"loss": 0.0}))
    out = callmode.step_route({"gateway": GW})
    assert "hop 2" in out["summary"] and not out["ok"]


STORED = (f"Packets are being lost on the route to the internet. Loss begins at hop 1 ({GW} Example-Gateway), your router: "
          "about 40% of probes are lost there and at every hop after it.")


def test_stored_alert_is_corrected_when_shown_but_not_rewritten():
    _log(0.0, t=T - 300)
    events.record("alert", "Loss along the route", STORED, "warning", ts=T, network_id=NET, influx=False)
    shown = events.list_events(36500, network_id=NET)[0]["detail"]
    assert "could not be pinned down" in shown and "your router" not in shown
    assert json.loads(events.FILE.read_text())[0]["detail"] == STORED
    _log(30.0, t=T - 300)
    assert events.list_events(36500, network_id=NET)[0]["detail"] == STORED


def test_modem_is_called_the_modem_after_the_move(monkeypatch):
    stored = "your router kept answering; the provider's first hop could not be measured Confirmed by a second destination."
    event = {"t": T, "kind": "blip", "detail": stored}
    assert gateway_check.display_text(event) == stored.replace("measured Confirmed", "measured. Confirmed")
    monkeypatch.setenv("NETMON_MODEM_MOVE_AT", "2020-01-01 00:00")
    assert gateway_check.display_text(event).startswith("your modem kept answering")
    assert gateway_check.blip_wording("your provider's first hop also stopped answering Confirmed", T).endswith("answering. Confirmed")
    assert path_monitor.classify(GW, 1, GW, modem=True) == "your modem"
    assert path_monitor.classify("10.9.181.49", 2, GW, modem=True) == "your provider's internal network"


def test_incident_route_table_note():
    route = [{"hop": "01", "loss": 40.0}]
    assert "not counted as loss" in case.route_note(route, 0.0)
    assert case.route_note(route, 12.0) is None and case.route_note([{"hop": "01", "loss": 0}], 0.0) is None
