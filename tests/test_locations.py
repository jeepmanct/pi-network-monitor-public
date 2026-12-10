"""Per-location behaviour: settings, identity, link baseline, filtering, move detection."""

import pytest

import config
import events
import link_health
import netsettings
import network_id
import outage_diag
import service_check
from datetime import datetime, timedelta, timezone


def test_legacy_settings_adopted_once_into_the_only_location(register_networks, net):
    register_networks(net)
    (config.DATA_DIR / "plan.json").write_text('{"down": 500, "up": 35}')
    (config.DATA_DIR / "services.json").write_text('[{"name": "My Radio", "url": "https://example.com/"}]')
    assert netsettings.plan(net) == {"down": 500, "up": 35}
    assert [s["name"] for s in service_check.load_services(net)] == ["My Radio"]
    assert (config.DATA_DIR / "plan.json.migrated").exists()


def test_a_second_location_starts_empty(register_networks, net):
    register_networks(net)
    netsettings.update(net, {"plan": {"down": 500, "up": 35}, "lan_peer": "192.168.77.250"})
    register_networks("net-other")
    assert netsettings.plan("net-other") == {"down": 0, "up": 0}
    assert netsettings.lan_peer("net-other") == ("", 5201)
    assert [s["name"] for s in service_check.load_services("net-other")][:1] == ["Google"]   # defaults
    assert netsettings.plan(net)["down"] == 500


@pytest.mark.parametrize("bad", [{"lan_peer": "bad host!"}, {"plan": {"down": -1}}, {"lan_port": 99999},
                                 {"services": [{"name": "x", "url": "ftp://y"}]}])
def test_settings_validation_rejects_bad_input(net, register_networks, bad):
    register_networks(net)
    with pytest.raises(ValueError):
        netsettings.update(net, bad)


def _link(speed):
    return {"carrier": True, "duplex": "full", "speed": speed, "carrier_changes": 1,
            "counters": {k: 0 for k in link_health.ERROR_COUNTERS + link_health.DROP_COUNTERS}}


def test_ethernet_baseline_is_per_location():
    _, _, st = link_health.evaluate(_link(1000), {}, 1, "net-home")
    _, _, st = link_health.evaluate(_link(1000), st, 2, "net-home")
    m, ev, st = link_health.evaluate(_link(100), st, 3, "net-away")
    assert m["link_downgraded"] == 0 and ev == []          # normal for a 100 Mbps port somewhere else
    m, _, st = link_health.evaluate(_link(100), st, 4, "net-home")
    assert m["link_downgraded"] == 1                       # but a real downgrade at home


def test_link_counter_reset_after_reboot_counts_from_zero():
    base = _link(1000)
    _, _, st = link_health.evaluate(base, {}, 1, "n")
    high = _link(1000); high["counters"]["rx_errors"] = 40
    _, _, st = link_health.evaluate(high, st, 2, "n")
    low = _link(1000); low["counters"]["rx_errors"] = 5
    m, _, _ = link_health.evaluate(low, st, 3, "n")
    assert m["link_errors_delta"] == 5


def test_events_and_outages_are_filtered_by_location(isolated):
    events.record("outage", "Home outage", network_id="net-home", influx=False)
    events.record("alert", "Away alert", network_id="net-away", influx=False)
    events.record("network_change", "Moved", network_id="net-away", influx=False)
    home = [e["title"] for e in events.list_events(1, network_id="net-home")]
    assert "Home outage" in home and "Away alert" not in home and "Moved" in home   # moves always show
    assert len(events.list_events(1)) == 3
    now = datetime.now(timezone.utc)
    outage_diag.finish(now - timedelta(minutes=5), now, 300, network_id="net-home")
    outage_diag.finish(now - timedelta(minutes=2), now, 120, network_id="net-away")
    assert len(outage_diag.load_log("net-home")) == 1 and len(outage_diag.load_log()) == 2


def test_event_key_makes_recording_idempotent(isolated):
    assert events.record("outage", "x", key="k1", network_id="n", influx=False)
    assert events.record("outage", "x", key="k1", network_id="n", influx=False) is None


def test_network_identity_is_sticky_when_the_gateway_vanishes(monkeypatch):
    seq = iter(["net-home", "unknown", "unknown"])
    monkeypatch.setattr(network_id, "_compute_network_id", lambda: next(seq))
    monkeypatch.setattr(network_id, "_boot_time", lambda: 1000)
    assert network_id.get_network_id() == "net-home"
    assert network_id.get_network_id() == "net-home"        # cable out: keep the last known location
    monkeypatch.setattr(network_id, "_boot_time", lambda: 2000)   # rebooted: maybe carried elsewhere
    assert network_id.get_network_id() == "unknown"


