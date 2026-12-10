"""Per-hop loss, burst probes at drops, clock status, the daily baseline and the evidence pack."""
import csv
import json
import threading
import time
from datetime import datetime, timedelta

import blipmon
import clock_sync
import daily_baseline
import drop_probe
import evidence_pack
import hop_loss

SNAP = {"network_id": None, "target": "8.8.8.8", "hops": [
    {"ttl": 1, "ip": "192.168.1.1", "loss": 0.0}, {"ttl": 2, "ip": "10.0.0.1", "loss": 0.0}, {"ttl": 3, "ip": None, "loss": 100.0},
    {"ttl": 4, "ip": "72.1.1.1", "loss": 90.0}, {"ttl": 5, "ip": "72.2.2.2", "loss": 0.0}, {"ttl": 6, "ip": "72.3.3.3", "loss": 0.0},
    {"ttl": 7, "ip": "72.4.4.4", "loss": 0.0}, {"ttl": 8, "ip": "72.5.5.5", "loss": 0.0}, {"ttl": 9, "ip": "72.6.6.6", "loss": 0.0},
    {"ttl": 10, "ip": "8.8.8.8", "loss": 0.0}]}


def fake_ping(lossy=()):
    def ping(ip, count=20, interval=0.2, iface=None):
        return {"loss": 100.0 if ip in lossy else 0.0, "avg": None if ip in lossy else 5.0, "jitter": 0.1}
    return ping


def test_hops_start_at_the_providers_first_hop_and_skip_silent_ones():
    hops = hop_loss.pick_hops(SNAP, "192.168.1.1")
    assert [h["ttl"] for h in hops] == [2, 5, 6, 7, 8]            # not the modem, the silent hop 3, the rate-limited hop 4 or the target


def test_measure_pings_everything_at_once_and_reports_each():
    r = hop_loss.measure(count=2, net_id="x", ping=fake_ping(lossy={"72.5.5.5", "8.8.8.8"}), snapshot=SNAP, gateway="192.168.1.1")
    assert r["gateway"]["ip"] == "192.168.1.1" and len(r["hops"]) == 5 and len(r["dests"]) >= 4
    assert [d["loss"] for d in r["dests"] if d["ip"] == "8.8.8.8"] == [100.0]


def result(gw=0.0, hops=(), dests=()):
    return {"gateway": {"ip": "g", "loss": gw, "avg": 1.0},
            "hops": [{"ttl": t, "ip": f"h{t}", "loss": loss, "avg": 1.0} for t, loss in hops],
            "dests": [{"ip": f"d{i}", "loss": loss, "avg": 1.0} for i, loss in enumerate(dests)]}


def test_loss_is_blamed_on_the_first_hop_from_which_it_continues():
    assert hop_loss.first_loss(result(hops=[(2, 0), (3, 60), (4, 0), (5, 50), (6, 80)]))[1]["ttl"] == 5   # hop 3 rate-limited, ignored
    assert hop_loss.first_loss(result(hops=[(2, 0), (3, 0)], dests=[100, 100]))[0] == "beyond"
    assert hop_loss.first_loss(result(gw=100))[0] == "gateway"
    assert hop_loss.first_loss(result(hops=[(2, 0)], dests=[0, 0]))[0] == "none"


def test_findings_say_where_loss_starts_and_whether_all_destinations_agreed():
    recs = [result(hops=[(2, 100), (3, 100)], dests=[100, 100, 100]), result(hops=[(2, 100), (3, 100)], dests=[100, 0, 0]), result(dests=[0])]
    text = " ".join(hop_loss.where_loss_starts(recs))
    assert "2 of 3" in text and "first hop beyond the modem" in text and "modem answered every packet" in text
    assert "every destination lost packets at the same moment" in text
    assert hop_loss.where_loss_starts([result(dests=[0])]) == []
    assert "between the NetMonitor Tool and the modem" in hop_loss.where_loss_starts([result(gw=100)])[0]


def test_a_burst_is_classified_and_rate_limited(influx):
    assert drop_probe.classify(result(dests=[100, 100])) == "clean_outage"
    assert drop_probe.classify(result(dests=[100, 25])) == "partial_loss"
    assert drop_probe.classify(result(gw=100, dests=[100])) == "modem_down"
    assert drop_probe.classify(result(dests=[0, 0])) == "recovered"
    measured = lambda **k: result(dests=[100, 100])
    first = drop_probe.run(start=1000.0, measure=measured, now=lambda: 5000.0)
    assert first["kind"] == "clean_outage" and drop_probe.load()[0]["start"] == 1000.0
    assert drop_probe.run(measure=measured, now=lambda: 5005.0) is None        # inside the gap: no ping storm
    assert drop_probe.run(measure=measured, now=lambda: 5100.0) is not None
    assert influx.written("drop_probe_loss_percent") and influx.written("drop_probe_clean")


def test_a_failing_burst_never_raises(monkeypatch):
    monkeypatch.setattr(drop_probe, "run", lambda *a, **k: 1 / 0)
    drop_probe.run_safely()


