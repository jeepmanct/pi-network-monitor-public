"""Shared Outage Summary links (modelled on the hamai/adamai Sharing tab): the link store, what the public may see, and the public server."""
import json
import os
import re
import time

import pytest

import config
import share
import share_server

NET = "net-abc123"
DAY = 86400


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(share, "FILE", str(tmp_path / "shares.json"))
    monkeypatch.setattr(share, "VISITS_FILE", str(tmp_path / "visits.json"))
    monkeypatch.setattr(share, "ACCESS_FILE", str(tmp_path / "access.jsonl"))
    share_server._hits.clear(); share_server._cache.clear(); share_server._live_cache.clear()


def mk(name="Walt", **kw):
    return share.add_link(NET, name, **kw)


# ---- the link store
def test_a_link_has_who_its_for_and_the_owner_can_copy_it_again():
    l = mk("Walt", note="from the ISP", welcome="Hi Walt")
    assert l["name"] == "Walt" and l["note"] == "from the ISP" and len(l["token"]) >= 40
    assert share.summary()[0]["token"] == l["token"]                                # re-copyable, like hamai


def test_files_are_private():
    mk()
    mode = lambda p: oct(os.stat(p).st_mode & 0o777)
    assert mode(share.FILE) == "0o600"


def test_a_name_is_required_and_choices_are_limited():
    with pytest.raises(ValueError, match="name"):
        mk("  ")
    with pytest.raises(ValueError):
        mk(expires_days=365)
    with pytest.raises(ValueError):
        mk(max_days=90)
    assert mk("Never", expires_days=0)["expires"] == 0
    assert mk("Week", expires_days=7, now=1000)["expires"] == 1000 + 7 * DAY


def test_valid_wrong_and_expired_tokens():
    l = mk(expires_days=1, now=1000)
    assert share.find_link(l["token"])["id"] == l["id"]
    assert share.find_link(l["token"] + "x") is None and share.find_link("") is None and share.find_link(None) is None
    assert share.expired(l, now=1000 + 2 * DAY) and not share.expired(l, now=1000 + 3600)
    assert not share.expired(mk("n", expires_days=0), now=1e12)                    # never expires


def test_rotate_kills_the_old_link_at_once_and_revoke_removes_it():
    l = mk()
    share.rotate_link(l["id"])
    assert share.find_link(l["token"]) is None
    new = share.links()[0]["token"]
    assert share.find_link(new) and new != l["token"]
    assert share.revoke_link(l["id"]) and share.find_link(new) is None and not share.revoke_link(l["id"])


def test_extend_pushes_the_end_date_and_refuses_for_never_expiring_links():
    l = mk(expires_days=7, now=1000)
    assert share.extend_link(l["id"], 30, now=1000) == 1000 + 37 * DAY
    n = mk("n", expires_days=0)
    with pytest.raises(ValueError, match="never expires"):
        share.extend_link(n["id"])
    gone = mk("old", expires_days=1, now=1000)
    assert share.extend_link(gone["id"], 30, now=1000 + 10 * DAY) == 1000 + 10 * DAY + 30 * DAY    # an ended link restarts from today


def test_link_cap():
    for i in range(share.MAX_LINKS):
        mk(f"p{i}")
    with pytest.raises(ValueError, match="revoke some"):
        mk("one too many")


def test_visits_count_first_open_and_idle_links_can_be_revoked():
    l = mk(now=1000)
    assert share.visit(l["id"], now=2000) == 0 and share.visit(l["id"], now=2100) == 1
    s = share.summary(now=2200)[0]
    assert s["visits"] == 2 and s["last"] == 2100 and s["week"] == 2
    assert share.idle_links(30, now=2100 + 29 * DAY) == []
    assert [n for _, n, _ in share.idle_links(30, now=2100 + 31 * DAY)] == ["Walt"]
    quiet = mk("Quiet", now=1000)                                                  # never opened: counts from the day it was made
    assert sorted(share.revoke_idle(30, now=1000 + 40 * DAY)) == ["Quiet", "Walt"]
    assert share.find_link(quiet["token"]) is None and share.find_link(l["token"]) is None and share.links() == []


