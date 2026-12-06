"""Service credits, report ledger, congestion, multi-server speeds, modem stats, monthly report."""
import sla
import netsettings
from datetime import datetime

NOW = datetime(2026, 11, 20, 12, 0).astimezone().timestamp()


def fake_query(samples, outages):
    """outages: [(recovery_epoch, seconds)]"""
    def q(sql):
        if "count(value)" in sql:
            return [{"v": samples}]
        if "network_outage_duration" in sql:
            return [{"time": t, "value": v} for t, v in outages]
        return []
    return q


def test_tier_parsing_and_credit_choice():
    tiers = sla.parse_tiers("99=10, 99.9=5, 95=25")
    assert [t["below_pct"] for t in tiers] == [99.9, 99.0, 95.0]
    assert sla.credit_for(99.95, tiers, 100) == (0, 0)
    assert sla.credit_for(99.5, tiers, 100) == (5, 5.0)
    assert sla.credit_for(98.0, tiers, 100) == (10, 10.0)
    assert sla.credit_for(90.0, tiers, 100) == (25, 25.0)
    for bad in ("99.9", "0=5", "99=150"):
        try:
            sla.parse_tiers(bad)
            raise AssertionError(bad)
        except ValueError:
            pass


def test_month_bounds_cap_the_current_month():
    start, end, partial = sla.month_bounds(2026, 11, NOW)
    assert partial and end == NOW
    start, end, partial = sla.month_bounds(2026, 10, NOW)
    assert not partial and end - start == 31 * 86400 or abs((end - start) - 31 * 86400) <= 3600


def test_availability_breach_and_credit(register_networks, net):
    register_networks(net)
    netsettings.update(net, {"sla": {"price": 100, "target_pct": 99.9, "tiers": "99.9=5, 99=10"}})
    start, end, _ = sla.month_bounds(2026, 10, NOW)
    span = end - start
    samples = int(span / 60)                                        # full coverage
    down = 0.5 / 100 * span                                         # 0.5% down -> 99.5% available
    r = sla.compute(2026, 10, net, now=NOW, query=fake_query(samples, [(start + 86400, down)]), blips=[], interval=60)
    assert r["coverage_pct"] == 100.0 and r["outages"] == 1
    assert abs(r["availability_pct"] - 99.5) < 0.01 and r["breach"]
    assert r["credit_pct"] == 5 and r["credit_amount"] == 5.0
    assert abs(r["pro_rata_amount"] - 0.5) < 0.01
    assert "below the promised 99.9%" in sla.describe(r) and "$5.00" in sla.describe(r)


def test_good_month_has_no_credit_and_partial_monitoring_is_reported(register_networks, net):
    register_networks(net)
    netsettings.update(net, {"sla": {"price": 100, "tiers": "99.9=5"}})
    start, end, _ = sla.month_bounds(2026, 10, NOW)
    r = sla.compute(2026, 10, net, now=NOW, query=fake_query(int((end - start) / 60 / 2), []), blips=[], interval=60)
    assert r["coverage_pct"] == 50.0 and not r["breach"] and r["credit_amount"] == 0
    r = sla.compute(2026, 9, net, now=NOW, query=fake_query(0, []), blips=[], interval=60)
    assert r["availability_pct"] is None and "no measurements" in sla.describe(r)


def test_short_drops_inside_an_outage_are_not_double_counted(register_networks, net):
    register_networks(net)
    start, end, _ = sla.month_bounds(2026, 10, NOW)
    outage_end = start + 5000
    blips = [{"t": outage_end - 100, "seconds": 20, "target": "internet"}, {"t": start + 90000, "seconds": 30, "target": "internet"}]
    r = sla.compute(2026, 10, net, now=NOW, query=fake_query(int((end - start) / 60), [(outage_end, 600)]), blips=blips, interval=60)
    assert r["short_drop_seconds"] == 30


def test_sla_settings_validation(register_networks, net):
    register_networks(net)
    for bad in ({"price": -5}, {"target_pct": 50}, {"tiers": "oops"}):
        with pytest.raises(ValueError):
            netsettings.update(net, {"sla": bad})
    assert netsettings.get(net)["sla"]["tiers"] == []


# ------------------------------------------------------------------ ledger
import json
import ledger
import pytest