def test_clock_status_reads_chrony_then_timedatectl():
    chrony = "Reference ID    : A9FEA9FE (x)\nLeap status     : Normal\nSystem time     : 0.000012 seconds slow of NTP time\n"
    assert clock_sync.status(lambda cmd: chrony) == {"synced": True, "ntp": True, "source": "chrony", "offset_s": -1.2e-05}
    td = lambda cmd: "NTP=yes\nNTPSynchronized=yes\n" if cmd[0] == "timedatectl" else (_ for _ in ()).throw(OSError)
    assert clock_sync.status(td)["synced"] is True
    unsynced = clock_sync.status(lambda cmd: "NTPSynchronized=no\nNTP=yes\n" if cmd[0] == "timedatectl" else "")
    assert unsynced["synced"] is False and "NOT currently synchronised" in clock_sync.sentence(unsynced)
    assert clock_sync.status(lambda cmd: "")["synced"] is None


def test_the_daily_baseline_logs_loss_and_latency(influx, monkeypatch):
    seen = []
    monkeypatch.setattr(daily_baseline.pingutil, "run_ping", lambda ip, count, interval, iface=None: seen.append((ip, iface)) or {"loss": 0.0, "avg": 4.0, "jitter": 0.2})
    monkeypatch.setattr(daily_baseline.outage_diag, "default_gateway", lambda: "192.168.1.1")
    daily_baseline.main()
    assert ("192.168.1.1", daily_baseline.config.NET_IFACE) in seen                 # the modem, over the wired interface
    assert influx.written("wired_baseline_loss_percent") and daily_baseline.summary(daily_baseline.load())["avg_loss"] == 0.0


def at(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute).astimezone()


def test_outages_are_split_at_the_move_and_the_modem_share_counted(monkeypatch):
    monkeypatch.setenv("NETMON_MODEM_MOVE_AT", "2026-12-08 16:06")
    move = evidence_pack.move_time()
    assert f"{move:%Y-%m-%d %H:%M}" == "2026-12-08 16:06"
    outages = [{"start": at(7, 10), "seconds": 100, "cause": "provider"}, {"start": at(8, 15), "seconds": 50, "cause": "router"},
               {"start": at(8, 17), "seconds": 60, "cause": "provider"}, {"start": at(9, 1), "seconds": 40, "cause": "router"},
               {"start": at(9, 2), "seconds": 30, "cause": "brief"}]
    p = evidence_pack.period_stats(outages, [{"t": at(9, 3).timestamp()}], move)
    assert p["before"]["outages"] == 2 and p["before"]["downtime"] == 150 and p["before"]["share"] == 50
    assert p["since"]["outages"] == 3 and p["since"]["diagnosed"] == 2 and p["since"]["answered"] == 1 and p["since"]["drops"] == 1


def test_speed_near_drops_is_compared_with_quiet_times():
    drop = at(9, 12).timestamp()
    tests = [(drop + 60, 100.0), (drop - 120, 200.0), (drop + 7200, 900.0), (drop + 9000, 1000.0)]
    r = evidence_pack.speed_near_drops(tests, [(drop, drop + 30)], 1000)
    assert r["near"] == {"n": 2, "median": 150.0, "pct": 15} and r["quiet"]["pct"] == 95
    assert evidence_pack.speed_near_drops([], [], 0) == {"near": None, "quiet": None}


def test_there_is_one_period_when_the_monitor_never_moved(monkeypatch):
    monkeypatch.delenv("NETMON_MODEM_MOVE_AT", raising=False)
    assert evidence_pack.move_time() is None
    p = evidence_pack.period_stats([{"start": at(7, 10), "seconds": 100, "cause": "provider"}], [], None)
    assert p["since"]["outages"] == 1 and p["before"]["outages"] == 0
    assert evidence_pack.period_labels(None) == ("", "Whole period")
    assert evidence_pack.daily_table([(at(8, 3).timestamp(), 1.0)], [], None)[0]["period"] == "since"


def test_daily_loss_table_and_worst_day(monkeypatch):
    monkeypatch.setenv("NETMON_MODEM_MOVE_AT", "2026-12-08 16:06")
    rows = [(at(8, 3).timestamp(), 1.0), (at(8, 4).timestamp(), 3.0), (at(9, 3).timestamp(), 0.5)]
    t = evidence_pack.daily_table(rows, [{"start": at(8, 20), "seconds": 60}], evidence_pack.move_time())
    assert [(x["date"], x["loss"], x["outages"], x["period"]) for x in t] == [("2026-12-08", 2.0, 1, "move day"), ("2026-12-09", 0.5, 0, "since")]


