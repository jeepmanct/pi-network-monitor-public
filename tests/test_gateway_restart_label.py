"""An outage that cut both the Pi's cable and the router's cable to the gateway is the gateway restarting."""
import time
from datetime import datetime, timedelta, timezone

import outage_diag


def wan(t, text):
    return {"t": t, "type": "wan", "state": "lost", "text": text}


def test_router_link_down_inside_the_outage_counts():
    start, end = 1000.0, 1200.0
    assert outage_diag.router_link_dropped(start, end, events=[wan(1010, "WAN(0) link down.")])
    assert outage_diag.router_link_dropped(start, end, events=[wan(start - 90, "WAN(0) link down.")])   # seen a check late
    assert not outage_diag.router_link_dropped(start, end, events=[wan(5000, "WAN(0) link down.")])
    assert not outage_diag.router_link_dropped(start, end, events=[wan(1010, "WAN was restored.")])
    assert not outage_diag.router_link_dropped(start, end, events=[])


def finish_no_link(monkeypatch, router_down, setup="modem"):
    monkeypatch.setattr(outage_diag, "router_link_dropped", lambda *a, **k: router_down)
    monkeypatch.setattr(outage_diag.netsetup, "words", lambda *a, **k: outage_diag.netsetup.for_setup(setup))
    t0 = time.time()
    for i in range(3):
        outage_diag.record_check({"cause": "no_link", "gateway": None, "reachable": []}, now=t0 + i * 60)
    end = datetime.now(timezone.utc)
    return outage_diag.finish(end - timedelta(minutes=3), end, 180, network_id="n")


def test_no_link_with_the_router_cut_too_is_the_gateway(monkeypatch):
    e = finish_no_link(monkeypatch, True)
    assert e["cause"] == "router" and e["router_link_down"] is True
    assert "lost its link at the same moment" in e["summary"] and "local to the NetMonitor Tool" not in e["summary"]


def test_no_link_alone_stays_the_pi(monkeypatch):
    e = finish_no_link(monkeypatch, False)
    assert e["cause"] == "no_link" and "router_link_down" not in e


def test_behind_the_router_a_router_link_drop_does_not_relabel(monkeypatch):
    assert finish_no_link(monkeypatch, True, setup="router")["cause"] == "no_link"     # the Pi hung off the router then
