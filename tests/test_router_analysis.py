"""Reading the router's lines for the Router Log page. Every address, name and key here is made up."""
import json
from datetime import datetime, timezone

import pytest

import blipmon
import router_analysis as ra
import router_log
from werkzeug.security import generate_password_hash

import config
import monitor_api
import share_server

NOW = 1796300000.0 - 1796300000.0 % 600 + 590
NET = "net-test0001"
HEAD = "<30>Dec  3 10:00:00 RT-TEST-0000 "
PHONE, CAMERA = "02:00:5e:00:00:01", "00:00:5e:00:00:02"
FAIL = "HTTPD: [LOGIN][https][APP] fail (203.0.113.7)"
KEY = "kernel: wl1: random key value: " + "AB12" * 16


@pytest.fixture
def log(tmp_path):
    ra._cache.clear()
    store = router_log.Store(tmp_path / "log")

    def add(message, ago=60, net=NET):
        store.add(HEAD + message, net, NOW - ago)
    add.dir = store.directory
    return add


def report(log, **kw):
    kw.setdefault("outages", [])
    kw.setdefault("blips", [])
    kw.setdefault("inventory", {})
    return ra.report(1, NET, now=NOW, directory=log.dir, **kw)


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.mark.parametrize("message, kind, process", [
    (FAIL, "login", "HTTPD"),
    ("WAN(0) Connection: WAN was restored.", "wan", "WAN"),
    (f"wlceventd: wlceventd_proc_event(1): eth3: Assoc {PHONE.upper()}, status: Successful (0), rssi:-51", "wifi", "wlceventd"),
    (f"hostapd: eth3: STA {PHONE} IEEE 802.11: disassociated", "wifi", "hostapd"),
    (f"dnsmasq-dhcp[12]: DHCPACK(br0) 192.168.88.9 {CAMERA} cam-example", "dhcp", "dnsmasq-dhcp"),
    ("dnsmasq[12]: using nameserver 198.51.100.1#53", "dns", "dnsmasq"),
    (KEY, "kernel", "kernel"),
    ("newthing[5]: something never seen before 42", "unrecognised", "newthing"),
])
def test_lines_are_sorted_by_kind_and_process(message, kind, process):
    assert ra.classify(message)[:2] == (kind, process)


def test_a_device_name_cannot_pass_itself_off_as_another_kind_of_line():
    for name in (FAIL, "WAN(0) Connection: WAN was restored."):
        kind, process, d = ra.classify(f"dnsmasq-dhcp[12]: DHCPACK(br0) 192.168.88.9 {CAMERA} {name}")
        assert (kind, process) == ("dhcp", "dnsmasq-dhcp") and d["hostname"] == name[:64]


def test_junk_rows_are_ignored():
    assert ra.parse("") is None and ra.parse("not\ta") is None and ra.parse("yesterday\tnet\tline") is None


def test_logins_are_split_by_outside_and_home_and_success_is_not_assumed(log):
    for ago in (3000, 2400, 1800, 1200, 600):
        log(FAIL, ago)
    log("HTTPD: [LOGIN][https][APP] captcha error (203.0.113.7)", 500)
    log("HTTPD: [LOGIN][http][Web] fail (192.168.88.23)", 400)
    r = report(log)
    L = r["logins"]
    assert (L["failed"], L["success"], L["outside"]["failed"], L["home"]["failed"]) == (7, 0, 6, 1)
    first = L["sources"][0]
    assert (first["ip"], first["where"], first["failed"], first["rejected"], first["usual_gap_s"]) == ("203.0.113.7", "outside", 5, 1, 600)
    assert sum(L["series"]["outside"]) == 6 and sum(L["series"]["home"]) == 1
    titles = [n["title"] for n in r["notes"]]
    assert "Login attempts from outside your network" in titles and "Successful logins are not seen" in titles