def test_ledger_chain_detects_tampering(tmp_path):
    f1, f2 = tmp_path / "a.pdf", tmp_path / "b.pdf"
    f1.write_bytes(b"report one"); f2.write_bytes(b"report two")
    e1 = ledger.record_file(f1, "evidence")
    e2 = ledger.record_file(f2, "case")
    assert e2["prev"] == e1["hash"] and ledger.verify_chain() == (True, None)
    log = json.loads(ledger.FILE.read_text())
    log[0]["name"] = "forged.pdf"                                    # alter an old entry
    ledger.FILE.write_text(json.dumps(log))
    assert ledger.verify_chain() == (False, 1)
    log[0]["name"] = "a.pdf"
    ledger.FILE.write_text(json.dumps(log[1:]))                      # delete an entry
    assert ledger.verify_chain()[0] is False


def test_verify_file_accepts_the_genuine_and_rejects_modified(tmp_path):
    f = tmp_path / "r.pdf"
    f.write_bytes(b"%PDF-genuine")
    ledger.record_file(f, "evidence")
    ok, msg = ledger.verify_file(f)
    assert ok and "Genuine" in msg
    f.write_bytes(b"%PDF-genuine!")                                   # one byte changed
    ok, msg = ledger.verify_file(f)
    assert not ok and "NOT in the ledger" in msg


def test_report_id_matches_the_entry_that_follows(tmp_path):
    first = ledger.next_id()
    f = tmp_path / "x.pdf"
    f.write_bytes(b"x")
    e = ledger.record_file(f, "evidence")
    assert first == f"R{e['seq']}-{e['prev'][:8]}" and ledger.next_id() != first


def test_generated_reports_are_recorded_and_checkable_over_the_api(register_networks, net, influx):
    import base64
    import config
    from werkzeug.security import generate_password_hash
    import monitor_api
    register_networks(net)
    open(config.API_CREDENTIALS_FILE, "w").write("admin:" + generate_password_hash("secret"))
    c = monitor_api.app.test_client()
    auth = {"Authorization": "Basic " + base64.b64encode(b"admin:secret").decode()}
    r = c.get("/report/evidence.pdf?days=7", headers=auth)
    assert r.status_code == 200
    import hashlib
    sha = hashlib.sha256(r.data).hexdigest()
    got = c.get(f"/ledger/lookup?sha256={sha}").get_json()           # open endpoint: needs no login
    assert got["found"] and got["chain_ok"] and got["report"]["kind"] == "evidence"
    assert c.get("/ledger/lookup?sha256=" + "0" * 64).get_json()["found"] is False
    assert c.get("/ledger/lookup?sha256=zzz").status_code == 400


# ----------------------------------------------------------------- monthly report
import email
import monthly_report
import mailer
from datetime import datetime as _dt


def test_previous_month_handles_january():
    jan = _dt(2026, 1, 1, 8, 30).astimezone().timestamp()
    assert monthly_report.previous_month(jan) == (2025, 12)
    assert monthly_report.previous_month(_dt(2026, 11, 1, 8, 30).astimezone().timestamp()) == (2026, 10)


def test_monthly_report_content_and_ledger(register_networks, net, influx):
    register_networks(net)
    netsettings.update(net, {"sla": {"price": 80, "tiers": "99.9=5"}})
    subject, body, filename, pdf = monthly_report.build(now=_dt(2026, 11, 1, 8, 30).astimezone().timestamp())
    assert subject == "Monthly report: October 2026" and pdf[:5] == b"%PDF-" and filename.startswith("monthly-2026-10")
    assert "Service credit" in body and "ledger head" in body and "netmon verify" in body
    assert ledger.find(__import__("hashlib").sha256(pdf).hexdigest())["kind"] == "monthly"


def test_monthly_report_respects_the_setting(monkeypatch, influx, capsys):
    sent = []
    monkeypatch.setattr(mailer, "send_email", lambda *a, **k: sent.append((a, k)))
    monkeypatch.setattr(mailer, "load_config", lambda: {"monthly_report_enabled": False, "smtp_host": "x", "from_address": "a", "to_address": "b"})
    monthly_report.main()
    assert sent == [] and "off" in capsys.readouterr().out


def test_email_attachments_are_real_mime_parts(monkeypatch):
    captured = {}

    class FakeSMTP:
        def __init__(self, *a, **k): pass
        def starttls(self): pass
        def login(self, *a): pass
        def sendmail(self, frm, to, msg): captured["msg"] = msg
        def quit(self): pass
    monkeypatch.setattr(mailer.smtplib, "SMTP", FakeSMTP)
    cfg = {"smtp_host": "smtp.example", "smtp_port": 587, "use_tls": True, "from_address": "a@x", "to_address": "b@x"}
    mailer.send_email("Hello", "body text", cfg, attachments=[("r.pdf", b"%PDF-1", "pdf")])
    msg = email.message_from_string(captured["msg"])
    parts = list(msg.walk())
    assert any(p.get_filename() == "r.pdf" and p.get_payload(decode=True) == b"%PDF-1" for p in parts)
    assert any(p.get_content_type() == "text/plain" for p in parts)


