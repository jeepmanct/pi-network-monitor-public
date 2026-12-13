"""Technical evidence pages of the case file: the hop-by-hop path, provider addresses, route traces, captures and checksums."""
import csv
import hashlib
import json
import subprocess
from datetime import datetime, timedelta
from types import SimpleNamespace

import beyond_modem
import casefile
import config
import multi_speed
import path_monitor
import technical

GW = "192.168.1.1"
OWNERS = {"198.51.100.4": {"asn": 64500, "owner": "EXAMPLE-NET - Example Cable Corp., US"},
          "203.0.113.7": {"asn": 15169, "owner": "GOOGLE - Google LLC, US"},
          "8.8.8.8": {"asn": 15169, "owner": "GOOGLE - Google LLC, US"}}
owner = OWNERS.get


def burst(t, gw=0, h3=0, h4=0, h7=0, dest=0):
    return {"t": t, "gateway": {"ip": GW, "loss": gw, "avg": 1.5},
            "hops": [{"ttl": 2, "ip": "10.9.0.1", "loss": 100, "avg": None}, {"ttl": 3, "ip": "198.51.100.3", "loss": h3, "avg": 10.0},
                     {"ttl": 4, "ip": "198.51.100.4", "loss": h4, "avg": 11.0}, {"ttl": 7, "ip": "203.0.113.7", "loss": h7, "avg": 14.0}],
            "dests": [{"ip": "8.8.8.8", "loss": dest, "avg": 13.0}]}


def pack():
    quiet = [burst(1000 + i * 300) for i in range(6)]
    drops = [burst(5000, h3=75, h4=75, h7=75, dest=75), burst(6000, h3=50, h4=60, h7=75, dest=50), burst(7000, dest=50)]
    return {"hop_log": quiet, "hop_log_near": [], "probes": drops}


def path():
    return technical.path_rows(pack(), GW, "GammaNet", 64500, owner=owner, names={"198.51.100.3": "rtr3.example.net"})


def test_path_rows_name_who_runs_each_hop():
    rows, starts = path()
    by_ip = {r["ip"]: r for r in rows}
    assert [r["ip"] for r in rows] == [GW, "10.9.0.1", "198.51.100.3", "198.51.100.4", "203.0.113.7", "8.8.8.8"]
    assert by_ip[GW]["operator"] == "GammaNet gateway at the customer's address"
    assert by_ip["10.9.0.1"]["silent"] and by_ip["10.9.0.1"]["quiet_loss"] is None        # ignores pings: its 100% says nothing
    assert by_ip["10.9.0.1"]["provider"] and "private address" in by_ip["10.9.0.1"]["operator"]
    assert by_ip["198.51.100.3"]["provider"] and "route position" in by_ip["198.51.100.3"]["operator"]   # unannounced, before the handoff
    assert by_ip["198.51.100.3"]["name"] == "rtr3.example.net"
    assert by_ip["198.51.100.4"]["operator"] == "GammaNet (AS64500, EXAMPLE-NET - Example Cable Corp., US)"
    assert not by_ip["203.0.113.7"]["provider"] and "AS15169" in by_ip["203.0.113.7"]["operator"]
    assert by_ip["8.8.8.8"]["kind"] == "dest"


def test_path_rows_count_quiet_and_drop_loss_and_where_it_began():
    rows, starts = path()
    h3 = next(r for r in rows if r["ip"] == "198.51.100.3")
    assert (h3["quiet_runs"], h3["quiet_loss"]) == (6, 0)
    assert (h3["drop_runs"], h3["drop_loss"]) == (3, round((75 + 50 + 0) / 3, 1))
    assert h3["first_loss"] == 2                         # two bursts in which loss began at hop 3
    assert starts == {"beyond": 1, "none": 0, "bursts": 3}
    assert h3["rtt"] == 10.0


