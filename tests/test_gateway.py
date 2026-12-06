"""The owner's sign-in: nothing gets through without it, guessing is locked out, and signed in means the whole app."""
import base64
import os

import pytest

import gateway

SECRET = base64.b32encode(b"12345678901234567890").decode()
PASSWORD = "correct horse battery"
OWN = {"Sec-Fetch-Site": "same-origin"}


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(gateway, "ACCOUNT", str(tmp_path / "account.json"))
    monkeypatch.setattr(gateway, "SESSIONS", str(tmp_path / "sessions.json"))
    monkeypatch.setattr(gateway, "_tell", lambda *a: None)
    gateway._failures.clear()


class Answer:
    status_code, content = 200, b'{"ok": true}'
    headers = {"Content-Type": "application/json", "Set-Cookie": "x=1"}


@pytest.fixture
def api(monkeypatch):
    calls = []
    monkeypatch.setattr(gateway.requests, "request", lambda method, url, **kw: calls.append((method, url, kw)) or Answer())
    return calls


def client():
    return gateway.app.test_client()


def code(offset=0):
    return gateway.totp(SECRET, int(gateway.time.time() // 30) + offset)


def signed_in():
    gateway.save_account(PASSWORD, SECRET)
    c = client()
    r = c.post("/login", data={"password": PASSWORD, "code": code()}, headers=OWN)
    assert r.status_code == 303
    cookie = r.headers["Set-Cookie"]
    assert all(flag in cookie for flag in ("Secure", "HttpOnly", "SameSite=Strict", "Path=/netmon-app"))
    c.set_cookie(gateway.COOKIE, cookie.split("=", 1)[1].split(";")[0])
    return c


def test_codes_match_the_published_standard():
    assert gateway.totp(SECRET, 59 // 30) == "287082" and gateway.totp(SECRET, 1111111109 // 30) == "081804"


def test_nothing_is_served_before_setup(api):
    c = client()
    assert c.get("/login").status_code == 503 and c.get("/api/reboot", headers=OWN).status_code == 403 and not api


@pytest.mark.parametrize("path", ["/", "/index.html", "/netmon-app/index.html", "/config.js", "/nav.js", "/api/report/status", "/api/reboot",
                                  "/api/devices", "/netmon-app/api/shutdown", "/../netmon.conf"])
def test_nothing_gets_through_without_signing_in(api, path):
    gateway.save_account(PASSWORD, SECRET)
    c = client()
    c.set_cookie(gateway.COOKIE, "made-up")
    r = c.get(path, headers=OWN)
    assert r.status_code in (303, 403, 404) and not api and b"window.NETMON" not in r.data
    for method in ("post", "put", "delete"):
        assert getattr(c, method)("/api/recovery/cycle", headers=OWN).status_code == 403 and not api


def test_both_the_password_and_a_fresh_code_are_needed_and_a_code_works_once():
    gateway.save_account(PASSWORD, SECRET)
    good = code()
    assert not gateway.sign_in("wrong password!", good, "a")
    assert not gateway.sign_in(PASSWORD, "000000" if good != "000000" else "111111", "b")
    assert gateway.sign_in(PASSWORD, good, "c")
    assert not gateway.sign_in(PASSWORD, good, "d")


def test_guessing_locks_out_one_caller_then_everyone():
    gateway.save_account(PASSWORD, SECRET)
    for _ in range(gateway.CLIENT_LIMIT):
        gateway.sign_in("no", "1", "guesser")
    assert not gateway.sign_in(PASSWORD, code(), "guesser")
    assert gateway.sign_in(PASSWORD, code(), "owner")
    for i in range(gateway.ALL_LIMIT):
        gateway.sign_in("no", "1", f"other{i}")
    assert not gateway.sign_in(PASSWORD, code(1), "owner-again")


def test_signed_in_reaches_the_whole_app_and_the_api_sees_a_local_caller(api):
    c = signed_in()
    page = c.get("/index.html")
    assert page.status_code == 200 and b"Sign out" in page.data
    assert b"10000/netmon-app/api" in c.get("/config.js").data and c.get("/sw.js").status_code == 404
    r = c.post("/netmon-app/api/devices/aa:bb?x=1", data=b"{}", headers={**OWN, "Content-Type": "application/json", "Tailscale-Funnel-Request": "1"})
    method, url, kw = api[-1]
    assert r.json == {"ok": True} and "Set-Cookie" not in r.headers
    assert method == "POST" and url.endswith("/devices/aa:bb?x=1") and url.startswith("http://127.0.0.1:")
    assert set(kw["headers"]) <= {"Content-Type", "Accept", "Authorization"}


@pytest.mark.parametrize("headers", [{"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"}, {}, {"Origin": "https://elsewhere.example"}])
def test_another_site_cannot_drive_a_signed_in_browser(api, headers):
    c = signed_in()
    assert c.get("/api/reboot", headers=headers).status_code == 403 and not api


def test_sessions_end_by_signing_out_idling_age_or_a_new_password():
    gateway.save_account(PASSWORD, SECRET)
    t = gateway.new_session(now=1000)
    assert gateway.session_ok(t, now=1100)
    assert not gateway.session_ok(t, now=1100 + gateway.IDLE_S + 1)
    t = gateway.new_session(now=1000)
    gateway.end_session(t)
    assert not gateway.session_ok(t)
    t = gateway.new_session()
    gateway.save_account(PASSWORD + "!", SECRET)
    assert not gateway.session_ok(t)


def test_the_files_are_private_and_hold_no_password_or_token():
    gateway.save_account(PASSWORD, SECRET)
    t = gateway.new_session()
    for path, secret in ((gateway.ACCOUNT, PASSWORD), (gateway.SESSIONS, t)):
        assert oct(os.stat(path).st_mode & 0o777) == "0o600" and secret not in open(path).read()


def test_a_short_password_is_refused_and_the_server_binds_to_localhost_only():
    with pytest.raises(ValueError):
        gateway.save_account("short", SECRET)
    src = open(gateway.__file__).read()
    assert 'run_simple("127.0.0.1"' in src and "0.0.0.0" not in src