# ------------------------------------------------------------- evening congestion
import insights


def _hours(evening, night, other):
    return [night if 2 <= h < 6 else evening if 19 <= h < 23 else other for h in range(24)]


def test_clock_following_slowdown_is_called_congestion():
    c = insights.congestion(_hours(150, 400, 380), _hours(60, 12, 20))
    assert c["level"] == "severe" and c["speed_drop_pct"] > 60 and c["latency_ratio"] == 5.0
    assert "shared line" in c["text"] and "typical of cable" in c["text"]


def test_steady_connection_is_not_flagged():
    c = insights.congestion(_hours(395, 400, 398), _hours(12, 12, 12))
    assert c["level"] == "none" and "No evening slowdown" in c["text"]


def test_congestion_needs_data_and_levels_scale():
    assert insights.congestion([None] * 24, [None] * 24) is None
    level = lambda evening: insights.congestion(_hours(evening, 400, 400), [None] * 24)["level"]
    assert [level(395), level(340), level(300), level(260), level(200)] == ["none", "mild", "mild", "moderate", "severe"]   # 1%, 15%, 25%, 35%, 50% slower


def test_findings_mention_latency_when_congested():
    speed = {"down_by_hour": _hours(150, 400, 380), "plan_pct_down": None, "tests": 5, "median_down": 300,
             "congestion": insights.congestion(_hours(150, 400, 380), _hours(60, 12, 20))}
    out = {"count": 0, "total_seconds": 0, "longest_seconds": 0, "hours_between": None, "by_hour": [0] * 24, "by_weekday": [0] * 7, "by_cause": {}}
    f = insights.findings(out, speed, 7)
    assert any("Latency is 5.0x higher from 7-11 PM" in x for x in f) and any("lower from 7-11 PM" in x for x in f)


# ------------------------------------------------------------ multi-server speed
import multi_speed

SERVERS = [{"id": 1, "name": "Alpha", "host": "alphaville.xx.speedtest.alpha.com", "location": "Alphaville, XX"},
           {"id": 2, "name": "BetaNet", "host": "speed05.betanet.com", "location": "Betaville, XX"},
           {"id": 3, "name": "BetaNet", "host": "speed11.betanet.com", "location": "East Betaville, XX"},
           {"id": 4, "name": "GammaNet Online", "host": "speedtest03.srv.example.gammanet.net", "location": "Gammaville, XX"},
           {"id": 5, "name": "Contabo", "host": "ewr.speedtest.contabo.net", "location": "Deltaville, XX"}]


def test_provider_keywords_from_name_org_and_route_names():
    w = multi_speed.keywords("", "AS64500 Zetacom Business", ["198-51-100-1.bng02.example.xx.ip.alphanet.net"])
    assert {"zetacom", "alpha"} <= w and "business" not in w and "46690" not in "".join(w)


def test_server_selection_prefers_the_providers_server_and_diverse_others():
    picked = multi_speed.classify(SERVERS, {"alpha"})
    assert [(s["kind"], s["id"]) for s in picked] == [("isp", 1), ("other", 2), ("other", 4), ("other", 5)]   # one BetaNet only
    assert [s["kind"] for s in multi_speed.classify(SERVERS, set())] == ["other"] * 3                         # unknown provider: no 'isp'
    assert multi_speed.classify(SERVERS, {"gammanet"})[0]["id"] == 4


def _row(sid, name, kind, down):
    return {"t": 1, "kind": kind, "server": {"id": sid, "name": name, "location": "X"}, "down": down, "up": down / 10, "ping": 10}


def test_peering_problem_is_named_when_other_networks_are_slower():
    rows = [_row(1, "Alpha", "isp", 400), _row(2, "BetaNet", "other", 150), _row(4, "GammaNet Online", "other", 170)] * 3
    c = multi_speed.compare(rows, "Alpha")
    assert "peering" in c["finding"] and "60% slower" in c["finding"]
    assert c["servers"][0]["kind"] == "isp" and c["servers"][0]["tests"] == 3


def test_no_conclusion_from_too_few_tests():
    rows = [_row(1, "Alpha", "isp", 56), _row(2, "BetaNet", "other", 383), _row(4, "GammaNet Online", "other", 103)]
    f = multi_speed.compare(rows, "Alpha")["finding"]
    assert f.startswith("Collecting data") and "busy test server" in f