def test_access_log_summarises_failed_attempts_per_address():
    l = mk()
    now = time.time()
    share.log_access(l["id"], "1.2.3.4", "page", 200, now)
    for _ in range(3):
        share.log_access("bad", "9.9.9.9", "wrong token", 404, now)
    a = share.access_summary(now=now)
    assert a["failed_24h"] == 3 and a["failed_ips"] == [("9.9.9.9", 3)]
    assert a["recent"][-1]["name"] == "Walt" and any(r["name"] == "bad link" for r in a["recent"])
    assert oct(os.stat(share.ACCESS_FILE).st_mode & 0o777) == "0o600"


# ---- scrubbing and the guard
def test_scrub_removes_addresses_names_and_links_but_leaves_times_alone():
    s = share.scrub("8.8.8.8 and fe80::1c2:3d4, aa:bb:cc:dd:ee:ff, http://x.y/z, pi.example-tailnet.ts.net, at 10:08:15 on 2026-11-17T18:30:16Z")
    assert not re.search(r"\d+\.\d+\.\d+\.\d+|aa:bb|http|ts\.net|fe80", s)
    assert "10:08:15" in s and "2026-11-17T18:30:16Z" in s


def test_guard_refuses_anything_address_like_or_named_after_this_device():
    with pytest.raises(share.ShareError):
        share.guard({"x": "router at 192.168.88.1"})
    with pytest.raises(share.ShareError):
        share.guard({"x": config.HOSTNAME})
    assert share.guard({"x": "12 outages, 3.5 min"})


def summary():
    ev = [{"type": "diagnosis", "text": "Other addresses answered (8.8.8.8, 9.9.9.9)."}, {"type": "event", "text": "Device Johns-iPhone joined Wi-Fi HomeNet"},
          {"type": "weather", "text": "Weather: 37°F"}]
    out = {"start": "2026-11-17T10:00:00Z", "end": "2026-11-17T10:01:00Z", "start_ts": 1.0, "seconds": 60, "cause": "provider", "cause_label": "Provider connection",
           "evidence": ev, "flags": {"own_equipment_fault": False}, "temp_f": 37}
    return {"days": 7, "generated": "2026-11-17T18:30:00Z", "count": 1, "total_seconds": 60, "longest_seconds": 60, "quiet_days": 0,
            "episodes": [{"start": "2026-11-17T10:00:00Z", "end": "2026-11-17T11:00:00Z", "count": 3, "total_seconds": 90}],
            "day_list": [{"date": "2026-11-17", "count": 1, "total_seconds": 60, "longest_seconds": 60, "causes": {"provider": 1}, "by_hour": [0] * 24, "outages": [out]}],
            "causes": [{"title": "T", "confidence": "low", "why": ["router 192.168.1.1 answered"], "try": ["Open http://192.168.100.1/"], "score": 0.5, "id": "x"}],
            "network_label": "Smith house", "network_id": NET,
            "troubleshoot": {"modem": {"state": "not_collecting", "configured": True, "message": "Open http://192.168.100.1/ and use the login"},
                             "compare": {"available": True, "window": "w", "quiet_day": "d", "rows": [], "weather": None, "verdict": "v"},
                             "provider_pack": "REPORT", "weather": {"error": "boom"}, "baseline": {"state": "normal", "message": "ok"}}}


def test_public_copy_drops_events_and_internal_fields_and_scrubs_the_rest():
    body = share.sanitize(summary(), {"text": "Likely the line.", "model": "m", "generated": "g"})
    blob = json.dumps(body)
    assert "Johns-iPhone" not in blob and "HomeNet" not in blob                    # nearby-event evidence never goes out
    assert "Smith house" not in blob and NET not in blob and "network_label" not in body and "flags" not in blob
    assert not re.search(r"\d+\.\d+\.\d+\.\d+", blob) and "login" not in blob      # modem setup text replaced
    assert body["troubleshoot"]["modem"]["message"].startswith("Modem signal levels are not being recorded")
    assert "weather" not in body["troubleshoot"]                                   # a failed part is omitted, not shown as an error
    assert body["ai"]["analysis"]["text"] == "Likely the line." and body["ai"]["configured"] is False


def test_owner_only_tips_are_not_sent_to_viewers():
    s = summary()
    s["causes"][0]["try"] = ["Ask the provider to check your line.", "In netmon.conf, set PING_TARGET to 1.1.1.1", "Use the Incidents page to log a ticket"]
    assert share.sanitize(s)["causes"][0]["try"] == ["Ask the provider to check your line."]


