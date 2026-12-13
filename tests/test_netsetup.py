"""The network setup choice: what the gateway is called, history before the Pi moved, and no blame on a router that is not on the path."""
import json
import re
import time
from datetime import datetime

import pytest

import alerts
import blipmon
import casefile
import drop_probe
import events
import evidence
import gateway_check
import graphs
import hop_loss
import insights
import monitor_api
import netsettings
import netsetup
import outage_diag
import outage_summary
from conftest import NET

MOVE = "2026-12-08 16:06"
BEFORE = datetime(2026, 12, 7, 12, 0).astimezone().timestamp()
AFTER = datetime(2026, 12, 9, 12, 0).astimezone().timestamp()
ROUTER = re.compile(r"\brouter\b", re.I)


@pytest.fixture
def moved(monkeypatch):
    monkeypatch.setenv("NETMON_MODEM_MOVE_AT", MOVE)


def choose(setup, net=NET):
    netsettings.update(net, {"setup": setup})


def drops(t, where, n=3):
    return [{"t": t + i * 30, "seconds": 5, "where": where, "target": "internet", "network_id": NET} for i in range(n)]


def test_nothing_chosen_keeps_the_wording_from_before(monkeypatch):
    monkeypatch.delenv("NETMON_MODEM_MOVE_AT", raising=False)
    w = netsetup.words()
    assert (w.setup, w.gw, w.hop1) == (None, "router", "modem")
    assert insights.where_labels(w)["upstream"] == "beyond your router"
    assert outage_diag.labels(w) == outage_diag.LABELS
    assert netsetup.rephrase("your modem stopped; your router did not", w) == "your modem stopped; your router did not"
    assert all(alerts.localize(r, w) == r for r in alerts.DEFAULT_RULES)
    assert netsetup.describe(w) == ""


def test_each_setup_names_the_gateway(monkeypatch):
    monkeypatch.delenv("NETMON_MODEM_MOVE_AT", raising=False)
    for setup, noun in (("router", "router"), ("modem", "modem"), ("combined", "modem/router")):
        choose(setup)
        w = netsetup.words()
        assert w.gw == w.hop1 == w.either == noun
        assert insights.where_short(w)["upstream"] == f"past your {noun}"
    choose("")
    assert netsetup.words().setup is None


def test_an_unknown_setup_is_refused():
    with pytest.raises(ValueError):
        choose("mesh")


def test_readings_before_the_move_still_say_router(moved):
    for chosen in ("", "modem"):
        choose(chosen)
        assert netsetup.words(NET, BEFORE).gw == "router"
        assert netsetup.words(NET, AFTER).gw == "modem"
        assert netsetup.words(NET, AFTER, BEFORE).gw == "router or modem"
    old = gateway_check.blip_wording("your router also stopped answering (local problem)", BEFORE, NET)
    new = gateway_check.blip_wording("your router also stopped answering (local problem)", AFTER, NET)
    assert old.startswith("your router") and new.startswith("your modem")


def test_a_chosen_router_or_combined_box_leaves_nothing_for_the_move_date_to_split(moved):
    for chosen in ("router", "combined"):
        choose(chosen)
        assert netsetup.move_for(NET) is None
        assert netsetup.words(NET, AFTER, BEFORE).setup == chosen


def test_drop_bursts_say_past_your_modem(moved):
    choose("modem")
    report = insights.blip_report(drops(AFTER, "upstream"), 1, {"gateway": 0.0, "internet": 1.0})
    assert report["bursts"][0]["where_label"] == "past your modem"
    assert report["where_labels"]["upstream"] == "beyond your modem"
    assert not ROUTER.search(json.dumps(report))


def test_old_bursts_keep_saying_router_beside_new_ones(moved):
    choose("modem")
    report = insights.blip_report(drops(BEFORE, "upstream") + drops(AFTER, "upstream"), 3)
    assert [b["where_label"] for b in report["bursts"]] == ["past your modem", "past your router"]