def test_a_reported_success_is_shown(log):
    log("dropbear[9]: Password auth succeeded for 'example' from 203.0.113.9:5000")
    r = report(log)
    assert r["logins"]["success"] == 1 and r["notes"][0]["title"] == "Successful logins reported"


@pytest.mark.parametrize("address, place", [("192.168.1.2", "home"), ("10.1.1.1", "home"), ("fe80::1", "home"), ("::ffff:192.168.1.2", "home"),
                                            ("203.0.113.7", "outside"), ("172.32.0.1", "outside"), ("nonsense", "unknown")])
def test_where_an_address_is(address, place):
    assert ra.where(address) == place


def test_wan_lines_are_set_beside_outages_and_drops(log):
    log("WAN(0) Connection: WAN was restored.", 3000)
    log("WAN(0) Connection: WAN was restored.", 100)
    log(FAIL, 7000)                                         # the lines cover the last 7000 s
    outages = [{"start": iso(NOW - 3100), "end": iso(NOW - 3020), "seconds": 80, "cause": "provider"},
               {"start": iso(NOW - 5000), "end": iso(NOW - 4900), "seconds": 100, "cause": "route"},
               {"start": iso(NOW - 80000), "end": iso(NOW - 79000), "seconds": 1000, "cause": "before logging began"},
               {"start": "garbage"}]
    drops = [{"target": "internet", "t": NOW - 3050, "seconds": 7, "confirmed": True},
             {"target": "internet", "t": NOW - 3040, "seconds": 30, "confirmed": False},
             {"target": "gateway", "t": NOW - 3040, "seconds": 30}]
    W = report(log, outages=outages, blips=drops)["wan"]
    late, early = W["events"]
    assert early["outage"]["seconds"] == 80 and (early["drops"], early["longest_drop"]) == (1, 7)
    assert late["outage"] is None and late["drops"] == 0
    assert (W["restored"], W["lost"], W["outages"], W["lines_near_outage"]) == (2, 0, 2, 1)
    assert [o["cause"] for o in W["outages_without_line"]] == ["route"]
    assert 0 < W["chance_percent"] < 15


def test_one_join_or_departure_written_several_times_counts_once(log):
    for start in (4000, 3700, 3400, 3100):
        log(f"wlceventd: wlceventd_proc_event(1): eth3: Deauth_ind {PHONE.upper()}, status: 0, reason: Leaving (3), rssi:0", start + 5)
        log(f"wlceventd: wlceventd_proc_event(2): eth3: Disassoc {PHONE.upper()}, status: 0, reason: Leaving (8), rssi:0", start + 5)
        log(f"hostapd: eth3: STA {PHONE} IEEE 802.11: disassociated", start + 5)
        log(f"wlceventd: wlceventd_proc_event(3): eth3: Assoc {PHONE.upper()}, status: Successful (0), rssi:-55", start)
        log(f"hostapd: eth3: STA {PHONE} IEEE 802.11: associated", start)
    log(f"wlceventd: wlceventd_proc_event(4): eth3: Auth {CAMERA.upper()}, status: Failure (1), rssi:-80", 50)
    r = report(log, inventory={PHONE: {"mac": PHONE, "name": "Example phone", "known": True}})
    by = {w["mac"]: w for w in r["wifi"]}
    assert (by[PHONE]["joins"], by[PHONE]["leaves"], by[PHONE]["rssi"], by[PHONE]["usual_rejoin_s"]) == (4, 4, -55, 300)
    assert by[PHONE]["familiar"] == "known" and by[PHONE]["private_address"] and sum(by[PHONE]["series"]) == 8
    assert by[CAMERA]["failed"] == 1 and by[CAMERA]["familiar"] == "unlisted"
    assert [d["mac"] for d in r["unfamiliar"]] == [CAMERA]