def test_unannounced_addresses_after_the_handoff_are_not_called_the_providers():
    p = pack()
    for rec in p["hop_log"] + p["probes"]:
        rec["hops"].append({"ttl": 8, "ip": "203.0.113.99", "loss": 0, "avg": 15.0})
    rows, _ = technical.path_rows(p, GW, "GammaNet", 64500, owner=owner)
    last = next(r for r in rows if r["ip"] == "203.0.113.99")
    assert not last["provider"] and last["operator"] == "Not announced on the internet"


def test_provider_addresses_skip_the_gateway_and_private_hops():
    rows, starts = path()
    t = {"path": rows, "points": [{"target": "isp", "addresses": "198.51.100.3"}, {"target": "isp_dns", "addresses": "198.51.100.153"},
                                  {"target": "internet", "addresses": "8.8.8.8"}]}
    assert technical.provider_addresses(t) == {"198.51.100.3", "198.51.100.4", "198.51.100.153"}


def test_ai_facts_name_provider_routers_but_not_home_addresses():
    rows, starts = path()
    t = {"path": rows, "points": [], "changes": [], "captures": [], "asn": 64500, "direct_since": None}
    allow = technical.provider_addresses(t)
    text = json.dumps(casefile.redact({"a": "loss began at 198.51.100.3", "b": f"gateway {GW}", "c": "home 192.168.88.10", "d": "public 203.0.113.209"}, allow))
    assert "198.51.100.3" in text and GW not in text and "192.168.88.10" not in text and "203.0.113.209" not in text
    f = technical.facts(t)
    assert [r["address"] for r in f["provider_routers_measured"]] == ["10.9.0.1", "198.51.100.3", "198.51.100.4"]
    assert f["provider_routers_measured"][1]["drops_where_loss_started_here"] == 2
    assert "10.9.0.1" not in json.dumps(casefile.redact(f, allow))       # private, so still redacted


def test_routes_group_variants_and_list_every_address_per_hop():
    scans = [{"t": 1, "hops": [{"ttl": 1, "ip": GW, "loss": 0, "avg": 1}, {"ttl": 2, "ip": "198.51.100.3", "ips": ["198.51.100.3"], "loss": 0, "avg": 10}]},
             {"t": 2, "hops": [{"ttl": 1, "ip": GW, "loss": 0, "avg": 1}, {"ttl": 2, "ip": "198.51.100.3", "ips": ["198.51.100.3"], "loss": 10, "avg": 12}]},
             {"t": 3, "hops": [{"ttl": 1, "ip": GW, "loss": 0, "avg": 1}, {"ttl": 2, "ip": "198.51.100.5", "loss": 0, "avg": 11, "name": "r5"}]}]
    r = technical.routes(scans)
    assert r["source"] == "history" and r["scans"] == 3
    assert [(v["scans"], v["first"], v["last"]) for v in r["variants"]] == [(2, 1, 2), (1, 3, 3)]
    hop2 = r["main"][1]
    assert hop2["ips"] == ["198.51.100.3", "198.51.100.5"] and hop2["names"] == {"198.51.100.5": "r5"} and hop2["loss"] == round(10 / 3, 1)
    assert technical.routes([], {"time": 9, "hops": scans[0]["hops"]})["source"] == "latest"
    assert technical.routes([], None) is None


def test_route_history_is_kept_and_read_back():
    snap = {"time": 100.0, "network_id": "net-a", "target": "8.8.8.8", "reached": True,
            "hops": [{"ttl": 1, "ip": GW, "loss": 0, "avg": 1.0, "name": "", "label": "x"}]}
    path_monitor.save_history(snap)
    path_monitor.save_history({**snap, "time": 200.0, "network_id": "net-b"})
    got = path_monitor.load_history("net-a")
    assert [g["t"] for g in got] == [100.0] and got[0]["hops"] == [{"ttl": 1, "ip": GW, "loss": 0, "avg": 1.0}]
    assert [g["t"] for g in path_monitor.load_history(None, since=150)] == [200.0]
    (config.DATA_DIR / "path_log.json").unlink()


