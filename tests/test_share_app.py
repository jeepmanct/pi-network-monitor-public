"""The full read-only view a shared link may open (share_app.py, served by share_server.py)."""
import re

import pytest

import share
import share_app
import share_server

NET = "net-abc123"


class FakeAnswer:
    def __init__(self, body, code=200):
        self.content, self.status_code = body, code


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(share, "FILE", str(tmp_path / "shares.json"))
    monkeypatch.setattr(share, "VISITS_FILE", str(tmp_path / "visits.json"))
    monkeypatch.setattr(share, "ACCESS_FILE", str(tmp_path / "access.jsonl"))
    share_server._hits.clear()


@pytest.fixture
def client(monkeypatch):
    calls = []

    def fake_get(url, headers=None, **kw):
        calls.append((url, headers))
        return FakeAnswer(b'{"devices": [{"name": "Lamp", "ip": "192.168.1.9"}], "smtp_password": "hunter2", '
                          b'"provider": {"account": "12345", "name": "GammaNet"}, "to": "me@example.com", "password_set": true}')
    monkeypatch.setattr(share_server.requests, "get", fake_get)
    c = share_server.app.test_client()
    c.calls = calls
    return c


def full_link(on=True):
    l = share.add_link(NET, "Walt")
    if on:
        share.set_full(l["id"], True)
    return l


def test_off_by_default_and_every_part_is_404_until_the_owner_switches_it_on(client):
    l = full_link(on=False)
    for path in ("app/", "app/index.html", "app/config.js", "app/nav.js", "app/api/devices", "app/api/auth/status"):
        assert client.get(f"/s/{l['token']}/{path}").status_code == 404, path
    assert client.calls == []
    assert "full" in share.summary()[0] and share.summary()[0]["full"] is False


def test_wrong_and_expired_links_behave_as_everywhere_else(client):
    assert client.get("/s/wrongwrongwrongwrongwrongwrong/app/index.html").status_code == 404
    l = full_link()
    share._update(l["id"], lambda x: x.update(expires=1))
    assert client.get(f"/s/{l['token']}/app/index.html").status_code == 410
    assert client.get(f"/s/{l['token']}/app/api/devices").status_code == 410


def test_only_listed_pages_and_assets_are_served(client):
    l = full_link()
    for name in share_app.PAGES:
        r = client.get(f"/s/{l['token']}/app/{name}")
        assert r.status_code == 200 and b"NETMON_READONLY" in r.data and b'<script src="auth.js">' not in r.data, name
    for name in ("settings.html", "sharing.html", "selfimprove.html", "call.html", "case_file.html", "report.html", "widget.html",
                 "sw.js", "auth.js", "manifest.webmanifest", "../netmon.conf", "vendor/../settings.html"):
        assert client.get(f"/s/{l['token']}/app/{name}").status_code == 404, name
    assert client.get(f"/s/{l['token']}/app/nav.js").status_code == 200
    assert "apiPort" in client.get(f"/s/{l['token']}/app/config.js").get_data(as_text=True)
    assert client.get(f"/s/{l['token']}/app/").headers["Location"] == "index.html"


def test_read_routes_are_passed_on_from_this_machine_with_nothing_from_the_browser(client):
    l = full_link()
    r = client.get(f"/s/{l['token']}/app/api/devices?days=7&evil=1", headers={"Authorization": "Basic eDp5", "Cookie": "a=b"})
    assert r.status_code == 200
    url, headers = client.calls[-1]
    assert url == "http://127.0.0.1:5050/devices?days=7" and headers == {"Accept": "application/json"}


def test_answers_are_scrubbed_of_secrets_and_email_addresses(client):
    l = full_link()
    d = client.get(f"/s/{l['token']}/app/api/devices").json
    assert d["smtp_password"] is None and d["provider"]["account"] is None and d["to"] == "[email]"
    assert d["password_set"] is True                          # a yes/no says nothing
    assert d["devices"][0] == {"name": "Lamp", "ip": "192.168.1.9"}   # the owner chose "see everything"
    assert d["provider"]["name"] == "GammaNet"


def test_scrub_reaches_any_depth():
    x = share_app.scrub({"a": [{"b": {"api_key": "k", "Token": "t", "session_id": "s", "username": "u", "user": "u", "smtp_host": "h",
                                      "keep": "x@example.com said hi", "key": "download"}}]})
    assert x == {"a": [{"b": {"api_key": None, "Token": None, "session_id": None, "username": None, "user": None, "smtp_host": None,
                              "keep": "[email] said hi", "key": "download"}}]}


def test_actions_are_refused_whatever_the_page_does(client):
    l = full_link()
    base = f"/s/{l['token']}/app/api"
    for route in ("run/speedtest", "reboot", "devices/scan", "alerts/test", "mail/settings", "settings/intervals", "recovery",
                  "outage-summary/shares", "outage-summary/report.pdf", "report/evidence.pdf", "report/outages.csv", "case-file",
                  "incidents/abc/case.pdf", "incidents/abc/case.json", "router-log/outside/draft", "router-wifi/networks",
                  "selfimprove/status", "callmode/x", "talking-points", "devices/../reboot", "nothing"):
        assert client.get(f"{base}/{route}").status_code == 404, route
    for method in ("post", "put", "patch", "delete"):
        for route in ("devices", "alerts", "incidents", "run/speedtest", "outage-summary/ai"):
            assert getattr(client, method)(f"{base}/{route}").status_code == 404, (method, route)
    assert client.calls == []


