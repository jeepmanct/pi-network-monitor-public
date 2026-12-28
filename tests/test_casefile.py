"""The provider case file: the period chosen, what the AI is told, the number check, and the download."""
import io
import json
import time
import zipfile
from datetime import datetime

import pytest
from werkzeug.security import generate_password_hash

import casechecks
import casefile
import config
import monitor_api
import share_server


def test_the_period_can_be_a_length_or_a_range():
    assert casefile.window({"amount": 6, "unit": "hours"}, now=100000.0) == (100000.0 - 6 * 3600, 100000.0)
    since, end = casefile.window({"from": "2026-12-08T10:00", "to": "2026-12-09T10:00"}, now=2e9)
    assert end - since == 86400
    for bad in ({}, {"amount": "nan", "unit": "days"}, {"amount": -1, "unit": "days"}, {"amount": 900, "unit": "days"},
                {"from": "2026-12-09T10:00", "to": "2026-12-08T10:00"}):
        with pytest.raises(casefile.CaseError):
            casefile.window(bad, now=2e9)


def test_addresses_never_reach_the_ai():
    text = "hop 10.0.0.99 mac aa:bb:cc:dd:ee:ff v6 2001:db8::1 at 2026-12-09 11:40:48"
    out = casefile.redact({"a": [text]})["a"][0]
    assert out == "hop [address] mac [address] v6 [address] at 2026-12-09 11:40:48"


def test_numbers_that_were_not_measured_are_listed():
    data = {"count": 15, "when": "2026-12-09 11:40", "loss": 2.72, "drops": 2434}
    sections = {"summary": "15 outages, 2.72% loss, 2,434 seconds on December 9 at 11:40.", "requests": ["Replace all 7 amplifiers."]}
    assert casefile.check_numbers(sections, data) == ["7"]


def test_the_ai_reply_and_its_cost_are_read(monkeypatch):
    monkeypatch.setattr(casefile.config, "get", lambda k, d=None: "key" if k == "ANTHROPIC_API_KEY" else d)
    reply = {k: "x" for k in casefile.SECTIONS[:4]} | {"key_evidence": ["a"], "requests": ["b"]}

    class Reply:
        status_code = 200

        def json(self):
            return {"stop_reason": "end_turn", "model": "claude-sonnet-5-5", "content": [{"type": "text", "text": json.dumps(reply)}],
                    "usage": {"input_tokens": 10000, "output_tokens": 3000}}

    sections, cost = casefile.ask_ai({}, post=lambda *a, **k: Reply())
    assert sections["key_evidence"] == ["a"] and cost["dollars"] == 0.05


def test_a_draft_is_kept_and_becomes_a_pdf_or_a_zip():
    now = time.time()

    def no_ai(data):
        raise casefile.CaseError("no key")

    with pytest.raises(casefile.CaseError):
        casefile.draft({"amount": 1, "unit": "days"}, ai=no_ai)                  # nothing measured: no document of nothing
    casefile.evidence.blipmon.log_blips([{"t": now - 600, "seconds": 9, "target": "internet", "where": "beyond", "network_id": None, "confirmed": True}])
    d = casefile.draft({"amount": 1, "unit": "days", "provider": "Acme", "account": "SECRET-1"}, ai=no_ai)
    assert d["problem"] == "no key" and d["form"]["provider"] == "Acme" and casefile.drafts()[0]["id"] == d["id"]
    assert d["sections"]["email_body"].endswith(casefile.evidence.FCC_NOTICE)
    pdf, name = casefile.build(d["id"], {"summary": "Edited <summary> & more"})
    assert pdf.startswith(b"%PDF-") and name.endswith(".pdf") and casefile.load(d["id"])["sections"]["summary"].startswith("Edited")
    data, name = casefile.build(d["id"], as_zip=True)
    z = zipfile.ZipFile(io.BytesIO(data))
    assert name.endswith(".zip") and {n.split(".")[-1] for n in z.namelist()} == {"pdf", "csv", "txt"}
    manifest = z.read("manifest.txt").decode()
    assert all(n in manifest for n in z.namelist() if n != "manifest.txt") and "SECRET-1" not in manifest
    with pytest.raises(casefile.CaseError):
        casefile.load("../../etc/passwd")