def fake_run(outputs):
    def run(cmd, **kw):
        return SimpleNamespace(stdout=outputs[" ".join(cmd[1:3])])
    return run


def test_test_route_names_the_way_out_and_the_other_links():
    run = fake_run({"route get": "8.8.8.8 via 192.168.1.1 dev eth0 src 192.168.1.57 uid 1000\n",
                    "-4 -br": "lo UNKNOWN 127.0.0.1/8\neth0 UP 192.168.1.57/24\nwlan0 UP 192.168.88.89/24\ntailscale0 UNKNOWN 100.64.1.3/32\n",
                    "route show": "default via 192.168.1.1 dev eth0 proto dhcp\n"})
    assert technical.test_route("8.8.8.8", run) == {"dev": "eth0", "via": "192.168.1.1", "others": [("wlan0", "192.168.88.89", False)]}
    run = fake_run({"route get": "8.8.8.8 via 192.168.1.1 dev eth0\n", "-4 -br": "wlan0 UP 192.168.88.89/24\n",
                    "route show": "default via 192.168.1.1 dev eth0\ndefault via 192.168.88.1 dev wlan0 metric 600\n"})
    assert technical.test_route("8.8.8.8", run)["others"] == [("wlan0", "192.168.88.89", True)]

    def broken(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 5)
    assert technical.test_route("8.8.8.8", broken) is None


def test_captures_are_listed_with_checksums_and_the_manifest_covers_every_file(tmp_path):
    caps = tmp_path / "drops"
    caps.mkdir()
    start = datetime(2026, 12, 10, 1, 35, 39)
    for i, body in enumerate((b"one", b"two", b"three")):
        (caps / f"{(start + timedelta(minutes=i)):%Y%m%d-%H%M%S}.pcap").write_bytes(body)
    (caps / "junk.pcap").write_bytes(b"x")
    got = technical.captures(start.timestamp(), start.timestamp() + 90, caps)
    assert [c["bytes"] for c in got] == [3, 3]                       # the third starts after the period; junk is skipped
    assert got[0]["sha256"] == hashlib.sha256(b"one").hexdigest()

    rows, starts = path()
    t = {"path": rows, "captures": got, "software": "abc123",
         "points": [{"label": "Gateway", "addresses": GW, "loss": 0.1, "minutes": 10, "late": 0}]}
    files = technical.write_csvs(str(tmp_path / "case"), t)
    assert [f.rsplit("-", 1)[-1] for f in files] == ["path.csv", "captures.csv", "points.csv"]
    with open(files[0]) as f:
        table = list(csv.reader(f))
    assert table[0][1] == "address" and any(r[1] == "198.51.100.3" and r[5] == "yes" for r in table[1:])
    text = technical.manifest(files, t, "R-1")
    assert hashlib.sha256(open(files[0], "rb").read()).hexdigest() in text
    assert got[1]["sha256"] in text and "abc123" in text and "R-1" in text


def test_story_builds_a_pdf(tmp_path):
    from pdfutil import Kit
    from reportlab.platypus import SimpleDocTemplate
    rows, starts = path()
    t = {"provider": "GammaNet", "software": "abc123", "iface": "eth0", "link": {"speed": 1000, "duplex": True},
         "direct_since": datetime(2026, 12, 8, 16, 6), "gateway": GW, "gateway_name": "Example-Gateway", "org": "AS64500 Example",
         "clock_pct": 100, "route_out": {"dev": "eth0", "via": GW, "others": [("wlan0", "192.168.88.2", False)]},
         "path": rows, "starts": starts, "route": technical.routes([{"t": 1, "hops": [{"ttl": 1, "ip": GW, "loss": 0, "avg": 1}]}]),
         "points": [{"target": "isp", "label": "GammaNet router", "addresses": "198.51.100.3", "loss": 2.0, "minutes": 60, "late": 1}],
         "changes": [{"t": 1797000000, "kind": "Route changed", "text": "hop 3 now 198.51.100.5 <b>"}],
         "outages": [{"start": 1797000000, "end": 1797000060, "seconds": 60, "modem": True, "burst": "clean_outage", "internet_loss": 100.0,
                      "loss_started": "hop 3 (198.51.100.3)"}],
         "drops": [{"t": 1797000000, "seconds": 12, "where": "isp", "confirm_lost": 6, "late": 1, "also": {"tcp": 10}, "points": {"isp": "198.51.100.3"}}],
         "captures": [{"file": "a.pcap", "start": 1797000000, "bytes": 1000, "sha256": "0" * 64}]}
    out = tmp_path / "t.pdf"
    SimpleDocTemplate(str(out)).build(technical.story(t)(Kit()))
    assert out.stat().st_size > 2000