def test_dhcp_devices_and_ones_not_approved(log):
    log(f"dnsmasq-dhcp[12]: DHCPDISCOVER(br0) {CAMERA}", 90)
    log(f"dnsmasq-dhcp[12]: DHCPACK(br0) 192.168.88.9 {CAMERA} cam-example", 80)
    r = report(log, inventory={CAMERA: {"mac": CAMERA, "known": False}})
    (d,) = r["dhcp"]["devices"]
    assert (d["ip"], d["hostname"], d["familiar"], d["messages"]) == ("192.168.88.9", "cam-example", "unapproved", 2)
    assert r["dhcp"]["types"] == {"DISCOVER": 1, "ACK": 1} and r["unfamiliar"][0]["ip"] == "192.168.88.9"


def test_key_values_never_leave(log):
    log(KEY)
    log("odd[1]: passphrase=hunter2example and " + "cd34" * 10)
    everything = json.dumps([report(log), ra.lines(1, NET, now=NOW, directory=log.dir)])
    assert "AB12AB12" not in everything and "hunter2example" not in everything and "cd34cd34" not in everything
    assert "[hidden]" in everything
    assert len(ra.lines(1, NET, search="value: [hidden]", now=NOW, directory=log.dir)["lines"]) == 1
    (kind,) = [t["shape"] for t in report(log)["types"] if t["kind"] == "kernel"]
    assert len(ra.lines(1, NET, sort=kind, now=NOW, directory=log.dir)["lines"]) == 1
    assert ra.lines(1, NET, search="AB12AB12", now=NOW, directory=log.dir)["lines"] == []          # nor can it be searched for


def test_unrecognised_lines_are_grouped_and_limited(log, monkeypatch):
    monkeypatch.setattr(ra, "SHAPES_MAX", 3)
    for i in range(3):
        log(f"newthing: reading {i} of sensor", 300 - i)
    for word in ("alpha", "beta", "gamma", "delta"):
        log(f"newthing: {word}")
    r = report(log)
    top = {u["shape"]: u["n"] for u in r["unrecognised"]}
    assert top["newthing: reading N of sensor"] == 3 and top[ra.OTHER_SHAPES] == 2 and r["unrecognised_sorts"] == 4


def test_message_types_are_compared_with_chance_near_trouble(log):
    log(FAIL, 10000)
    for ago in (1000, 995, 990):
        log("newthing: link wobble", ago)
    r = report(log, outages=[{"start": iso(NOW - 1010), "end": iso(NOW - 980), "seconds": 30}],
               blips=[{"target": "internet", "t": NOW - 1005, "seconds": 20}, {"target": "internet", "t": NOW - 5000, "seconds": 3}])
    wobble = next(t for t in r["types"] if t["shape"] == "newthing: link wobble")
    assert wobble["near_outage"]["near"] == 3 and wobble["near_outage"]["expected"] < 0.1
    assert wobble["near_drop"]["near"] == 3 and r["near"]["drop"]["times"] == 1                    # the 3 s drop is not counted
    assert r["timeline"]["drops"][0]["s"] == 3 and len(r["timeline"]["outages"]) == 1


def test_dhcp_lines_with_different_device_names_are_one_type(log):
    for i, name in enumerate(("kitchen", "porch")):
        log(f"dnsmasq-dhcp[12]: DHCPACK(br0) 192.168.88.{i + 2} {CAMERA} {name}")
    assert [t["n"] for t in report(log)["types"]] == [2]


def test_range_location_and_files_that_grow_or_vanish(log):
    log("newthing: too old", 90000)
    log("newthing: elsewhere", 60, net="net-other")
    log(FAIL, 50)
    assert report(log)["total"] == 1
    assert ra.report(1, None, now=NOW, directory=log.dir, outages=[], blips=[], inventory={})["total"] == 2
    log(FAIL, 40)
    newest = router_log.segments(log.dir)[-1]
    with open(newest, "a") as f:
        f.write(datetime.fromtimestamp(NOW - 30).astimezone().isoformat() + f"\t{NET}\t{HEAD}{FAIL}")    # not finished yet
    assert report(log)["total"] == 2
    with open(newest, "a") as f:
        f.write("\n")
    assert report(log)["total"] == 3
    for p in router_log.segments(log.dir):
        p.unlink()
    empty = report(log)
    assert empty["total"] == 0 and empty["times"] == [] and empty["notes"][0]["title"] == "No router lines in this period"


