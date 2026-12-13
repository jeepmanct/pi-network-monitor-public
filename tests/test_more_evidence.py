"""More points watched once a second during drops: the provider's routers and DNS server, IPv6, and ordinary TCP/DNS traffic."""
import json
import struct
import threading

import blipmon
import casefile
import dnsprobe
import drop_points


# ------------------------------------------------------------------ DNS helper
def _reply(qid, name, answers, rtype=1, rcode=0):
    q = dnsprobe.build_query(name, qid, rtype)
    head = struct.pack(">HHHHHH", qid, 0x8180 | rcode, 1, len(answers), 0, 0)
    body = q[12:]
    for a in answers:
        rdata = bytes(int(x) for x in a.split(".")) if rtype == 1 else bytes([len(a)]) + a.encode()
        body += b"\xc0\x0c" + struct.pack(">HHIH", rtype, 1, 60, len(rdata)) + rdata
    return head + body


def test_dns_answers_are_read_and_wrong_replies_refused():
    assert dnsprobe.parse_answer(_reply(7, "whoami.akamai.net", ["198.51.100.153"]), 7) == ["198.51.100.153"]
    assert dnsprobe.parse_answer(_reply(7, "x.origin.asn.cymru.com", ["64500 | 198.51.100.0/24 | US"], rtype=16), 7, dnsprobe.TXT) == ["64500 | 198.51.100.0/24 | US"]
    for bad in (_reply(8, "a.b", ["1.2.3.4"]), _reply(7, "a.b", [], rcode=3), b"\0" * 5):
        try:
            dnsprobe.parse_answer(bad, 7)
            raise AssertionError("accepted a bad reply")
        except ValueError:
            pass


# ------------------------------------------------------------- probe loop
def test_traffic_probe_counts_failures_like_lost_pings():
    tr, results, clock = blipmon.Tracker("tcp"), iter([12.0, None, None, 15.0]), iter([100.0, 101.0, 102.0, 103.0])
    loop = blipmon.ProbeLoop("tcp", "8.8.8.8", tr, threading.Lock(), lambda ip: next(results), clock=lambda: next(clock))
    for _ in range(4):
        loop.once()
    stats, blips = tr.flush()
    assert stats["sent"] == 4 and stats["loss"] == 50.0 and blips == [(101.0, 2)]


# ------------------------------------------------------------- which points
SNAP = {"network_id": "n", "target": "8.8.8.8", "hops": [
    {"ttl": 1, "ip": "192.168.1.1", "loss": 40}, {"ttl": 2, "ip": "10.0.0.2", "loss": 0},
    {"ttl": 3, "ip": "198.51.100.3", "loss": 0}, {"ttl": 4, "ip": "198.51.100.4", "ips": ["198.51.100.4", "198.51.100.44"], "loss": 0},
    {"ttl": 5, "ip": "198.51.100.5", "loss": 0}, {"ttl": 6, "ip": "198.51.100.6", "loss": 0},
    {"ttl": 7, "ip": "203.0.113.7", "loss": 70}, {"ttl": 8, "ip": "203.0.113.8", "loss": 0}, {"ttl": 9, "ip": "8.8.8.8", "loss": 0}]}
OWNERS = {"198.51.100.4": {"asn": 64500}, "198.51.100.153": {"asn": 64500}, "203.0.113.7": {"asn": 15169},
          "203.0.113.8": {"asn": 15169}, "8.8.8.8": {"asn": 15169}}


def test_deeper_router_is_the_last_provider_hop_before_another_network():
    yes = lambda ip: True
    assert blipmon.core_hop(SNAP, "198.51.100.3", answers=yes, owner=OWNERS.get, provider_ip="198.51.100.153") == "198.51.100.6"
    assert blipmon.core_hop(SNAP, "198.51.100.3", answers=lambda ip: ip != "198.51.100.6", owner=OWNERS.get) == "198.51.100.5"
    assert blipmon.core_hop(SNAP, "198.51.100.3", answers=yes, owner=lambda ip: None) == "198.51.100.5"      # no owners known: two further on
    named = json.loads(json.dumps(SNAP))
    named["hops"][4]["name"] = "rtr1.wan.example.cv.net"
    assert blipmon.core_hop(named, "198.51.100.3", answers=yes, owner=lambda ip: None) == "198.51.100.5"     # named like the provider
    assert blipmon.core_hop(SNAP, "1.2.3.4", answers=yes, owner=OWNERS.get) is None                       # not on the route