def test_csvs_list_drop_windows_and_the_hop_readings_taken_in_them(tmp_path, net):
    start = at(9, 12)
    probe = {"t": start.timestamp() + 2, "start": start.timestamp(), "kind": "clean_outage", "network_id": net, **result(hops=[(2, 100)], dests=[100, 100])}
    d = {"outages": [{"start": start, "end": start + timedelta(seconds=90), "seconds": 90, "cause": "provider"}],
         "drop_list": [{"t": start.timestamp() + 500, "seconds": 4, "where": "gateway"}],
         "pack": {"move": evidence_pack.move_time(), "probes": [probe], "hop_log_near": [{"t": start.timestamp() - 100, **result(dests=[0])}]}}
    drops, hops = evidence_pack.write_csvs(str(tmp_path / "r"), d)
    rows = list(csv.reader(open(drops)))
    assert rows[0] == evidence_pack.DROP_HEADER and rows[1][1] == "outage" and rows[1][6] == "yes" and rows[1][7] == "clean_outage"
    assert rows[2][1] == "short drop" and rows[2][6] == "no"
    hop = list(csv.reader(open(hops)))
    assert hop[0] == evidence_pack.HOP_HEADER and {r[1] for r in hop[1:]} == {"burst at drop", "scheduled run near a drop"}


def test_the_summary_page_builds_and_says_what_it_should(monkeypatch, tmp_path, influx, net):
    import evidence
    now = time.time()
    influx.on_query("blip_loss_percent", [(now - 3600 * 30, 0.4), (now - 3600 * 5, 1.2)], columns=("time", "v"))
    influx.on_query("speedtest_download_mbps", [(now - 100, 300.0)], columns=("time", "value"))
    influx.on_query("FROM clock_synchronized", [(now - 100, 1.0)], columns=("time", "v"))
    json.dump([{"t": now - 50, "network_id": net, "start": now - 52, "kind": "clean_outage", **result(hops=[(2, 100)], dests=[100, 100])}], open(drop_probe.LOG_FILE, "w"))
    start = datetime.fromtimestamp(now - 3600).astimezone()
    d = {"network_id": net, "plan": {"down": 500, "up": 20},
         "outages": [{"start": start, "end": start + timedelta(seconds=60), "seconds": 60, "cause": "provider"}], "drop_list": []}
    pack = evidence_pack.gather(d, evidence._query, now - 86400 * 2, now, [], [(start.timestamp(), start.timestamp() + 60)])
    text = " ".join(evidence_pack.findings(pack))
    assert "modem kept answering but nothing beyond" in text and "clean outage" in text and "synchronised" in text
    assert "baseline has not run yet" in text and "hop" in text
    from reportlab.platypus import Paragraph
    import pdfutil
    kit = pdfutil.Kit()
    story = evidence_pack.summary_story(kit, {**d, "pack": pack}) + evidence_pack.detail_story(kit, {**d, "pack": pack})
    assert any(isinstance(x, Paragraph) and "One-page summary" in x.text for x in story)


def test_a_hop_that_never_answers_pings_is_not_counted_as_loss():
    quiet = result(hops=[(2, 100), (3, 0)], dests=[0, 0])
    silent = hop_loss.silent_hops([quiet] * 3)
    assert silent == {"h2"}
    assert hop_loss.silent_hops([quiet] * 2) == set()                                        # too little to judge
    assert hop_loss.silent_hops([quiet] * 3 + [result(hops=[(2, 0)])]) == set()              # it did answer once
    assert hop_loss.silent_hops([result(hops=[(2, 100)], dests=[100])] * 5) == set()         # a real break proves nothing
    assert drop_probe.classify(hop_loss.mark_silent(quiet, silent)) == "recovered"
    broken = hop_loss.mark_silent(result(hops=[(2, 100), (3, 60)], dests=[60]), silent)
    assert hop_loss.first_loss(broken)[1]["ttl"] == 3
    start = at(9, 12).timestamp()
    rows = evidence_pack.hop_rows({"pack": {"probes": [], "hop_log_near": [{"t": start, **hop_loss.mark_silent(quiet, silent)}]}})
    assert rows[1][4] == "h2" and rows[1][6] == "" and "ignores pings" in rows[1][5]


def test_a_hop_only_burst_keeps_packets_but_is_never_counted_as_a_drop():
    def measured(**k):
        return result(dests=[0, 0])
    assert drop_probe.run(source="hop", measure=measured, now=lambda: 5000.0)
    assert drop_probe.load() == [] and len(drop_probe.load(hops=True)) == 1
    assert drop_probe.run(source="hop", measure=measured, now=lambda: 5100.0) is None       # a flapping hop is sampled rarely
    assert drop_probe.run(measure=measured, now=lambda: 5001.0)                             # and never blocks a real drop
    assert drop_probe.run(source="hop", measure=measured, now=lambda: 5400.0)
    assert [r["source"] for r in drop_probe.load()] == ["drop"]


def test_the_hop_stream_leaves_a_drop_of_the_internet_to_its_own_burst(monkeypatch):
    taken = []
    monkeypatch.setattr(drop_probe, "run_safely", lambda *a: taken.append(a))
    internet = blipmon.Tracker("internet")
    stream = blipmon.Stream("isp", "10.0.0.9", blipmon.Tracker("isp"), threading.Lock(), internet=internet)
    stream._probe_hop(time.time(), wait=0)
    assert len(taken) == 1 and taken[0][1] == "hop"
    start = time.time()
    internet.loss(start)
    internet.loss(start + 1)
    stream._probe_hop(start, wait=0)
    assert len(taken) == 1