def test_listing_filters_pages_and_shows_the_lines_around_a_moment(log):
    for i in range(25):
        log(f"newthing: item {i:02d}", 1000 - i)
    log(FAIL, 10)
    get = lambda **kw: ra.lines(1, NET, now=NOW, directory=log.dir, **kw)
    first = get(limit=10)
    log("newthing: arrived meanwhile", 1)
    second = get(limit=10, before=first["next"])
    assert [l["text"][-2:] for l in second["lines"]][:2] == ["15", "14"]
    assert [l["kind"] for l in get(kind="login")["lines"]] == ["login"]
    assert len(get(process="newthing", limit=500)["lines"]) == 26
    assert len(get(search="ITEM 0")["lines"]) == 10
    assert len(get(sort="newthing: item N", limit=500)["lines"]) == 25
    assert len(get(at=NOW - 1000, window=10)["lines"]) == 11
    assert get(before="../../etc/passwd:1", limit=1)["lines"]                                       # a made-up cursor is ignored


# ----------------------------------------------------------------- who may read it
@pytest.fixture
def client():
    with open(config.API_CREDENTIALS_FILE, "w") as f:
        f.write("admin:" + generate_password_hash("pw"))
    ra._cache.clear()
    return monitor_api.app.test_client()


@pytest.mark.parametrize("path", ["/router-log", "/router-log/lines"])
def test_router_log_data_needs_the_login_and_is_not_stored(client, path):
    assert client.get(path).status_code == 401
    ok = client.get(path, auth=("admin", "pw"))
    assert ok.status_code == 200 and ok.headers["Cache-Control"] == "no-store"
    assert share_server.app.test_client().get(path).status_code == 404                              # never on the share links


def test_the_routes_read_the_stored_lines_and_refuse_bad_numbers(client):
    import time
    router_log.Store().add(HEAD + FAIL, NET, time.time() - 5)
    blipmon.log_blips([])
    body = client.get("/router-log?days=1", auth=("admin", "pw")).get_json()
    assert body["total"] == 1 and body["logins"]["outside"]["failed"] == 1
    assert len(client.get("/router-log/lines?q=203.0.113", auth=("admin", "pw")).get_json()["lines"]) == 1
    for bad in ("limit=x", "at=nan", "at=1&window=inf"):
        assert client.get("/router-log/lines?" + bad, auth=("admin", "pw")).status_code == 400


# ----------------------------------------------------------------- router lines beside outages and on the Timeline
def test_only_wan_lines_and_successful_logins_go_beside_outages(log):
    log("WAN(0) Connection: WAN was restored.", 600)
    log("WAN(0) Connection: WAN was restored.", 590)
    log("WAN(0) Connection: WAN was restored.", 100)
    log(FAIL, 300)
    log("HTTPD: [LOGIN][https][APP] successful (203.0.113.7)", 200)
    found = ra.key_events(1, NET, now=NOW, directory=log.dir)
    assert [e["type"] for e in found] == ["wan", "wan", "login", "wan"]
    shown = ra.timeline_events(found)
    assert [e["title"] for e in shown] == ["Router: internet link restored", "Router: successful login", "Router: internet link restored"]
    assert "(2 lines)" in shown[0]["detail"] and shown[1]["severity"] == "critical" and all(e["kind"] == "router" for e in shown)
    assert ra.key_events(1, "net-elsewhere", now=NOW, directory=log.dir) == []