def test_it_needs_the_login_takes_only_json_and_is_never_shared():
    with open(config.API_CREDENTIALS_FILE, "w") as f:
        f.write("admin:" + generate_password_hash("pw"))
    client = monitor_api.app.test_client()
    auth = ("admin", "pw")
    assert client.get("/case-file").status_code == 401 and client.post("/case-file", json={}).status_code == 401
    assert client.get("/case-file", auth=auth).status_code == 200
    assert client.post("/case-file", data={"amount": "1"}, auth=auth).status_code == 400
    assert client.post("/case-file", json={}, auth=auth).status_code == 400
    assert share_server.app.test_client().get("/case-file").status_code == 404


def test_cross_checks_compare_servers_failures_and_link_changes():
    probes = [{"dests": [{"ip": "8.8.8.8", "loss": 50.0}, {"ip": "1.1.1.1", "loss": 100.0}],
               "web": [{"kind": "tcp", "target": "1.1.1.1", "ok": False}]}, {"dests": [{"ip": "8.8.8.8", "loss": 0.0}]}]
    assert casechecks.per_server(probes)[0] == {"server": "8.8.8.8", "bursts": 2, "bursts_with_loss": 1, "average_loss_percent": 25.0}
    assert casechecks.web_results(probes) == [{"check": "TCP connection: 1.1.1.1", "failed": 1, "tried": 1}]
    r = casechecks.during([(100, 0), (120, 1), (5000, 1)], [(90, 110)])
    assert (r["during_failed"], r["during_tried"], r["other_failed_percent"]) == (1, 2, 0.0)

    def query(sql):
        return [{"time": 1000, "value": 3}, {"time": 90000, "value": 1}] if "carrier" in sql else []

    outage = {"start": datetime.fromtimestamp(1100), "end": datetime.fromtimestamp(1200), "seconds": 100}
    c = casechecks.gather({"network_id": "n", "since_ts": 0, "end_ts": 100000, "outages": [outage], "drop_list": []}, query)
    assert [x["near_an_outage"] for x in c["link_changes"]] == ["yes", "no"] and c["other_checks"] == []


def test_timing_groups_by_hour_day_and_length_and_keeps_weekdays_for_long_periods():
    at = datetime(2026, 12, 9, 11, 40).timestamp()
    d = {"since_ts": at - 86400, "end_ts": at + 3600, "outages": [{"start": datetime.fromtimestamp(at), "seconds": 233}],
         "drop_list": [{"t": at + 10, "seconds": 5}, {"t": at + 60, "seconds": 45}]}
    t = casechecks.timing(d)
    assert t["by_hour"] == [{"hour": "11:00", "outages": 1, "outage_seconds": 233, "drops": 2, "drop_seconds": 50}]
    assert t["by_day"][0]["date"] == "2026-12-09" and t["by_weekday"] == []
    assert [(r["length"], r["outages"], r["short_drops"]) for r in t["by_length"]] == [
        ("under 10 seconds", 0, 1), ("30 to 59 seconds", 0, 1), ("1 to 5 minutes", 1, 0)]
    assert t["bursts"][0]["drops"] == 2
    assert casechecks.timing({**d, "since_ts": at - 20 * 86400})["by_weekday"][0]["day"] == "Wednesday"


def test_weather_at_drops_is_set_beside_the_whole_period():
    at = datetime(2026, 12, 9, 11, 40).timestamp()
    readings = [{"time": at - 60, "temp_c": 0, "humidity_pct": 90, "precip_mm": 1.0, "wind_kmh": 10},
                {"time": at + 7200, "temp_c": 10, "humidity_pct": 50, "precip_mm": 0, "wind_kmh": 0},
                {"time": at + 9000, "temp_c": 10, "humidity_pct": 50}]
    w = casechecks.weather(readings, [{"start": datetime.fromtimestamp(at), "seconds": 60}], [{"t": at + 40000, "seconds": 5}])
    assert w["events_with_weather"] == 1 and w["events"] == 2
    assert w["at_events"]["temp_f"] == 32 and w["at_events"]["rain_share_pct"] == 100 and w["whole_period"]["rain_share_pct"] == 33
    assert w["by_day"][0] == {"date": "2026-12-09", "low_f": 32, "high_f": 50, "max_wind_mph": 6, "readings_with_rain": 1, "outages": 1, "drops": 1}
    assert casechecks.weather([], [], []) is None