def test_nothing_on_the_wired_path_mentions_the_router_when_it_is_not_there(monkeypatch):
    monkeypatch.delenv("NETMON_MODEM_MOVE_AT", raising=False)
    choose("modem")
    w = netsetup.words()
    record = {"t": time.time(), "network_id": NET, "gateway": {"ip": "g", "loss": 0.0, "avg": 1.0},
              "hops": [{"ttl": 2, "ip": "h", "loss": 100.0, "avg": None}], "dests": [{"ip": "d", "loss": 100.0, "avg": None}]}
    outages = [{"cause": c, "_start": time.time() - 600, "_end": time.time() - 500} for c in ["provider"] * 5 + ["router"] * 5]
    spoken = [hop_loss.where_loss_starts([record]),
              [outage_diag.sentence(c, {"gateway": "192.168.1.1"}) for c in ("router", "provider")],
              list(outage_diag.labels(w).values()),
              list(drop_probe.kinds(w).values()),
              list(casefile.where_means(w).values()),
              [insights.blip_report(drops(time.time() - 100, "gateway"), 1, {"gateway": 5.0})],
              outage_summary.analyze(outages, [], [], w),
              [(r["name"], r.get("text")) for r in alerts.effective_rules() if r["id"] in ("gateway_loss", "isp_segment_loss", "bufferbloat")],
              [graphs.localized(p, w) for p in graphs.PANELS if p["id"] in ("status", "latency", "bandwidth")]]
    for item in spoken:
        text = json.dumps(item, default=str)
        # "gateway_reachable" and friends are metric names, and a phone-style "auto-reboot" hint names no router here
        assert not ROUTER.search(text), text


def test_router_log_features_still_say_router():
    choose("modem")
    names = {r["id"]: r["name"] for r in alerts.effective_rules()}
    assert names["router_link"] == "Router Wi-Fi link down" and names["router_login"] == "Router login from outside"
    assert netsetup.rephrase("The Pi is off your router's Wi-Fi", netsetup.words()) == "The Pi is off your router's Wi-Fi"
    assert netsetup.rephrase("See your router log", netsetup.words()) == "See your router log"


def test_stored_records_are_renamed_on_the_way_out_and_left_alone_on_disk(moved):
    choose("modem")
    entry = {"network_id": NET, "start": "2026-12-09T17:00:00Z", "end": "2026-12-09T17:01:00Z", "cause": "router",
             "summary": "Your router (192.168.1.1) stopped answering."}
    outage_diag._write(outage_diag.LOG_FILE, [entry])
    assert outage_diag.load_log(NET)[0]["summary"].startswith("Your modem (")
    assert outage_diag._read(outage_diag.LOG_FILE, [])[0]["summary"].startswith("Your router (")
    events.record("blip", "Connection dropped", blipmon.WHERE_TEXT["upstream"], "warning", ts=AFTER, network_id=NET)
    assert events.list_events(365, network_id=NET)[0]["detail"].startswith("your modem kept answering")


def test_the_evidence_report_uses_the_setup(tmp_path, monkeypatch):
    monkeypatch.delenv("NETMON_MODEM_MOVE_AT", raising=False)
    choose("modem")
    blipmon.log_blips(drops(time.time() - 3600, "upstream"))
    data = evidence.gather(7)
    assert data["words"].gw == "modem"
    assert not ROUTER.search(json.dumps(data["drops"]))
    assert casefile.facts(dict(data, drop_list=[]))["network_layout"].startswith("Network layout:")
    assert open(evidence.build_pdf(tmp_path / "e.pdf", data), "rb").read(5) == b"%PDF-"


def test_the_ai_is_told_the_layout(monkeypatch):
    monkeypatch.delenv("NETMON_MODEM_MOVE_AT", raising=False)
    assert casefile.prompt({}) == casefile.PROMPT
    assert "NOT on the measured path" in casefile.prompt({"network_layout": netsetup.describe(netsetup.for_setup("modem"))})
    assert outage_summary.prompt({}) == outage_summary.PROMPT


def test_pages_can_ask_what_to_call_it_without_signing_in(monkeypatch):
    monkeypatch.delenv("NETMON_MODEM_MOVE_AT", raising=False)
    choose("combined")
    got = monitor_api.app.test_client().get("/network/setup").get_json()
    assert (got["chosen"], got["gw"], got["network_id"]) == ("combined", "modem/router", NET)


def test_no_sentence_is_left_with_an_unfilled_name(tmp_path, monkeypatch):
    """A part of a joined string missing its f prefix would print "{w.gw}" in a report."""
    import ast
    import pathlib
    left = []
    for path in pathlib.Path(netsetup.__file__).parent.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and re.search(r"\{[^{}]*\b(w|now_w)\.(gw|Gw|hop1|Hop1|either|at_modem)\b", node.value):
                left.append(f"{path.name}:{node.lineno}")
    assert not left