def test_router_lines_reach_the_timeline_only_behind_the_login(client):
    import time
    router_log.Store().add(HEAD + "WAN(0) Connection: WAN was restored.", NET, time.time() - 5)
    for path in ("/events?router=1", "/router-log/events"):
        assert client.get(path).status_code == 401
        assert share_server.app.test_client().get(path).status_code == 404
    ok = client.get("/events?router=1&network=all", auth=("admin", "pw"))
    assert ok.headers["Cache-Control"] == "no-store" and any(e["kind"] == "router" for e in ok.get_json()["events"])
    assert not any(e["kind"] == "router" for e in client.get("/events?network=all", auth=("admin", "pw")).get_json()["events"])
    assert client.get("/router-log/events?network=all", auth=("admin", "pw")).get_json()["events"][0]["type"] == "wan"


# ----------------------------------------------------------------- corrected drop lengths say so
def test_corrected_drop_lengths_are_marked_where_they_are_reported():
    import insights
    import outage_diag
    entry = {"start": "2026-12-04T10:00:00Z", "end": "2026-12-04T10:05:00Z", "network_id": NET}
    t = datetime(2026, 12, 4, 10, 1, tzinfo=timezone.utc).timestamp()
    plain = {"t": t, "seconds": 30, "target": "internet", "where": "beyond", "network_id": NET}
    fixed = {**plain, "t": t + 60, "seconds": 80, "seconds_before": 100, "seconds_estimated": True}
    assert "estimated" not in outage_diag.offline(entry, [plain])
    assert outage_diag.offline(entry, [plain, fixed]) == {"offline_seconds": 110, "longest_drop_seconds": 80, "drops": 2, "estimated": True}
    r = insights.blip_report([plain, fixed], 1)
    assert any("corrected estimate" in f for f in r["findings"]) and [w["estimated"] for w in r["worst"]] == [True, False]
    assert not any("corrected estimate" in f for f in insights.blip_report([plain], 1)["findings"])


# ----------------------------------------------------------------- alerts and what is saved
def test_key_values_are_removed_before_a_line_is_saved():
    line = router_log.clean((HEAD + KEY).encode())
    assert line.endswith("random key value: [hidden]") and "AB12" not in line
    assert ra.parse(f"{iso(NOW)}\t{NET}\t{line}")["kind"] == "kernel" and ra.parse(f"{iso(NOW)}\t{NET}\t{line}")["key"]


def test_only_outside_logins_that_did_not_fail_raise_the_alert(log):
    log(FAIL, 300)
    log("HTTPD: [LOGIN][http][Web] successful (192.168.88.23)", 200)
    assert ra.outside_logins(3600, NET, now=NOW, directory=log.dir) == []
    log("HTTPD: [LOGIN][https][APP] successful (203.0.113.7)", 100)
    log("HTTPD: [LOGIN][https][APP] welcome (203.0.113.8)", 50)
    assert len(ra.outside_logins(3600, NET, now=NOW, directory=log.dir)) == 2
    assert ra.outside_logins(60, NET, now=NOW, directory=log.dir)[0][2] == "203.0.113.8"


def test_long_repeating_drops_and_outside_logins_are_alert_rules(monkeypatch):
    import alerts
    rules = {r["id"]: r for r in alerts.effective_rules()}
    drop = lambda ago, s, **kw: {"t": NOW - ago, "seconds": s, "target": "internet", "network_id": NET, **kw}
    monkeypatch.setattr(blipmon, "load_blips", lambda nid, since: [b for b in
                        (drop(1500, 180), drop(1000, 200), drop(500, 170), drop(400, 20), drop(300, 90, confirmed=False), drop(4000, 300)) if b["t"] >= since])
    r = rules["repeating_drops"]
    assert alerts.measure(r, NET, now=NOW) == 3 and alerts.breached(r, 3, r["threshold"])
    monkeypatch.setattr(ra, "outside_logins", lambda *a: [1])
    r = rules["router_login"]
    assert alerts.measure(r, NET, now=NOW) == 1 and r["severity"] == "critical"
    for rid in ("repeating_drops", "router_login"):
        assert alerts.render(rules[rid], 3, rules[rid]["threshold"], {"down": 0})