def test_unknown_fields_added_later_do_not_leak():
    s = summary()
    s["day_list"][0]["outages"][0]["router_mac"] = "aa:bb:cc:dd:ee:ff"
    s["secret_new_field"] = "hunter2"
    assert "hunter2" not in json.dumps(share.sanitize(s)) and "aa:bb" not in json.dumps(share.sanitize(s))


def test_a_link_limited_to_some_sections_never_receives_the_others():
    l = mk(sections=["bursts", "pack"])
    body = share.sanitize(summary(), {"text": "AI text", "model": "m"}, l)
    assert body["episodes"] and body["troubleshoot"]["provider_pack"] == "REPORT"
    assert body["day_list"] == [] and body["causes"] == [] and body["ai"]["analysis"] is None
    assert "compare" not in body["troubleshoot"] and "modem" not in body["troubleshoot"] and "baseline" not in body["troubleshoot"]
    assert "AI text" not in json.dumps(body) and "Johns" not in json.dumps(body)


def test_the_welcome_note_and_name_travel_with_the_link():
    l = mk("Walt", welcome="Hi Walt, here is the line history")
    assert share.sanitize(summary(), None, l)["share"]["welcome"] == "Hi Walt, here is the line history"


# ---- the public server
@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(share_server.outage_summary, "build", lambda days, net: {**summary(), "days": days})
    monkeypatch.setattr(share_server.outage_summary, "cached_analysis", lambda s: None)
    sent = []
    monkeypatch.setattr(share_server, "_notify_first_open", lambda link: sent.append(link["name"]))
    c = share_server.app.test_client()
    c.sent = sent
    return c


def test_page_and_data_need_a_valid_link_and_no_password(client):
    l = mk()
    page = client.get(f"/s/{l['token']}/")
    assert page.status_code == 200 and b"SHARE_MODE = true" in page.data and b"for Walt" in page.data
    assert b"config.js" not in page.data and b"manifest" not in page.data and b"pwa.js" not in page.data
    d = client.get(f"/s/{l['token']}/data?days=7")
    assert d.status_code == 200 and d.json["count"] == 1 and d.json["share"]["max_days"] == 30
    assert client.get("/healthz").data == b"ok"
    for bad in ("/s/wrongwrongwrongwrongwrongwrong", "/", "/outage-summary", "/report/status", "/s", f"/s/{l['token']}/other", "/settings"):
        assert client.get(bad).status_code == 404, bad


def test_both_the_prefixed_and_unprefixed_paths_work_because_funnel_may_strip_the_prefix(client):
    l = mk()
    assert client.get(f"/s/{l['token']}/data").status_code == 200
    assert client.get(f"{share.PATH}/s/{l['token']}/data").status_code == 200
    assert client.get(f"{share.PATH}/healthz").status_code == 200


def test_nothing_can_be_changed_through_the_public_server(client):
    l = mk()
    for method in ("post", "put", "delete", "patch"):
        assert getattr(client, method)(f"/s/{l['token']}/data").status_code == 404


def test_expired_says_so_but_wrong_and_revoked_look_the_same(client):
    l = mk(expires_days=1, now=time.time() - 3 * DAY)
    r = client.get(f"/s/{l['token']}/")
    assert r.status_code == 410 and b"expired" in r.data and l["token"].encode() not in r.data
    r2 = mk("r")
    share.revoke_link(r2["id"])
    a, b = client.get(f"/s/{r2['token']}/data"), client.get("/s/doesnotexistdoesnotexist12/data")
    assert a.status_code == b.status_code == 404 and a.data == b.data


def test_days_are_limited_by_the_link(client):
    l = mk(max_days=7)
    assert client.get(f"/s/{l['token']}/data?days=30").json["days"] == 7
    assert client.get(f"/s/{l['token']}/data?days=abc").json["days"] == 7
    l30 = mk("b", max_days=30)
    assert client.get(f"/s/{l30['token']}/data?days=14").json["days"] == 14


def test_security_headers_on_every_response(client):
    l = mk()
    for path in (f"/s/{l['token']}/", f"/s/{l['token']}/data", "/nope"):
        h = client.get(path).headers
        assert h["Cache-Control"] == "no-store" and "noindex" in h["X-Robots-Tag"] and h["Referrer-Policy"] == "no-referrer"
        assert "default-src 'none'" in h["Content-Security-Policy"] and "frame-ancestors 'none'" in h["Content-Security-Policy"]


