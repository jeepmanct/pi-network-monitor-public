"""Parsers and detectors inside the collectors."""
import threading

import blipmon
import lan_speed
import net_advanced
import outage_diag
import path_monitor
import pingutil
import service_check
from collections import Counter

TRACEROUTE = """traceroute to 8.8.8.8 (8.8.8.8), 12 hops max, 60 byte packets
 1  192.168.77.1  0.748 ms  0.789 ms  0.879 ms  0.944 ms  0.992 ms
 2  198.51.100.77  3.787 ms  3.320 ms  3.326 ms  3.763 ms  3.296 ms
 3  198.51.100.41  3.531 ms  3.727 ms 198.51.100.37  3.041 ms 198.51.100.41  4.717 ms  4.745 ms
 6  203.0.113.236  8.487 ms * * * *
 7  * * 203.0.113.17  10.097 ms * *
 8  8.8.8.8  8.061 ms 203.0.113.61  10.199 ms 203.0.113.85  9.729 ms 8.8.8.8  8.304 ms  9.147 ms
"""


def _hops(rows):
    return path_monitor.summarise([{"ttl": t, "ips": Counter({ip: 10 - lost}) if ip and lost < 10 else Counter(), "rtts": [5.0] * (10 - lost),
                                    "lost": lost, "probes": 10} for t, (ip, lost) in enumerate(rows, 1)])


def test_traceroute_parsing_handles_ecmp_and_losses():
    s = path_monitor.summarise(path_monitor.parse_traceroute(TRACEROUTE))
    assert s[2]["ips"] == ["198.51.100.37", "198.51.100.41"] and s[2]["loss"] == 0
    assert s[3]["loss"] == 80 and s[4]["loss"] == 80
    assert path_monitor.find_culprit(s, "8.8.8.8")[0] is None      # rate-limited middle hops are not blamed


def test_culprit_is_the_first_hop_where_loss_continues_to_the_end():
    c, reached, final = path_monitor.find_culprit(_hops([("192.168.77.1", 0), ("10.1.1.1", 0), ("72.1.1.1", 5), ("72.2.2.2", 6), ("8.8.8.8", 5)]), "8.8.8.8")
    assert c["ttl"] == 3 and reached and final == 50
    assert path_monitor.find_culprit(_hops([("192.168.77.1", 0), ("10.1.1.1", 0), ("72.1.1.1", 10)]), "8.8.8.8")[1] is False
    assert path_monitor.find_culprit(_hops([("a", 0), ("b", 0), ("c", 0), ("d", 3), ("8.8.8.8", 2)]), "8.8.8.8")[0] is None   # 20% < threshold


def test_route_change_needs_two_confirmations_and_ignores_ecmp():
    state = {}

    def run(ips):
        nonlocal state
        state, ev = path_monitor.check_route_change(path_monitor.summarise(
            [{"ttl": i + 1, "ips": Counter({ip: 5 for ip in h}), "rtts": [1.0] * 5, "lost": 0, "probes": 5} for i, h in enumerate(ips)]), state)
        return ev
    base, changed = [["192.168.77.1"], ["10.0.0.1"], ["72.1.1.1"]], [["192.168.77.1"], ["10.0.0.99"], ["72.9.9.9"]]
    assert run(base) is None and run(base) is None
    assert run(changed) is None and run(base) is None                # one odd run, then back: nothing
    assert run(changed) is None and run(changed) is not None         # seen twice: change
    assert run([["192.168.77.1"], ["10.0.0.99", "10.0.0.98"], ["72.9.9.9", "72.9.9.8"]]) is None


def test_outage_causes():
    targets = ["8.8.8.8", "1.1.1.1", "9.9.9.9"]

    def diag(up, gw_up=True, carrier=True, gw="192.168.77.1"):
        return outage_diag.diagnose(lambda ip: (ip == gw and gw_up) or ip in up, lambda: gw, lambda: carrier, targets)["cause"]
    assert diag(targets) is None and diag([]) == "provider" and diag([], gw_up=False) == "router"
    assert diag([], gw_up=False, carrier=False) == "no_link" and diag(["1.1.1.1", "9.9.9.9"]) == "route"