def test_a_password_prompt_never_appears_and_non_json_is_not_passed_on(client, monkeypatch):
    l = full_link()
    assert client.get(f"/s/{l['token']}/app/api/auth/status").json["required"] is False
    monkeypatch.setattr(share_server.requests, "get", lambda *a, **k: FakeAnswer(b"Authentication required", 401))
    assert client.get(f"/s/{l['token']}/app/api/devices").status_code == 403
    monkeypatch.setattr(share_server.requests, "get", lambda *a, **k: FakeAnswer(b"<html>"))
    assert client.get(f"/s/{l['token']}/app/api/devices").status_code == 404


def test_the_summary_page_links_to_the_full_view_only_when_it_is_on(client, monkeypatch):
    monkeypatch.setattr(share_server.outage_summary, "build", lambda *a, **k: {})
    on, off = full_link(), full_link(on=False)
    assert b"appLink" in client.get(f"/s/{on['token']}/").data
    assert b"appLink" not in client.get(f"/s/{off['token']}/").data


def test_every_api_get_route_is_sorted_into_read_or_action():
    """A new route must be put in share_app.READ or share_app.ACTION: never passed on, or silently missing, by accident."""
    import monitor_api
    unsorted = []
    for rule in monitor_api.app.url_map.iter_rules():
        if "GET" not in rule.methods:
            continue
        sample = re.sub(r"<[^>]+>", "x1", rule.rule).lstrip("/")
        if (rule.rule in share_app.ACTION) == share_app.readable(sample):
            unsorted.append(rule.rule)
    assert unsorted == [], "sort these into share_app.READ or share_app.ACTION (exactly one): " + ", ".join(unsorted)


def test_pages_hide_controls_and_the_menu_lists_only_served_pages():
    text = share_app.page("<html><head><title>x</title></head><body></body></html>")
    assert text.index("NETMON_READONLY") < text.index("<title>")
    assert "#snoozeBtn" in share_app.READONLY_CSS and "'GET'" in share_app.READONLY_JS
    nav = (share_server.WEB_DIR / "nav.js").read_text()
    assert "NETMON_READONLY" in nav


class FakeRun:
    def __init__(self, out="20 packets transmitted, 20 received", code=0):
        self.stdout, self.returncode = out, code


def test_the_ping_test_is_the_one_thing_a_full_view_may_run(client, monkeypatch):
    ran = []
    monkeypatch.setattr(share_server.subprocess, "run", lambda args, **kw: ran.append(args) or FakeRun())
    off, l = full_link(on=False), full_link()
    assert client.post(f"/s/{off['token']}/app/api/run/ping").status_code == 404
    r = client.post(f"/s/{l['token']}/app/api/run/ping?target=evil.example", data=b"x")
    assert r.status_code == 200 and r.json["status"] == "success" and "20 received" in r.json["output"]
    assert ran == [["ping", "-c", "20", "-i", "0.2", "-W", "1", share_server.config.PING_TARGET]]       # fixed: nothing from the request
    assert client.get(f"/s/{l['token']}/app/api/run/ping").status_code == 404
    for route in ("run/speedtest", "run/traceroute"):
        assert client.post(f"/s/{l['token']}/app/api/{route}").status_code == 404
    assert client.calls == []


def test_the_ping_test_is_limited_per_link(client, monkeypatch):
    ran = []
    monkeypatch.setattr(share_server.subprocess, "run", lambda args, **kw: ran.append(args) or FakeRun())
    clock = [1000.0]
    monkeypatch.setattr(share_server.time, "time", lambda: clock[0])
    l = full_link()
    url = f"/s/{l['token']}/app/api/run/ping"
    assert client.post(url).json["status"] == "success"
    again = client.post(url).json
    assert again["status"] == "error" and "wait" in again["output"] and len(ran) == 1
    for _ in range(share_server.PING_HOUR - 1):
        clock[0] += share_server.PING_GAP + 1
        assert client.post(url).json["status"] == "success"
    clock[0] += share_server.PING_GAP + 1
    assert "wait" in client.post(url).json["output"] and len(ran) == share_server.PING_HOUR
    clock[0] += 3600
    assert client.post(url).json["status"] == "success"


def test_a_failed_ping_is_shown_as_an_error_not_a_crash(client, monkeypatch):
    monkeypatch.setattr(share_server.subprocess, "run", lambda args, **kw: FakeRun("100% packet loss", 1))
    l = full_link()
    r = client.post(f"/s/{l['token']}/app/api/run/ping")
    assert r.status_code == 200 and r.json["status"] == "error" and "100% packet loss" in r.json["output"]


def test_the_view_keeps_the_ping_button_and_hides_the_other_tests():
    assert "runTest('speedtest')" in share_app.READONLY_CSS and "runTest('traceroute')" in share_app.READONLY_CSS
    assert "#runBtn" not in share_app.READONLY_CSS and "#runMenu" not in share_app.READONLY_CSS
    assert "endsWith('/api/run/ping')" in share_app.READONLY_JS