def test_first_open_counts_a_visit_and_pushes_once(client):
    l = mk("Walt")
    client.get(f"/s/{l['token']}/")
    client.get(f"/s/{l['token']}/")
    assert client.sent == ["Walt"] and share.summary()[0]["visits"] == 2           # pushed on the first open only
    client.get(f"/s/{l['token']}/data")
    assert share.summary()[0]["visits"] == 2                                       # data fetches are not visits
    q = mk("Quiet", notify_open=False)
    client.get(f"/s/{q['token']}/")
    assert client.sent == ["Walt"]                                                  # this link asked for no push


def test_link_preview_crawlers_get_a_card_and_are_not_counted_or_announced(client):
    l = mk("Walt", welcome="Hi Walt")
    r = client.get(f"/s/{l['token']}/", headers={"User-Agent": "Mozilla/5.0 (Macintosh) iMessage LinkPresentation WhatsApp/2"})
    assert r.status_code == 200 and b"og:title" in r.data and b"for Walt" in r.data and b"SHARE_MODE" not in r.data
    assert client.sent == [] and share.summary()[0]["visits"] == 0


def test_every_request_is_logged_and_the_log_never_holds_the_token(client):
    l = mk("Walt")
    client.get(f"/s/{l['token']}/")
    client.get("/s/guessguessguessguessguess/")
    raw = open(share.ACCESS_FILE).read()
    assert l["token"] not in raw and "guessguess" not in raw
    a = share.access_summary()
    assert a["failed_24h"] == 1 and any(r["what"] == "page" and r["name"] == "Walt" for r in a["recent"])


def test_guessing_links_locks_that_client_out_but_not_others(client):
    hdr = {"X-Forwarded-For": "1.2.3.4"}
    codes = [client.get(f"/s/guess{i:030d}/", headers=hdr).status_code for i in range(share_server.BAD_LIMIT + 3)]
    assert codes[0] == 404 and codes[-1] == 429
    l = mk()
    assert client.get(f"/s/{l['token']}/", headers=hdr).status_code == 429        # the blocked client stays blocked...
    assert client.get(f"/s/{l['token']}/", headers={"X-Forwarded-For": "5.6.7.8"}).status_code == 200   # ...others are unaffected


def test_a_forged_forwarded_for_cannot_dodge_the_limit(client):
    """Tailscale appends the real address LAST; a client can only forge what comes before it."""
    for i in range(share_server.BAD_LIMIT):
        client.get(f"/s/guess{i:030d}/", headers={"X-Forwarded-For": f"9.9.9.{i}, 7.7.7.7"})
    assert client.get("/s/guessguessguessguessguessguess/", headers={"X-Forwarded-For": "1.1.1.1, 7.7.7.7"}).status_code == 429


def test_the_built_data_is_cached_so_viewers_cannot_hammer_the_database(client, monkeypatch):
    calls = []
    monkeypatch.setattr(share_server.outage_summary, "build", lambda d, n: calls.append(d) or summary())
    l = mk()
    for _ in range(5):
        client.get(f"/s/{l['token']}/data?days=7")
    assert calls == [7]


def test_a_refused_payload_returns_a_generic_error_not_the_reason(client, monkeypatch):
    monkeypatch.setattr(share_server.share, "sanitize", lambda *a, **k: (_ for _ in ()).throw(share.ShareError("contained 10.0.0.1")))
    l = mk()
    r = client.get(f"/s/{l['token']}/data")
    assert r.status_code == 503 and "10.0.0.1" not in r.get_data(as_text=True)


def test_public_server_binds_to_localhost_only():
    src = open(share_server.__file__).read()
    assert 'run_simple("127.0.0.1"' in src and "0.0.0.0" not in src


# ---- charts and the PDF report
import xml.etree.ElementTree as ET

import outage_charts
import outage_pdf


def chart_specs():
    pts = [(1000 + i * 300, 10.0 + (i % 7)) for i in range(40)] + [None] + [(1000 + 60 * 300 + i * 300, 12.0) for i in range(10)]
    return [{"id": "latency", "title": "Latency, with outages marked", "note": "n", "kind": "line", "unit": " ms", "x0": 1000, "x1": 1000 + 70 * 300,
             "points": pts, "marks": [1500, 2400], "xticks": [(1000, "a & b"), (9000, "<c>")]},
            {"id": "per_day", "title": "Outages per day", "note": "n", "kind": "bars", "unit": "", "bars": [("Nov 13", 2), ("Nov 14", 4), ("Nov 15", 0)]}]