def test_a_google_router_name_is_not_taken_for_the_provider(monkeypatch):
    named = json.loads(json.dumps(SNAP))
    named["hops"][6]["name"] = "lga25s.1e100.net"
    assert blipmon.provider_domain(named) is None
    monkeypatch.setenv("NETMON_PROVIDER_DOMAIN", "cv.net")
    assert blipmon.provider_domain(named) == "cv.net"


def _targets(monkeypatch, tmp_path, snap=SNAP):
    monkeypatch.setattr(blipmon.config, "DATA_DIR", tmp_path)
    (tmp_path / "path_snapshot.json").write_text(json.dumps(snap))
    monkeypatch.setattr(blipmon, "default_gateway", lambda: "192.168.1.1")
    monkeypatch.setattr(blipmon, "ipv6_target", lambda: None)
    monkeypatch.setattr(blipmon, "provider_dns", lambda gw: "198.51.100.153")
    monkeypatch.setattr(blipmon, "isp_hop", lambda nid, gw: "198.51.100.3")
    monkeypatch.setattr(blipmon, "core_hop", lambda snap, isp, provider_ip=None: "198.51.100.6")


def test_watched_provider_hops_are_kept_while_on_the_route(monkeypatch, tmp_path):
    _targets(monkeypatch, tmp_path)
    t = blipmon.wanted_targets("n")
    assert (t["isp"], t["isp2"], t["isp_dns"], t["tcp"], t["dns"]) == ("198.51.100.3", "198.51.100.6", "198.51.100.153", "8.8.8.8", "1.1.1.1")
    kept = blipmon.wanted_targets("n", {"isp": "198.51.100.44", "isp2": "198.51.100.5"})       # .148 is an alternative address of hop 4
    assert kept["isp"] == "198.51.100.44" and kept["isp2"] == "198.51.100.5"
    assert blipmon.wanted_targets("n", {"isp": "198.51.100.44"}, drop=("isp",))["isp"] == "198.51.100.3"
    assert blipmon.wanted_targets("n", {"isp": "9.9.9.1"})["isp"] == "198.51.100.3"           # left the route: chosen again


def test_traffic_probes_and_ipv6_can_be_switched(monkeypatch, tmp_path):
    _targets(monkeypatch, tmp_path)
    monkeypatch.setenv("NETMON_TRAFFIC_PROBES", "off")
    assert "tcp" not in blipmon.wanted_targets("n") and "dns" not in blipmon.wanted_targets("n")
    monkeypatch.undo()
    run = lambda *a, **k: type("R", (), {"stdout": "default via fe80::1 dev eth0"})()
    assert blipmon.ipv6_target(run) == "2001:4860:4860::8888"
    assert blipmon.ipv6_target(lambda *a, **k: type("R", (), {"stdout": ""})()) is None
    monkeypatch.setenv("NETMON_PING_TARGET_V6", "off")
    assert blipmon.ipv6_target(run) is None


def test_provider_dns_is_found_through_the_modem_and_must_answer_pings(monkeypatch):
    blipmon._resolver.update(t=0, ip=None, via=None)
    assert blipmon.provider_dns("192.168.1.1", now=1000, find=lambda gw: "198.51.100.153", answers=lambda ip: True) == "198.51.100.153"
    assert blipmon.provider_dns("192.168.1.1", now=1100, find=lambda gw: "1.1.1.1", answers=lambda ip: True) == "198.51.100.153"   # cached
    blipmon._resolver.update(t=0)
    assert blipmon.provider_dns("192.168.1.1", now=9000, find=lambda gw: None, answers=lambda ip: True) is None
    assert blipmon.provider_dns("192.168.1.1", now=9000 + blipmon.RESOLVER_RETRY_S, find=lambda gw: "198.51.100.153",
                                answers=lambda ip: True) == "198.51.100.153"                         # a failed lookup is retried soon
    blipmon._resolver.update(t=0)
    assert blipmon.provider_dns("192.168.1.1", now=20000, find=lambda gw: "198.51.100.153", answers=lambda ip: False) is None
    monkeypatch.setenv("NETMON_PROVIDER_DNS", "off")
    assert blipmon.provider_dns("192.168.1.1") is None
    blipmon._resolver.update(t=0, ip=None, via=None)


# ------------------------------------------------------------- drop records
def _tracker(name, losses=(), replies=()):
    tr = blipmon.Tracker(name)
    for t in losses:
        tr.loss(t)
    for t in replies:
        tr.reply(t, 10.0)
    return tr