def test_a_consistently_slow_provider_server_is_not_blamed_on_the_line():
    rows = [_row(1, "Alpha", "isp", 60), _row(2, "BetaNet", "other", 380)] * 3
    f = multi_speed.compare(rows, "Alpha")["finding"]
    assert "may simply be busy" in f


def test_similar_speeds_mean_healthy_peering_and_no_data_means_no_finding():
    rows = [_row(1, "Alpha", "isp", 400), _row(2, "BetaNet", "other", 390)] * 3
    assert "peering looks healthy" in multi_speed.compare(rows)["finding"]
    assert multi_speed.compare([])["finding"] is None
    assert multi_speed.compare([_row(2, "BetaNet", "other", 390)])["finding"] is None


# ------------------------------------------------------------------ modem stats
import modem_stats

ARRIS = """<html><body><table class="simpleTable">
<tr><th colspan=9><strong>Downstream Bonded Channels</strong></th></tr>
<tr><td><strong>Channel</strong></td><td><strong>Lock Status</strong></td><td><strong>Modulation</strong></td><td><strong>Channel ID</strong></td><td><strong>Frequency</strong></td><td><strong>Power</strong></td><td><strong>SNR/MER</strong></td><td><strong>Corrected</strong></td><td><strong>Uncorrectables</strong></td></tr>
<tr><td>1</td><td>Locked</td><td>QAM256</td><td>1</td><td>567000000 Hz</td><td>0.7 dBmV</td><td>40.9 dB</td><td>12</td><td>0</td></tr>
<tr><td>2</td><td>Locked</td><td>QAM256</td><td>2</td><td>573000000 Hz</td><td>1.2 dBmV</td><td>40.5 dB</td><td>8</td><td>0</td></tr>
</table><table class="simpleTable">
<tr><th colspan=7><strong>Upstream Bonded Channels</strong></th></tr>
<tr><td>Channel</td><td>Channel ID</td><td>Lock Status</td><td>US Channel Type</td><td>Frequency</td><td>Width</td><td>Power</td></tr>
<tr><td>1</td><td>1</td><td>Locked</td><td>SC-QAM Upstream</td><td>16400000 Hz</td><td>6400000 Hz</td><td>41.0 dBmV</td></tr>
</table></body></html>"""

MOTOROLA = """<table><tr><td colspan=9>Downstream Bonded Channels</td></tr>
<tr><th>Channel</th><th>Lock Status</th><th>Modulation</th><th>Channel ID</th><th>Freq. (MHz)</th><th>Pwr (dBmV)</th><th>SNR (dB)</th><th>Corrected</th><th>Uncorrected</th></tr>
<tr><td>1</td><td>Locked</td><td>256QAM</td><td>20</td><td>699.00</td><td>-9.5</td><td>27.1</td><td>1500</td><td>240</td></tr>
<tr><td>2</td><td>Not Locked</td><td>256QAM</td><td>21</td><td>705.00</td><td>-9.9</td><td>26.5</td><td>2200</td><td>310</td></tr></table>
<table><tr><td colspan=7>Upstream Bonded Channels</td></tr>
<tr><th>Channel</th><th>Lock Status</th><th>US Channel Type</th><th>Channel ID</th><th>Symb. Rate</th><th>Freq. (MHz)</th><th>Pwr (dBmV)</th></tr>
<tr><td>1</td><td>Locked</td><td>ATDMA</td><td>3</td><td>5120</td><td>30.60</td><td>52.5</td></tr></table>"""


def test_parses_arris_style_page_and_a_healthy_reading_has_no_problems():
    p = modem_stats.parse(ARRIS)
    assert len(p["downstream"]) == 2 and len(p["upstream"]) == 1
    ch = p["downstream"][0]
    assert ch["power"] == 0.7 and ch["snr"] == 40.9 and ch["freq_mhz"] == 567.0 and ch["corr"] == 12 and ch["uncorr"] == 0
    assert p["upstream"][0]["power"] == 41.0
    agg = modem_stats.evaluate(p)
    assert agg["problems"] == [] and agg["levels_bad"] == 0 and agg["ds_locked"] == 2 and agg["ds_snr_min"] == 40.5


def test_parses_motorola_style_page_and_flags_bad_levels():
    p = modem_stats.parse(MOTOROLA)
    assert p["downstream"][0]["freq_mhz"] == 699.0 and p["downstream"][1]["lock"] == "Not Locked"
    agg = modem_stats.evaluate(p)
    text = " ".join(agg["problems"])
    assert "downstream power -9.9 to -9.5" in text and "SNR as low as 26.5" in text
    assert "upstream power 52.5" in text and "1 of 2 downstream channels are not locked" in text
    assert agg["levels_bad"] == 4 and agg["uncorrected"] == 550