def test_case_file_weather_includes_sunshine_when_logged():
    at = datetime(2026, 7, 9, 13, 0).timestamp()
    readings = [{"time": at, "temp_c": 30, "humidity_pct": 40, "cloud_pct": 10, "direct_wm2": 700, "is_day": 1},
                {"time": at + 3600, "temp_c": 28, "humidity_pct": 45, "cloud_pct": 90, "direct_wm2": 20, "is_day": 1},
                {"time": at + 36000, "temp_c": 20, "humidity_pct": 70, "cloud_pct": 50, "direct_wm2": 0, "is_day": 0}]
    w = casechecks.weather(readings, [{"start": datetime.fromtimestamp(at), "seconds": 60}], [])
    assert w["at_events"]["sun_out_share_pct"] == 100 and w["at_events"]["night_share_pct"] == 0 and w["at_events"]["cloud_pct"] == 10
    assert w["whole_period"]["sun_out_share_pct"] == 50 and w["whole_period"]["night_share_pct"] == 33 and w["whole_period"]["cloud_pct"] == 50
    old = casechecks.weather([{"time": at, "temp_c": 0, "humidity_pct": 90}], [], [])
    assert old["whole_period"]["cloud_pct"] is None and old["whole_period"]["sun_out_share_pct"] is None


def test_long_lists_are_summed_up_with_a_few_examples():
    drops = [{"t": i, "seconds": s, "where": w} for i, (s, w) in enumerate([(2, "beyond")] * 8 + [(20, "local"), (90, None)])]
    t = casefile.drop_totals(drops)
    assert t["seconds"] == 126 and t["median"] == 2
    assert t["bands"] == [("Under 5 seconds", 8, 16), ("15 to 59 seconds", 1, 20), ("A minute or more", 1, 90)]
    assert t["where"][0] == ("beyond", 8, 16) and ("unknown", 1, 90) in t["where"]
    assert [b["seconds"] for b in t["longest"]] == [90, 20, 2, 2, 2]


def test_window_matching_is_the_same_as_checking_every_window():
    from spans import within
    windows = [(100, 110), (105, 130), (500, 500), (50, 60)]
    for pad in (0, 7):
        hit = within(windows, pad)
        assert all(hit(t) == any(a - pad <= t <= b + pad for a, b in windows) for t in range(600))
    assert not within([])(1)


def test_period_is_limited_to_30_days_and_earlier_outages_are_stated():
    now = datetime(2026, 12, 9, 12).timestamp()
    assert casefile.window({"amount": 30, "unit": "days"}, now)
    with pytest.raises(casefile.CaseError):
        casefile.window({"amount": 31, "unit": "days"}, now)
    d = {"since_ts": now, "network_id": "net-aaaaaaaa"}
    rows = lambda sql: [{"n": 12}] if "count" in sql else [{"time": datetime(2026, 11, 13, 23).timestamp()}]
    assert "12 outage(s) between 2026-11-13" in casefile.earlier(d, rows)
    assert casefile.earlier(d, lambda sql: []) is None


def test_earlier_outages_say_where_they_were_measured(monkeypatch):
    move = datetime(2026, 12, 8, 16, 6)
    after_move = int(move.timestamp())
    rows = lambda sql: ([{"n": 3}] if f"time > {after_move}s" in sql else [{"n": 789}]) if "count" in sql \
        else [{"time": datetime(2026, 11, 13, 23).timestamp()}]
    monkeypatch.setattr(casefile.netsetup, "move_for", lambda nid=None: move)
    none_after = lambda sql: [] if f"time > {after_move}s" in sql else rows(sql)
    at_move = casefile.earlier({"since_ts": datetime(2026, 12, 8, 16, 10).timestamp(), "network_id": "net-aaaaaaaa"}, none_after)
    assert at_move.endswith("start of this report (measured behind the customer's router, before the monitor was moved onto the gateway).")
    later = casefile.earlier({"since_ts": datetime(2026, 12, 20).timestamp(), "network_id": "net-aaaaaaaa"}, rows)
    assert "(those before 2026-12-08 16:06 were measured behind the customer's router" in later
    monkeypatch.setattr(casefile.netsetup, "move_for", lambda nid=None: None)
    assert casefile.earlier({"since_ts": datetime(2026, 12, 20).timestamp(), "network_id": "net-aaaaaaaa"}, rows).endswith("this report.")