def test_svg_is_well_formed_self_contained_and_escapes_labels():
    for s in chart_specs():
        svg = outage_charts.to_svg(s)
        root = ET.fromstring(svg)                                                    # parses: no broken markup
        assert root.tag == "svg" and root.get("role") == "img" and root.get("aria-label")
        assert "<script" not in svg and "http" not in svg and "href" not in svg      # no scripts, no external references
    assert "a &amp; b" in outage_charts.to_svg(chart_specs()[0]) and "<c>" not in outage_charts.to_svg(chart_specs()[0])


def test_a_gap_in_the_data_breaks_the_line_instead_of_bridging_it():
    svg = outage_charts.to_svg(chart_specs()[0])
    assert svg.count("<polyline") == 2 and svg.count('class="ch-mark"') == 2


def test_a_chart_with_no_data_is_left_out_and_axes_start_at_the_first_reading(monkeypatch):
    monkeypatch.setattr(outage_charts, "_series", lambda *a: {})
    assert outage_charts.specs(7, [], [], NET, now=1e6) == []
    monkeypatch.setattr(outage_charts, "_series", lambda m, a, b, bucket, net: {int(b - 3600 + i * 300): 10.0 + i for i in range(12)})
    c = outage_charts.specs(7, [], [], NET, now=1e6)[0]
    assert c["x0"] > 1e6 - 7 * 86400 and c["x0"] < 1e6 - 3000                         # not 7 empty days to the left


def test_the_same_spec_draws_as_a_pdf_vector_drawing():
    import pdfutil
    from reportlab.graphics.shapes import Drawing
    kit = pdfutil.Kit()
    assert all(isinstance(outage_charts.to_drawing(s, kit), Drawing) for s in chart_specs())


def pdf_text(payload, specs=None):
    return outage_pdf.build(payload, specs, compress=False)


def test_pdf_is_built_from_the_cleaned_payload_and_respects_sections():
    s = {**summary(), "charts": chart_specs()}
    full = share.sanitize(s, {"text": "AI says line.", "model": "m"}, None)
    raw = pdf_text(full, s["charts"])
    assert raw.startswith(b"%PDF") and b"Internet outage report" in raw and b"Likely causes" in raw and b"AI says line." in raw and b"Evidence for the provider" in raw
    limited = mk("L", sections=["bursts"])
    p = share.sanitize(s, {"text": "AI says line.", "model": "m"}, limited)
    raw = pdf_text(p, None)
    assert b"Burst periods" in raw and b"Likely causes" not in raw and b"AI says line." not in raw and b"Evidence for the provider" not in raw
    assert b"Johns-iPhone" not in raw and b"Smith house" not in raw and b"192.168" not in raw


def test_charts_are_a_section_a_link_can_leave_out():
    s = {**summary(), "charts": chart_specs()}
    assert len(share.sanitize(s)["charts"]) == 2
    assert share.sanitize(s, None, mk("NoCharts", sections=["bursts"]))["charts"] == []
    assert share.sanitize(s, None, mk("Charts", sections=["charts"]))["charts"] and "svg" in share.sanitize(s, None, mk("C2", sections=["charts"]))["charts"][0]


def test_the_pdf_route_serves_a_pdf_only_for_a_valid_link_and_logs_it(client, monkeypatch):
    monkeypatch.setattr(share_server.outage_summary, "build", lambda days, net: {**summary(), "days": days, "charts": chart_specs()})
    l = mk("Walt")
    r = client.get(f"/s/{l['token']}/report.pdf?days=7")
    assert r.status_code == 200 and r.mimetype == "application/pdf" and r.data.startswith(b"%PDF")
    assert "attachment" in r.headers["Content-Disposition"] and "7d" in r.headers["Content-Disposition"]
    assert client.get("/s/wrongwrongwrongwrongwrongwrong/report.pdf").status_code == 404
    assert any(x["what"] == "pdf" for x in share.access_summary()["recent"])


def test_refresh_takes_a_new_snapshot_but_not_more_than_once_a_minute(client, monkeypatch):
    calls = []
    monkeypatch.setattr(share_server.outage_summary, "build", lambda d, n: calls.append(d) or summary())
    l = mk()
    client.get(f"/s/{l['token']}/data?days=7")
    client.get(f"/s/{l['token']}/data?days=7&fresh=1")                              # snapshot is seconds old: served from cache
    assert calls == [7]
    key = (NET, 7)
    t, sm, ai = share_server._cache[key]
    share_server._cache[key] = (t - 120, sm, ai)                                    # now two minutes old
    client.get(f"/s/{l['token']}/data?days=7&fresh=1")
    assert calls == [7, 7]