def test_internet_drops_record_what_else_failed_and_extra_points_are_never_drops():
    lost = [100.0 + i for i in range(6)]
    trackers = {"internet": _tracker("internet", lost), "internet2": _tracker("internet2", lost), "gateway": _tracker("gateway"),
                "isp": _tracker("isp"), "isp2": _tracker("isp2", lost), "tcp": _tracker("tcp", lost[:4]), "dns": _tracker("dns", [101.0])}
    points = {"isp": {"ip": "198.51.100.3", "ttl": 3}, "isp2": {"ip": "198.51.100.6"}, "tcp": {"ip": "8.8.8.8"}, "dns": {"ip": "1.1.1.1"}}
    entries = blipmon.build_entries(trackers, [("internet", [(100.0, 6)]), ("tcp", [(100.0, 4)]), ("isp2", [(100.0, 6)])], "n", points)
    assert len(entries) == 1
    e = entries[0]
    assert e["where"] == "beyond" and e["also"]["isp2"] == 6 and e["also"]["tcp"] == 4 and e["also"]["gateway"] == 0
    assert e["points"] == {"isp": "198.51.100.3", "isp2": "198.51.100.6", "tcp": "8.8.8.8", "dns": "1.1.1.1"}
    assert blipmon.also_failed(e, "tcp") is True and blipmon.also_failed(e, "dns") is False and blipmon.also_failed(e, "ipv6") is None
    isp_only = blipmon.build_entries({"isp": _tracker("isp")}, [("isp", [(50.0, 3)])], "n", points)[0]
    assert isp_only["ip"] == "198.51.100.3"


def test_a_provider_point_is_given_up_only_when_it_ignores_pings_while_the_internet_answers():
    r = lambda loss: {"sent": 60, "loss": loss}
    assert blipmon.ignoring({"internet": r(2), "isp": r(100), "isp2": r(0), "isp_dns": r(95)}) == ("isp", "isp_dns")
    assert blipmon.ignoring({"internet": r(100), "isp": r(100)}) == ()            # the whole line was down: keep watching
    assert blipmon.ignoring({"internet": r(0), "isp": {"sent": 3, "loss": 100}}) == ()


# ------------------------------------------------------------------ reports
KNOWN = {"198.51.100.3": {"ttl": 3, "asn": 64500}, "198.51.100.6": {"ttl": 6}, "198.51.100.153": {"asn": 64500}}


def _drop(t, seconds, also, where="isp"):
    return {"t": t, "seconds": seconds, "target": "internet", "where": where, "also": also,
            "points": {"isp": "198.51.100.3", "isp2": "198.51.100.6", "isp_dns": "198.51.100.153", "tcp": "8.8.8.8", "dns": "1.1.1.1"}}


def test_report_table_and_findings_count_what_also_failed():
    drops = [_drop(1, 4, {"isp": 4, "isp2": 4, "isp_dns": 0, "tcp": 3, "dns": 2}), _drop(2, 10, {"isp": 9, "isp2": 2, "isp_dns": 1, "tcp": 0, "dns": 6}),
             {"t": 3, "seconds": 5, "target": "internet", "where": "beyond"}]                     # recorded before the extra points
    rows = {r["point"]: r for r in drop_points.table(drops, "GammaNet", known=KNOWN)}
    assert rows["isp"]["label"] == "GammaNet router (hop 3, 198.51.100.3, network AS64500)"
    assert (rows["isp"]["watched"], rows["isp"]["failed"]) == (2, 2)
    assert (rows["isp2"]["failed"], rows["tcp"]["failed"], rows["dns"]["failed"], rows["isp_dns"]["failed"]) == (1, 1, 2, 0)
    text = " ".join(drop_points.findings(drops, "GammaNet", known=KNOWN))
    assert "web connection also failed in 1 of 2" in text and "DNS lookup also failed in 2 of 2" in text
    assert "198.51.100" not in text and "GammaNet router (hop 3, network AS64500) also stopped answering in 2 of 2" in text
    assert drop_points.findings([{"t": 1, "seconds": 3, "target": "internet"}]) == []


def test_case_file_explains_every_kind_of_drop_location():
    for where in ("isp", "beyond", "gateway", "upstream"):
        assert casefile.WHERE_MEANS[where] != casefile.WHERE_MEANS["unknown"]