def test_case_file_method_names_the_new_checks():
    text = casefile.casechecks.method_text()
    assert "Once a second" in text and "at least half" in text and "Packet headers" in text


def test_modem_note_gives_the_address_used():
    assert "192.168.100.1" in beyond_modem.method_note(None)
    assert "its address 10.0.0.1" in beyond_modem.method_note("10.0.0.1")


def test_provider_aliases_and_stored_results_are_reclassified():
    words = multi_speed.keywords("", "AS64500 Examplecable Systems Corp.")
    assert "examplecable" in words and "systems" not in words
    rows = [{"kind": "other", "server": {"name": "Examplecable Online", "host": "x"}}, {"kind": "other", "server": {"name": "Othernet"}}]
    assert [r["kind"] for r in multi_speed.reclassify(rows, words)] == ["isp", "other"]
    assert multi_speed.reclassify(rows, set()) is rows


# ------------------------------------------------------------------ known causes
def test_known_causes_are_added_listed_and_removed():
    import known_causes
    p = known_causes.add("2026-12-12 08:55", "2026-12-12 09:04", "  Moved   the modem ")
    assert p["reason"] == "Moved the modem" and p["end"] - p["start"] == 9 * 60
    assert [x["id"] for x in known_causes.load(p["start"] - 10, p["start"])] == [p["id"]]
    assert known_causes.load(p["end"] + 10) == []
    for bad in (("2026-12-12 09:00", "2026-12-12 08:00", "x"), ("2026-12-12 08:00", "2026-12-14 08:00", "x"),
                ("2026-12-12 08:00", "2026-12-12 09:00", " "), ("noon", "2026-12-12 09:00", "x")):
        try:
            known_causes.add(*bad)
            raise AssertionError(bad)
        except ValueError:
            pass
    assert known_causes.remove(p["id"]) and not known_causes.remove(p["id"]) and known_causes.load() == []


def test_split_leaves_out_what_falls_in_a_period():
    import known_causes
    base = datetime(2026, 12, 12, 8, 55).timestamp()
    periods = [{"id": "a", "start": base, "end": base + 540, "reason": "moved"}]
    dt = datetime.fromtimestamp
    outages = [{"start": dt(base + 60), "end": dt(base + 300), "seconds": 240},           # inside
               {"start": dt(base + 580), "end": dt(base + 640), "seconds": 60},          # starts within the minute of slack
               {"start": dt(base + 3600), "end": dt(base + 3660), "seconds": 60}]        # an hour later: kept
    drops = [{"t": base - 30, "seconds": 40}, {"t": base - 600, "seconds": 10}]
    kept_o, kept_d, left = known_causes.split(periods, outages, drops)
    assert [o["seconds"] for o in kept_o] == [60] and kept_o[0]["start"] == dt(base + 3600)
    assert kept_d == [drops[1]]
    assert len(left) == 1 and len(left[0]["outages"]) == 2 and left[0]["drops"] == [drops[0]]
    assert known_causes.split([], outages, drops) == (outages, drops, [])
    keep = known_causes.outage_row_filter(periods)
    assert not keep({"time": base + 300, "value": 240}) and keep({"time": base + 3660, "value": 60})
    from datetime import timezone
    assert not keep({"time": datetime.fromtimestamp(base + 300, timezone.utc).isoformat().replace("+00:00", "Z"), "value": 240})