# ---- the live status
import share_live


def fake_database(monkeypatch, up=1, age=30, series=True, now=2_000_000):
    monkeypatch.setattr(share_live, "_latest", lambda m, net, extra="": (now - (600 if extra else age), 12.34 if m == "ping_latency_ms" else 1 if extra else up))
    last = (now // 900) * 900
    monkeypatch.setattr(share_live.outage_summary, "_series",
                        lambda m, agg, a, b, bucket, net: {last - i * bucket: (0 if m == "network_up" and i == 1 else 1) for i in range(5)} if series else {})
    monkeypatch.setattr(share_live.outage_summary, "load_outages", lambda days, net, now=None: [{"_start": now - 90000, "_end": now - 86300}, {"_start": now - 500, "_end": now - 440}])
    monkeypatch.setattr(share_live.outage_diag, "current", lambda: {"label": "Provider connection", "summary": "Router 192.168.1.1 answered."})
    monkeypatch.setattr(share_live, "get_network_id", lambda: NET)
    return now


def test_live_status_says_up_with_the_last_day(monkeypatch):
    now = fake_database(monkeypatch)
    d = share_live.build(NET, now)
    assert d["up"] is True and d["latency_ms"] == 12.3 and d["outages_24h"] == 2 and d["down_seconds_24h"] == 160    # only the part inside the day
    assert len(d["strip"]) == 96 and d["strip"][-2] == "down" and d["strip"][-1] == "up" and d["strip"][0] == "none"
    assert d["charts"] and "<svg" in d["charts"][0]["svg"] and NET not in json.dumps(d)


def test_live_status_when_down_gives_the_cause_label_but_never_the_diagnosis_text(monkeypatch):
    now = fake_database(monkeypatch, up=0)
    d = share_live.build(NET, now)
    assert d["up"] is False and d["cause"] == "Provider connection" and d["down_since"] == now - 600 and d["latency_ms"] is None
    assert "192.168" not in json.dumps(d)
    assert share_live.build("somewhere-else", now)["cause"] is None


def test_an_old_reading_is_never_shown_as_the_present_state(monkeypatch):
    now = fake_database(monkeypatch, age=3600, series=False)
    d = share_live.build(NET, now)
    assert d["up"] is None and d["latency_ms"] is None and d["last_reading"] == now - 3600 and d["charts"] == [] and set(d["strip"]) == {"none"}


def test_live_route_needs_a_valid_link_that_may_open_it(client, monkeypatch):
    built = []
    monkeypatch.setattr(share_server.share_live, "build", lambda net: built.append(net) or {"up": True})
    l, limited = mk(), mk("L", sections=["bursts"])
    assert client.get(f"/s/{limited['token']}/live").status_code == 404 and not built
    assert client.get(f"/s/{l['token']}/live").json == {"up": True}
    assert client.get(f"{share.PATH}/s/{l['token']}/live").status_code == 200 and built == [NET]          # cached for a minute
    assert share.summary()[1]["visits"] == 0 and share.summary()[0]["visits"] == 0
    assert client.get("/s/wrongwrongwrongwrongwrongwrong/live").status_code == 404
    assert client.post(f"/s/{l['token']}/live").status_code == 404
    share.revoke_link(l["id"])
    assert client.get(f"/s/{l['token']}/live").status_code == 404


def test_live_route_gives_a_plain_error_when_it_cannot_be_built(client, monkeypatch):
    def boom(net):
        raise RuntimeError("database at 10.0.0.1 refused")
    monkeypatch.setattr(share_server.share_live, "build", boom)
    r = client.get(f"/s/{mk()['token']}/live")
    assert r.status_code == 503 and "10.0.0.1" not in r.get_data(as_text=True)


# ---- drops, speeds and graphs: only for links the owner chose
def test_the_graphs_page_is_closed_unless_switched_on_for_that_link(monkeypatch):
    import share_more
    monkeypatch.setattr(share_more, "build", lambda net, days: {"days": days, "drops": {}, "graphs": {}})
    share_server._more_cache.clear()
    c = share_server.app.test_client()
    off, on = mk("Off"), mk("On", graphs=True, max_days=7)
    old = {k: v for k, v in off.items() if k != "graphs"}                            # links made before this have no such field
    assert not old.get("graphs") and not off["graphs"]
    for path in ("more", "more/data"):
        assert c.get(f"/s/{off['token']}/{path}").status_code == 404
        assert c.get(f"/s/wrong{'x' * 40}/{path}").status_code == 404
        assert c.post(f"/s/{on['token']}/{path}").status_code == 404
    assert b"moreLink" not in c.get(f"/s/{off['token']}/").data and b"moreLink" in c.get(f"/s/{on['token']}/").data
    assert c.get(f"/s/{on['token']}/more").status_code == 200
    body = c.get(f"/s/{on['token']}/more/data?days=30").get_json()
    assert body["days"] == 7 and body["choices"] == [3, 7]                           # never more history than the link allows
    share.set_graphs(on["id"], False)
    assert c.get(f"/s/{on['token']}/more").status_code == 404


def test_the_graphs_data_holds_only_the_listed_fields(monkeypatch):
    import blipmon
    import share_more
    now = 1_800_000_000
    monkeypatch.setattr(blipmon, "load_blips", lambda nid, since: [
        {"t": now - 100, "seconds": 90, "target": "internet", "where": "isp", "network_id": NET, "secret": "192.168.1.5", "seconds_estimated": True},
        {"t": now - 50, "seconds": 5, "target": "gateway", "where": "gateway", "network_id": NET}])
    asked = []
    d = share_more.build(NET, 7, query=lambda q: asked.append(q) or [[now - 60, 12.345], [now, None]], now=now)
    assert d["drops"]["count"] == 1 and d["drops"]["estimated"] == 1
    assert set(d["drops"]["longest"][0]) == {"t", "seconds", "where", "estimated"} and "192.168" not in json.dumps(d) and NET not in json.dumps(d)
    assert set(d["graphs"]) == {"download", "upload", "latency", "loss", "jitter"} and d["graphs"]["download"] in ([[now - 60, 12.35]], [[now - 60, 12.34]])
    assert all(q.startswith("SELECT mean(value)") for q in asked)


def test_only_the_owner_can_switch_graphs_on():
    import monitor_api
    l = mk("Walt")
    assert monitor_api.app.test_client().post(f"/outage-summary/shares/{l['id']}/graphs", json={"on": True}).status_code == 401
    assert share_server.app.test_client().post(f"/outage-summary/shares/{l['id']}/graphs", json={"on": True}).status_code == 404
    assert not share.find_link(l["token"])["graphs"]


def test_hour_views_query_only_that_far_back():
    import share_more
    now = 1_800_000_000
    asked = []
    d = share_more.build(NET, 7, query=lambda q: asked.append(q) or [], now=now, hours=3)
    assert d["hours"] == 3 and d["from"] == now - 3 * 3600 and d["step_s"] == 60
    assert all(f"time >= {now - 3 * 3600}s" in q for q in asked)


def test_hour_chart_ticks_are_inside_the_window():
    import outage_charts
    now = 1_800_000_000
    for hours in (1, 3, 6, 12, 24):
        ticks = outage_charts._xticks(now - hours * 3600, now)
        assert 3 <= len(ticks) <= 13 and all(now - hours * 3600 <= t <= now for t, _ in ticks)


def test_a_range_with_outages_keeps_its_own_length(monkeypatch):
    import outage_summary as o
    now = 1_800_000_000
    one = {"_start": now - 600, "_end": now - 500, "start": o._iso(now - 600), "end": o._iso(now - 500), "seconds": 100, "cause": "provider"}
    monkeypatch.setattr(o, "load_outages", lambda days, net, at=None: [dict(one)])
    monkeypatch.setattr(o, "_metrics", lambda *a: {})
    monkeypatch.setattr(o.events_mod, "list_events", lambda *a, **k: [])
    monkeypatch.setattr(o.outage_insights, "data_start", lambda net: None)
    monkeypatch.setattr(o.outage_insights, "collect", lambda *a: {})
    monkeypatch.setattr(o.outage_charts, "specs", lambda *a: [])
    assert "hours" not in o.build(7, NET, now=now)
    short = o.build(7, NET, now=now, hours=6)
    assert short["hours"] == 6 and sum(short["day_list"][0]["by_hour"]) == 1