def test_network_change_is_announced_and_state_cleared(monkeypatch, register_networks):
    import alerts
    import network_change
    register_networks("net-a", "net-b")
    sent = []
    monkeypatch.setattr(alerts, "deliver", lambda t, b, s, st=None: sent.append((t, s)) or [])
    import weather
    monkeypatch.setattr(weather, "collect", lambda net_id=None: None)               # no real weather lookups in tests
    monkeypatch.setattr(network_change, "get_network_id", lambda: "net-a")
    assert network_change.check() is None                   # first run just learns where it is
    (config.STATE_DIR / "net_down_start.txt").write_text("x")
    monkeypatch.setattr(network_change, "get_network_id", lambda: "net-b")
    change = network_change.check()
    assert change["from"] == "net-a" and change["to"] == "net-b"
    assert ("Moved to a new network", "warning") in sent
    assert not (config.STATE_DIR / "net_down_start.txt").exists()
    assert network_change.check() is None                   # same network again: silent


def test_cached_identity_is_voided_by_a_reboot(monkeypatch):
    """Power off at one site, power on at another: the clock restarts at the old shutdown time, so a
    cached answer from the old router looks fresh. It must not be believed after a reboot."""
    import network_id
    monkeypatch.setattr(network_id, "CACHE_TTL", 300)         # the harness turns the cache off; this test needs it
    ids = iter(["net-old", "net-new"])
    monkeypatch.setattr(network_id, "_compute_network_id", lambda: next(ids))
    monkeypatch.setattr(network_id, "_boot_time", lambda: 1000)
    assert network_id.get_network_id() == "net-old"
    assert network_id.get_network_id() == "net-old"          # same boot, within the cache window: cached
    monkeypatch.setattr(network_id, "_boot_time", lambda: 5000)
    assert network_id.get_network_id() == "net-new"          # rebooted: looked up again


# ---- a router swap: two network ids, one place -------------------------------------------------------------------------------------
def test_linking_two_networks_makes_them_one_place_without_touching_either(register_networks):
    register_networks("net-aaaaaaaa", "net-bbbbbbbb", "net-cccccccc")
    assert network_id.same_location_ids("net-bbbbbbbb") == ["net-bbbbbbbb"]
    assert network_id.set_same_location("net-bbbbbbbb", "net-aaaaaaaa") == ["net-aaaaaaaa", "net-bbbbbbbb"]
    assert network_id.same_location_ids("net-aaaaaaaa") == network_id.same_location_ids("net-bbbbbbbb")
    assert network_id.same_location_ids("net-cccccccc") == ["net-cccccccc"]          # an unrelated place is untouched
    assert {n["id"] for n in network_id.list_networks()} == {"net-aaaaaaaa", "net-bbbbbbbb", "net-cccccccc"}   # nothing merged
    network_id.clear_same_location("net-bbbbbbbb")
    assert network_id.same_location_ids("net-bbbbbbbb") == ["net-bbbbbbbb"]


def test_linking_rejects_unknown_or_malformed_ids_and_self_links(register_networks):
    register_networks("net-aaaaaaaa")
    for bad in ("net-bbbbbbbb", "x' OR 1=1 --", ""):
        with pytest.raises(ValueError):
            network_id.set_same_location("net-aaaaaaaa", bad)
    assert network_id.set_same_location("net-aaaaaaaa", "net-aaaaaaaa") == ["net-aaaaaaaa"]


def test_chained_links_resolve_to_one_group(register_networks):
    register_networks("net-aaaaaaaa", "net-bbbbbbbb", "net-cccccccc")
    network_id.set_same_location("net-bbbbbbbb", "net-aaaaaaaa")
    network_id.set_same_location("net-cccccccc", "net-bbbbbbbb")
    assert network_id.same_location_ids("net-cccccccc") == ["net-aaaaaaaa", "net-bbbbbbbb", "net-cccccccc"]


def test_events_of_a_linked_place_show_together_and_other_places_stay_out(isolated):
    events.record("outage", "Old router outage", network_id="net-aaaaaaaa", influx=False)
    events.record("outage", "New router outage", network_id="net-bbbbbbbb", influx=False)
    events.record("outage", "Elsewhere", network_id="net-cccccccc", influx=False)
    titles = lambda ids: {e["title"] for e in events.list_events(1, network_id=ids)}
    assert titles(["net-aaaaaaaa", "net-bbbbbbbb"]) == {"Old router outage", "New router outage"}
    assert titles("net-bbbbbbbb") == {"New router outage"}                           # a single id still means one router


def test_the_metric_filter_covers_the_whole_place_but_an_explicit_id_stays_single(register_networks, monkeypatch):
    import monitor_api
    register_networks("net-aaaaaaaa", "net-bbbbbbbb")
    network_id.set_same_location("net-bbbbbbbb", "net-aaaaaaaa")
    monkeypatch.setattr(monitor_api, "get_network_id", lambda: "net-bbbbbbbb")
    with monitor_api.app.test_request_context("/x"):
        assert monitor_api.resolve_network_filter() == "(network_id = 'net-aaaaaaaa' OR network_id = 'net-bbbbbbbb' OR network_id = '')"
    with monitor_api.app.test_request_context("/x?network=net-aaaaaaaa"):
        assert monitor_api.resolve_network_filter() == "network_id = 'net-aaaaaaaa'"