def test_unrecognised_pages_are_reported_not_guessed():
    for html in ("<html><body>Login required</body></html>", "<table><tr><td>a</td><td>b</td></tr></table>"):
        try:
            modem_stats.parse(html)
            raise AssertionError("parsed garbage")
        except ValueError as e:
            assert "no signal-level tables" in str(e)


def test_error_counter_resets_after_a_modem_reboot_count_from_zero():
    assert modem_stats.delta(120, 100) == 20 and modem_stats.delta(5, 100) == 5 and modem_stats.delta(7, None) == 7


def test_collector_end_to_end(monkeypatch, register_networks, net, influx, capsys, tmp_path):
    register_networks(net)
    assert modem_stats.main([]) == 0 and "No cable modem is set up" in capsys.readouterr().out
    netsettings.update(net, {"modem": {"url": "http://192.168.100.1/", "user": "", "password": ""}})
    monkeypatch.setattr(modem_stats, "fetch", lambda url, user="", password="": ARRIS)
    assert modem_stats.main([]) == 0
    assert "2 downstream / 1 upstream channels; OK" in capsys.readouterr().out
    assert influx.written("modem_ds_snr_min") and influx.written("modem_levels_bad")
    assert modem_stats.SNAPSHOT.exists()
    monkeypatch.setattr(modem_stats, "fetch", lambda *a, **k: "<html>nope</html>")
    assert modem_stats.main([]) == 1 and "could not read its signal tables" in capsys.readouterr().out
    def boom(*a, **k): raise OSError("timed out")
    monkeypatch.setattr(modem_stats, "fetch", boom)
    assert modem_stats.main([]) == 1 and "Could not reach the modem" in capsys.readouterr().out
    page = tmp_path / "saved.html"
    page.write_text(MOTOROLA)
    assert modem_stats.main([str(page)]) == 0 and "levels_bad" in capsys.readouterr().out


def test_modem_password_is_never_echoed_and_diagnostics_are_open(register_networks, net, influx):
    import base64
    import config
    from werkzeug.security import generate_password_hash
    import monitor_api
    register_networks(net)
    open(config.API_CREDENTIALS_FILE, "w").write("admin:" + generate_password_hash("secret"))
    c = monitor_api.app.test_client()
    auth = {"Authorization": "Basic " + base64.b64encode(b"admin:secret").decode()}
    r = c.post(f"/networks/{net}/settings", json={"modem": {"url": "http://192.168.100.1/", "user": "admin", "password": "hunter2"}}, headers=auth)
    assert r.status_code == 200
    st = c.get("/networks", headers=auth).get_json()["networks"][0]["settings"]["modem"]
    assert st == {"url": "http://192.168.100.1/", "user": "admin", "password_set": True} and "hunter2" not in c.get("/networks", headers=auth).get_data(as_text=True)
    assert c.post(f"/networks/{net}/settings", json={"modem": {"url": "ftp://x"}}, headers=auth).status_code == 400
    assert oct(netsettings.FILE.stat().st_mode & 0o777) == "0o600"          # the login is stored privately
    d = c.get("/diagnostics/modem").get_json()
    assert d["configured"] is True and "limits" in d


def test_cable_signal_alert_text_names_what_is_wrong(net):
    snap = {"network_id": net, "time": 1, "parsed": modem_stats.parse(MOTOROLA), "summary": modem_stats.evaluate(modem_stats.parse(MOTOROLA))}
    modem_stats.SNAPSHOT.write_text(json.dumps(snap))
    import alerts
    text = alerts.render(next(r for r in alerts.effective_rules() if r["id"] == "modem_levels"), 4, 0, {"down": 0})
    assert "downstream SNR as low as 26.5" in text and "provider's to fix" in text


def test_evidence_includes_the_modem_section_when_present(net, tmp_path):
    snap = {"network_id": net, "time": 1, "parsed": modem_stats.parse(ARRIS), "summary": modem_stats.evaluate(modem_stats.parse(ARRIS))}
    modem_stats.SNAPSHOT.write_text(json.dumps(snap))
    import evidence
    d = evidence.gather(7)
    assert d["modem"]["summary"]["ds_channels"] == 2
    out = evidence.build_pdf(tmp_path / "e.pdf", d)
    assert b"%PDF-" == open(out, "rb").read(5)