def test_outage_finish_picks_the_dominant_cause_and_lookup_is_tolerant():
    from datetime import datetime, timedelta, timezone
    import time
    t0 = time.time()
    for i, c in enumerate(["router", "provider", "provider", "provider"]):
        outage_diag.record_check({"cause": c, "gateway": "192.168.77.1", "reachable": []}, now=t0 + i * 60)
    end = datetime.now(timezone.utc)
    e = outage_diag.finish(end - timedelta(minutes=4), end, 240, network_id="n")
    assert e["cause"] == "provider" and "provider" in e["summary"].lower()
    assert outage_diag.lookup((end + timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%S.123456Z"), network_id="n")["cause"] == "provider"
    assert outage_diag.lookup((end + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ"), network_id="n") is None


def test_blip_tracker_rules_and_attribution():
    t = blipmon.Tracker("x")
    for ts, ok in [(1, 1), (2, 0), (3, 1), (4, 0), (5, 0), (6, 0), (7, 1)]:
        t.reply(ts, 5.0) if ok else t.loss(ts)
    stats, blips = t.flush()
    assert blips == [(4, 3)] and stats["longest"] == 3          # a single lost packet is not a drop
    gw, isp, net = blipmon.Tracker("gateway"), blipmon.Tracker("isp"), blipmon.Tracker("internet")
    isp.loss(100); isp.loss(101); gw.loss(200); gw.loss(201)
    trackers = {"gateway": gw, "isp": isp, "internet": net}
    assert blipmon.attribute(trackers, 100, 2) == "isp" and blipmon.attribute(trackers, 200, 2) == "gateway"
    assert blipmon.attribute(trackers, 300, 5) == "beyond" and blipmon.attribute({"internet": net}, 300, 5) == "unknown"


def test_blip_stream_parses_real_ping_lines():
    tr = blipmon.Tracker("internet")
    st = blipmon.Stream("internet", "x", tr, threading.Lock())
    for line in ["PING x", "[1794585105.5] 64 bytes from 1.2.3.4: icmp_seq=1 ttl=64 time=0.145 ms",
                 "[1794585107.5] no answer yet for icmp_seq=3", "[1794585108.6] no answer yet for icmp_seq=4",
                 "[1794585110.5] 64 bytes from 1.2.3.4: icmp_seq=6 ttl=64 time=210.5 ms",
                 "From 192.168.77.188 icmp_seq=7 Destination Host Unreachable",
                 "[1794585120.1] 64 bytes from 1.2.3.4: icmp_seq=9 ttl=64 time=0.5 ms"]:
        st.handle(line)
    _, blips = tr.flush()
    assert blips == [(1794585107.5, 2)]            # two lost in a row = a drop; the single "unreachable" later is not


def test_a_packet_ping_reports_twice_is_lost_only_once():
    tr = blipmon.Tracker("gateway")
    st = blipmon.Stream("gateway", "x", tr, threading.Lock())
    for line in ["[100.6] no answer yet for icmp_seq=1",               # real output for an address that is not there
                 "[101.6] no answer yet for icmp_seq=2",
                 "[102.7] From 192.168.88.188 icmp_seq=1 Destination Host Unreachable",
                 "[102.7] From 192.168.88.188 icmp_seq=2 Destination Host Unreachable",
                 "[102.7] From 192.168.88.188 icmp_seq=3 Destination Host Unreachable",
                 "[102.7] no answer yet for icmp_seq=3",
                 "[103.7] no answer yet for icmp_seq=4",
                 "[104.7] 64 bytes from 1.2.3.4: icmp_seq=5 ttl=64 time=0.5 ms",
                 "[105.7] From 192.168.88.188 icmp_seq=4 Destination Host Unreachable"]:   # late: must not start a new run
        st.handle(line)
    assert tr.run_start is None
    stats, blips = tr.flush()
    assert blips == [(100.6, 4)] and stats["sent"] == 5 and stats["loss"] == 80.0


def test_ping_summary_parsing():
    real = "20 packets transmitted, 20 received, 0% packet loss, time 3816ms\nrtt min/avg/max/mdev = 8.273/9.607/10.993/0.922 ms\n"
    assert net_advanced.parse_ping_summary(real) == (0.0, 0.922)
    assert pingutil.parse_ping_summary(real) == (0.0, 9.607, 0.922)
    assert pingutil.parse_ping_summary("20 packets transmitted, 1 received, 95% packet loss\n") == (95.0, None, None)


def test_service_timing_and_validation():
    t = service_check.parse_curl("0.011645 0.023309 0.075004 0.123330 0.145714 200")
    assert t["code"] == 200 and t["dns"] == 11.6 and t["total"] == 145.7
    assert service_check.parse_curl("0.0 0.0 0.0 0.0 0.0 000") is None and service_check.parse_curl("") is None
    for bad in ([{"name": "", "url": "https://a.b"}], [{"name": "a", "url": "javascript:alert(1)"}],
                [{"name": "a b", "url": "https://x.y"}, {"name": "a_b", "url": "https://x.z"}]):
        try:
            service_check.validate_services(bad)
            raise AssertionError("accepted bad services")
        except ValueError:
            pass


def test_iperf_output_parsing_and_errors():
    result = {"end": {"sum_received": {"bits_per_second": 940e6}, "sum_sent": {"bits_per_second": 945e6, "retransmits": 3}}}
    assert lan_speed.parse(result) == (940.0, 3)
    try:
        lan_speed.parse({"end": {}})
        raise AssertionError
    except ValueError:
        pass
    lan_speed.HOST, lan_speed.PORT = "10.0.0.5", 5201
    assert "No iperf3 server is answering at 10.0.0.5:5201" in lan_speed.explain("unable to connect to server - Connection refused")


def test_a_drop_is_confirmed_only_when_a_second_destination_lost_packets_too():
    primary, second = blipmon.Tracker("internet"), blipmon.Tracker("internet2")
    for t in (100, 101, 102):
        primary.loss(t)
    primary.reply(103, 10)
    second.loss(100.4)
    second.loss(101.4)
    second.reply(102.4, 10)
    for t in (200, 201):
        primary.loss(t)
    primary.reply(202, 10)                                     # the second destination answered all of these
    start1, start2 = 100, 200
    trackers = {"internet": primary, "internet2": second}
    assert blipmon.confirm(trackers, start1, 3) is True and blipmon.confirm(trackers, start2, 2) is False
    assert blipmon.confirm({"internet": primary}, 100, 3) is None                       # no second target configured
    assert blipmon.trusted({"confirmed": True}) and blipmon.trusted({}) and not blipmon.trusted({"confirmed": False})


def test_a_real_connection_is_tried_the_moment_a_loss_run_becomes_a_drop(monkeypatch):
    import time
    monkeypatch.setattr(blipmon.drop_probe, "run_safely", lambda *a, **k: None)     # no real burst left running into later tests
    tr, lock = blipmon.Tracker("internet"), __import__("threading").Lock()
    tried = []
    s = blipmon.Stream("internet", "8.8.8.8", tr, lock, probe_ips=["8.8.8.8", "1.1.1.1"], tcp=lambda ip: tried.append(ip) or False)
    s.handle("[100.0] no answer yet for icmp_seq=1")
    assert tried == []                                         # one lost packet is not a drop yet
    s.handle("[101.0] no answer yet for icmp_seq=2")
    for _ in range(50):
        if tr.tcp:
            break
        time.sleep(0.02)
    assert tried == ["8.8.8.8", "1.1.1.1"] and tr.tcp == {100.0: True}                  # both failed: ordinary traffic stalled too
    s.handle("[102.0] no answer yet for icmp_seq=3")
    time.sleep(0.1)
    assert len(tried) == 2                                     # probed once per drop, not every second


def test_second_target_is_added_and_can_be_switched_off(monkeypatch):
    monkeypatch.setattr(blipmon, "default_gateway", lambda: None)
    assert blipmon.wanted_targets("n")["internet2"] == "1.1.1.1"
    monkeypatch.setattr(blipmon.config, "PING_TARGET", "1.1.1.1")
    assert blipmon.wanted_targets("n")["internet2"] == "9.9.9.9"                       # never the same destination twice
    monkeypatch.setenv("NETMON_PING_TARGET_2", "off")
    assert "internet2" not in blipmon.wanted_targets("n")


def test_blip_report_says_how_many_drops_were_confirmed_felt_and_ignored():
    import insights
    blips = [{"t": 1000 + i, "seconds": 3, "where": "beyond", "confirmed": True, "felt": i < 2} for i in range(4)]
    r = insights.blip_report(blips, 1, None, ignored=5)
    text = " ".join(r["findings"])
    assert "2 of 4 drops also broke a real connection" in text and "4 of 4 were confirmed" in text and "5 more drops were seen by only one destination" in text


def test_reports_leave_out_unconfirmed_drops_but_the_bar_shows_them(client_with_blips=None):
    assert [b["t"] for b in [{"t": 1, "confirmed": False}, {"t": 2}, {"t": 3, "confirmed": True}] if blipmon.trusted(b)] == [2, 3]


def test_a_speed_server_list_that_cannot_be_read_skips_the_run(monkeypatch):
    import json
    import multi_speed

    def down():
        raise json.JSONDecodeError("Expecting value", "", 0)
    monkeypatch.setattr(multi_speed, "list_servers", down)
    monkeypatch.setattr(multi_speed.config, "setup_logging", lambda *a: None)
    monkeypatch.setattr(multi_speed.requests, "get", lambda *a, **k: (_ for _ in ()).throw(OSError()))
    assert multi_speed.main() is None