# ------------------------------------------------------------------ case file layout
def _texts(story):
    from reportlab.platypus import PageBreak, Paragraph
    out = []
    for f in story:
        if isinstance(f, PageBreak):
            out.append("<page>")
        elif isinstance(f, Paragraph):
            out.append(f.getPlainText())
    return out


def test_the_case_file_reads_cover_then_four_parts_in_order():
    from pdfutil import Kit
    from reportlab.platypus import PageBreak, Paragraph
    kit = Kit()
    h = lambda text: [Paragraph(text, kit.H2)]
    chunks = {"header": h("TITLE"), "summary": h("Connection quality"), "outages": h("Outages"), "pack_path": h("Where loss starts along the path"),
              "method": h("How this was measured"), "left_out": h("Left out"), "mystery": [PageBreak()] + h("Something new")}
    appendix = lambda kit: {"Short drops: examples": h("Ten examples"), "Short drops: totals by length": h("Totals by length")}
    tech = lambda kit: {"intro": [PageBreak()] + h("Technical evidence"), "path": h("The network path"), "setup": h("Test setup"),
                        "outages": h("Every outage"), "drops": h("The 40 longest"), "files": h("Files and checksums")}
    checks = {"timing": {}, "per_server": [], "web": [], "other_checks": [], "equipment": [{"item": "Ethernet errors", "result": "0", "readings": 5}],
              "link_changes": []}
    cover = lambda kit: h("At a glance")
    text = _texts(casefile._assemble(cover, checks, appendix, tech)(kit, chunks))
    order = ["TITLE", "At a glance", "1. Where the fault is", "The network path", "Where loss starts along the path",
             "2. How often and when", "Outages", "Totals by length", "3. Ruling out the customer's side", "Test setup",
             "The customer's own equipment", "Left out", "Connection quality", "4. Technical appendix", "Every outage", "The 40 longest",
             "How this was measured", "Glossary", "Files and checksums", "Something new"]
    assert [text.index(x) for x in order] == sorted(text.index(x) for x in order)
    assert "Ten examples" not in text and "Technical evidence" not in text        # replaced by the 40 longest; the old intro page is gone
    assert text.count("<page>") == 4 and all(text[text.index(t) - 1] == "<page>" for _, t, _ in casefile.PARTS)


def test_without_technical_pages_the_examples_stay():
    from pdfutil import Kit
    from reportlab.platypus import Paragraph
    kit = Kit()
    appendix = lambda kit: {"Short drops: examples": [Paragraph("Ten examples", kit.H2)]}
    checks = {"timing": {}, "per_server": [], "web": [], "other_checks": [], "equipment": [], "link_changes": []}
    text = _texts(casefile._assemble(lambda kit: [], checks, appendix, None)(kit, {"header": []}))
    assert "Ten examples" in text and "4. Technical appendix" in text


