"""ARP/duplicate-IP detection and the open-port scan."""
import arp_watch

GW = "192.168.77.1"
ROUTER, PHONE, LAPTOP, EVIL = "aa:00:00:00:00:01", "aa:00:00:00:00:02", "aa:00:00:00:00:03", "ee:00:00:00:00:99"


def run(neigh, state, now):
    return arp_watch.analyse(neigh, GW, state, now, {PHONE: "Phone", LAPTOP: "Laptop"})


def test_steady_network_raises_nothing():
    state = {}
    for t in (0, 300, 600):
        findings, state = run({GW: ROUTER, "192.168.77.20": PHONE}, state, t)
        assert findings == []


def test_dhcp_reassignment_after_the_old_owner_left_is_not_a_conflict():
    f, state = run({GW: ROUTER, "192.168.77.20": PHONE}, {}, 0)
    f, state = run({GW: ROUTER}, state, 3600)                          # phone gone
    f, state = run({GW: ROUTER, "192.168.77.20": LAPTOP}, state, 7200)  # laptop leased the same address later
    assert f == []


def test_two_devices_fighting_over_an_ip_is_a_conflict():
    f, state = run({GW: ROUTER, "192.168.77.20": PHONE}, {}, 0)
    f, state = run({GW: ROUTER, "192.168.77.20": LAPTOP, "192.168.77.21": PHONE}, state, 300)   # old owner still online elsewhere
    assert [x["kind"] for x in f] == ["ip_conflict"] and "Phone" in f[0]["detail"] and "Laptop" in f[0]["detail"]


def test_flapping_owner_is_a_conflict_and_alerts_are_rate_limited():
    state, kinds = {}, []
    for t, mac in [(0, PHONE), (300, LAPTOP), (600, PHONE), (900, LAPTOP)]:
        f, state = run({GW: ROUTER, "192.168.77.20": mac}, state, t)
        kinds += [x["kind"] for x in f]
    assert kinds == ["ip_conflict"]                                      # once, not on every scan


def test_gateway_hardware_address_flapping_is_critical():
    state, found = {}, []
    for t, mac in [(0, ROUTER), (300, EVIL), (600, ROUTER)]:
        f, state = run({GW: mac}, state, t)
        found += f
    assert [x["severity"] for x in found] == ["critical"] and found[0]["kind"] == "gateway_mac_flap"


def test_a_single_gateway_change_is_not_flagged_here():
    f1, state = run({GW: ROUTER}, {}, 0)
    f2, state = run({GW: EVIL}, state, 300)       # router replaced: network identity changes instead (see network_change)
    assert f2 == []


def test_one_device_answering_for_many_addresses_is_flagged():
    neigh = {GW: ROUTER, **{f"192.168.77.{n}": EVIL for n in range(100, 110)}}
    f, _ = run(neigh, {}, 0)
    assert [x["kind"] for x in f] == ["many_ips"]
    f, _ = run({GW: ROUTER, **{f"192.168.77.{n}": ROUTER for n in range(100, 110)}}, {}, 0)   # the router itself may do this
    assert f == []


def test_watch_arp_records_events_and_alerts(monkeypatch, net, register_networks):
    import alerts
    import device_scan
    import events
    register_networks(net)
    sent = []
    monkeypatch.setattr(alerts, "deliver", lambda t, b, s, st=None: sent.append((t, s)) or [])
    device_scan.watch_arp(net, {GW: ROUTER, "192.168.77.20": PHONE}, GW, now=0)
    device_scan.watch_arp(net, {GW: ROUTER, "192.168.77.20": LAPTOP, "192.168.77.21": PHONE}, GW, now=300)
    assert sent == [("Two devices are using 192.168.77.20", "warning")]
    assert [e["kind"] for e in events.list_events(10 ** 9)] == ["arp"]


# ------------------------------------------------------------------ port scan
import port_scan


def test_risk_table_is_sane():
    for port, (service, risk, why) in port_scan.PORTS.items():
        assert risk in ("high", "medium", "low", "info") and service and why, port
    assert port_scan.PORTS[23][1] == "high" and port_scan.PORTS[22][1] == "info"


def test_scan_host_reports_only_open_ports():
    assert port_scan.scan_host("10.0.0.5", check=lambda ip, p: p in (22, 23, 8080)) == [22, 23, 8080]


def test_first_scan_is_a_baseline_then_new_risky_ports_are_reported():
    new, first = port_scan.merge("n1", {PHONE: [22, 80, 23]}, now=1000)
    assert new == [] and first == [PHONE]                        # baseline: nothing "new"
    new, first = port_scan.merge("n1", {PHONE: [22, 80, 23, 3389, 8080]}, now=2000)
    assert new == [(PHONE, 3389)] and first == []                # 8080 is low risk: recorded, not reported
    new, _ = port_scan.merge("n1", {PHONE: [22, 80, 23, 3389, 8080]}, now=3000)
    assert new == []                                              # not new any more


def test_closed_ports_disappear_and_reopening_is_not_new_again():
    port_scan.merge("n1", {PHONE: [23]}, now=1000)
    port_scan.merge("n1", {PHONE: []}, now=2000)
    import devices
    devices.merge_scan("n1", {PHONE: {"ip": "10.0.0.2"}})
    assert port_scan.summary("n1") == []                          # closed: not listed
    new, _ = port_scan.merge("n1", {PHONE: [23]}, now=3000)
    assert new == []                                              # it was seen before


def test_accepting_a_port_removes_it_from_the_risky_list(net, register_networks):
    import devices
    register_networks(net)
    devices.merge_scan(net, {PHONE: {"ip": "10.0.0.2"}})
    port_scan.merge(net, {PHONE: [23, 445]}, now=1000)
    assert {p["port"] for d, p in port_scan.risky_unaccepted(net)} == {23, 445}
    port_scan.accept(net, PHONE, 23)
    assert {p["port"] for d, p in port_scan.risky_unaccepted(net)} == {445}
    assert "445" in port_scan.detail_text() and "23 Telnet" not in port_scan.detail_text()
    try:
        port_scan.accept(net, PHONE, 9999)
        raise AssertionError
    except KeyError:
        pass


def test_ports_api_requires_login_and_accepts(net, register_networks, influx):
    import base64
    import devices
    from werkzeug.security import generate_password_hash
    import config
    import monitor_api
    register_networks(net)
    open(config.API_CREDENTIALS_FILE, "w").write("admin:" + generate_password_hash("secret"))
    c = monitor_api.app.test_client()
    auth = {"Authorization": "Basic " + base64.b64encode(b"admin:secret").decode()}
    assert c.get("/ports").status_code == 401 and c.post(f"/ports/{PHONE}/23/accept", json={}).status_code == 401
    devices.merge_scan(net, {PHONE: {"ip": "10.0.0.2"}})
    port_scan.merge(net, {PHONE: [23]}, now=1000)
    assert c.get("/ports", headers=auth).get_json()["devices"][0]["ports"][0]["port"] == 23
    assert c.post(f"/ports/{PHONE}/23/accept", json={"accepted": True}, headers=auth).status_code == 200
    assert c.post(f"/ports/{PHONE}/9999/accept", json={}, headers=auth).status_code == 404
