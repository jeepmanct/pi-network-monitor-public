"""Who must log in to the control-panel API: Tailscale and local requests don't, LAN requests do, and the safety checks around that."""
import pytest

import apiauth
import monitor_api

LAN, TAILNET, LOOPBACK = "192.168.88.20", "100.64.0.110", "127.0.0.1"
TS_HOST = "pi.example-tailnet.ts.net:8443"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(monitor_api, "_load_credentials", lambda: (None, None))     # nobody can log in: only the trust rule can let a request through
    monkeypatch.setattr(apiauth.config, "get", lambda k, d=None: d)
    return monitor_api.app.test_client()


def get(client, path="/outage-summary/shares", ip=TAILNET, host=TS_HOST, **headers):
    return client.get(path, headers={"Host": host, **headers}, environ_overrides={"REMOTE_ADDR": ip})


def test_tailscale_and_local_requests_need_no_login(client):
    assert get(client, ip=TAILNET).status_code == 200
    assert get(client, ip=LOOPBACK).status_code == 200            # how `tailscale serve` delivers a request
    assert get(client, ip="fd7a:115c:a1e0::1").status_code == 200


def test_lan_requests_still_need_the_login(client):
    assert get(client, ip=LAN, host="192.168.88.188:5050").status_code == 401
    assert get(client, ip="8.8.4.4", host="192.168.88.188:5050").status_code == 401


def test_always_mode_makes_everyone_log_in(client, monkeypatch):
    monkeypatch.setattr(apiauth.config, "get", lambda k, d=None: "always" if k == "AUTH_MODE" else d)
    assert get(client, ip=TAILNET).status_code == 401 and get(client, ip=LOOPBACK).status_code == 401


def test_funnel_traffic_is_never_trusted_even_though_it_arrives_from_loopback(client):
    assert get(client, ip=LOOPBACK, **{"Tailscale-Funnel-Request": "?1"}).status_code == 401


def test_an_unknown_host_name_is_not_trusted_so_dns_rebinding_fails(client):
    assert get(client, ip=TAILNET, host="evil.example.com:5050").status_code == 401
    assert get(client, ip=TAILNET, host="100.64.0.120:5050").status_code == 200         # an IP address is fine
    assert get(client, ip=TAILNET, host="localhost:5050").status_code == 200


def test_extra_host_names_can_be_allowed_in_config(client, monkeypatch):
    monkeypatch.setattr(apiauth.config, "get", lambda k, d=None: "netmon.home" if k == "API_ALLOWED_HOSTS" else d)
    assert get(client, ip=TAILNET, host="netmon.home:5050").status_code == 200


def test_a_page_on_another_site_cannot_drive_the_api_through_your_browser(client):
    assert get(client, **{"Sec-Fetch-Site": "cross-site"}).status_code == 401
    assert get(client, **{"Origin": "https://evil.example.com"}).status_code == 401
    assert get(client, **{"Sec-Fetch-Site": "same-site", "Origin": "http://pi.example-tailnet.ts.net:8080"}).status_code == 200


def test_state_changing_calls_follow_the_same_rule(client):
    r = client.post("/outage-summary/shares", json={"name": "x"}, headers={"Host": TS_HOST, "Origin": "https://evil.example.com"},
                    environ_overrides={"REMOTE_ADDR": TAILNET})
    assert r.status_code == 403                                   # refused before the login is even considered


def test_cors_allows_only_the_same_host_not_every_website(client):
    ok = get(client, "/auth/status", Origin="http://pi.example-tailnet.ts.net:8080")
    assert ok.headers["Access-Control-Allow-Origin"] == "http://pi.example-tailnet.ts.net:8080"
    bad = get(client, "/auth/status", Origin="https://evil.example.com")
    assert "Access-Control-Allow-Origin" not in bad.headers
    pre = client.options("/outage-summary/shares", headers={"Host": TS_HOST, "Origin": "https://evil.example.com", "Access-Control-Request-Method": "POST"},
                         environ_overrides={"REMOTE_ADDR": TAILNET})
    assert "Access-Control-Allow-Origin" not in pre.headers


def test_the_status_endpoint_tells_pages_whether_to_prompt(client):
    assert get(client, "/auth/status", ip=TAILNET).json == {"required": False, "mode": "tailnet"}
    assert get(client, "/auth/status", ip=LAN, host="192.168.88.188:5050").json["required"] is True


def test_pages_include_the_shim_but_shared_pages_do_not():
    import share_server
    from pathlib import Path
    web = Path(monitor_api.__file__).resolve().parent.parent / "web"
    for name in ("call.html", "alerts.html", "devices.html", "diagnostics.html", "incidents.html", "insights.html", "locations.html", "timeline.html", "health.html", "selfimprove.html", "outage_summary.html", "sharing.html", "settings.html", "report.html", "outside_logins.html"):
        assert 'src="auth.js"' in (web / name).read_text(), name
    assert b"auth.js" not in share_server._page({"name": "Walt"}).encode()


@pytest.mark.parametrize("action", ["speedtest", "ping", "traceroute"])
def test_run_buttons_need_the_login_on_the_lan(client, monkeypatch, action):
    ran = []
    monkeypatch.setattr(monitor_api, "run_command", lambda c: ran.append(c) or "ok")
    post = lambda ip, host=TS_HOST: client.post(f"/run/{action}", headers={"Host": host}, environ_overrides={"REMOTE_ADDR": ip})
    assert post(LAN, "192.168.88.188:5050").status_code == 401
    assert not ran                                                # nothing ran for an anonymous LAN caller
    assert post(TAILNET).status_code == 200 and len(ran) == 1
    assert get(client, f"/run/{action}", ip=TAILNET).status_code == 405 and len(ran) == 1