def test_plain_cover_wording_leads_with_where_loss_starts():
    data = {"period": {"from": "a", "to": "b"}, "outages": {"count": 3, "total_downtime": "5m"}, "short_drops": {"count": 9}, "provider": "GammaNet",
            "findings": ["Fast bursts taken at the start of 9 drops: jargon.", "Since the move to the modem: in 3 of 3 outages the modem kept answering.",
                         "Fixed-time wired baseline: jargon."],
            "technical": {"drop_bursts": 10, "gateway_loss_percent_during_drops": 0.4,
                          "monitor_cabled_directly_to_provider_gateway_since": "2026-12-08 16:06",
                          "provider_routers_measured": [
                              {"hop": 2, "address": "[address]", "drops_where_loss_started_here": 0, "ignores_direct_pings": True},
                              {"hop": 3, "address": "198.51.100.3", "drops_where_loss_started_here": 7, "average_loss_percent_quiet": 0.0}]}}
    d = casefile.plain_draft(data)
    assert d["key_evidence"][0].startswith("Loss starts inside GammaNet's network: in 7 of 10 drop bursts, packets stopped at hop 3 (198.51.100.3)")
    assert "gateway lost only 0.4%" in d["key_evidence"][0] and "cabled straight into the GammaNet gateway" in d["key_evidence"][1]
    assert not any(x.startswith(("Fast bursts", "Fixed-time")) for x in d["key_evidence"])
    assert "hop 3 (198.51.100.3) and hop 2, the internal router before it" in d["requests"][0] and "[address]" not in d["requests"][0]
    assert "at hop 3 (198.51.100.3), not in the home" in d["summary"]
    assert "network operations or engineering team, not a home visit" in d["requests"][1] and "signal" in d["requests"][1]
    plain = casefile.plain_draft({**data, "technical": {}})
    assert plain["key_evidence"] == ["Since the move to the modem: in 3 of 3 outages the modem kept answering."]
    assert plain["requests"] == ["Check the line, the signal levels and the node serving this address at the times listed."]


def test_shared_hops_become_one_row_and_the_diagram_marks_where_loss_began():
    rows, starts = path()
    many = [dict(rows[2], ip=f"198.51.100.{50 + i}", ttl=5, first_loss=1, quiet_runs=10, quiet_loss=0.0, drop_runs=2, drop_loss=50.0) for i in range(5)]
    shown = technical.display_rows(rows[:4] + many + rows[4:])
    merged = [r for r in shown if r.get("group")]
    assert len(merged) == 1 and merged[0]["group"] == 5 and merged[0]["first_loss"] == 5 and merged[0]["quiet_runs"] == 50
    assert merged[0]["drop_loss"] == 50.0 and len(shown) == len(rows) + 1
    t = {"path": rows, "starts": starts}
    kh = technical.key_hop(t)
    assert (kh["ttl"], kh["ip"], kh["began"], kh["bursts"]) == (3, "198.51.100.3", 2, 3) and [r["ttl"] for r in kh["silent_before"]] == [2]
    nodes = technical.path_nodes(t, "8.8.8.8")
    assert [(n["title"], n["mark"]) for n in nodes] == [("NetMonitor", ""), ("Gateway", ""), ("Hop 2", "silent"), ("Hop 3", "loss"),
                                                         ("Hop 4", ""), ("Internet", "")]
    from pdfutil import Kit
    assert technical.diagram(Kit(), nodes, "Loss began here").width == 470
    assert technical.path_nodes({"path": [r for r in rows if not r["provider"]]}) is None


def test_glance_states_the_key_figures():
    rows, starts = path()
    o = [{"seconds": 60}, {"seconds": 240}]
    d = {"outages": o, "drop_list": [{"seconds": 3}, {"seconds": 5}], "plan": {"down": 500}, "down": {"median": 529},
         "report": {"speed": {"plan_pct_down": 106}}, "pack": {"periods": {"since": {"diagnosed": 2, "answered": 2}}},
         "left_out": [{"outages": [1], "drops": [1, 2]}]}
    tech = {"path": rows, "starts": starts, "provider": "GammaNet", "direct_since": datetime(2026, 12, 8)}
    got = dict(casefile._glance(d, tech, {"web": [{"failed": 3, "tried": 10}]}))
    assert got["Outages"].startswith("2, 5m") and got["Short drops"].startswith("2, ")
    assert got["Where loss starts"].startswith("Hop 3, 198.51.100.3 (GammaNet): in 2 of 3 drop bursts")
    assert got["Gateway during outages"].startswith("Answered in 2 of the 2") and got["Ordinary connections during drops"].startswith("3 of 10")
    assert "2026-12-08" in got["How it is connected"] and "106%" in got["Speed"] and got["Left out"].startswith("1 outage(s) and 2 drop(s)")
