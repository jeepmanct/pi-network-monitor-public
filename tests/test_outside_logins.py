"""The Outside Logins page: what it lists, when it offers a report, and that nothing is sent without the owner reading
that exact email and confirming. Made-up addresses, a fake registry and a fake sender: no real lookup or email."""
import pytest

import abuse_report
import mailer
import monitor_api
import share_server
from test_abuse_report import HOME, NOW, OUTSIDE, OUTSIDE2, _ns, attempts, log, rdap, sent  # noqa: F401  (fixtures)

CONTACT = "abuse@example-net.test"


@pytest.fixture
def ready(log, monkeypatch):                                       # noqa: F811
    mailer.save_config({"smtp_host": "smtp.example.test", "from_address": "owner@example.test", "to_address": "owner@example.test"})
    monkeypatch.setattr(abuse_report, "requests", _ns(get=rdap({OUTSIDE: CONTACT, OUTSIDE2: CONTACT})))
    return log


def looked_up(log, n=6, ip=OUTSIDE, **kw):                      # noqa: F811
    attempts(log, ip, n, NOW, gap=60, **kw)
    abuse_report.look_up(ip, 30, now=NOW)


def row(ip=OUTSIDE):
    return next(r for r in abuse_report.overview(7, now=NOW)["rows"] if r["ip"] == ip)


def test_overview_lists_outside_addresses_with_provider_counts_and_the_brute_force_flag(ready):
    looked_up(ready)
    attempts(ready, OUTSIDE2, 2, NOW, said="captcha wrong", gap=4000)
    attempts(ready, HOME, 9, NOW, gap=60)
    seen = abuse_report.overview(7, now=NOW)
    assert [r["ip"] for r in seen["rows"]] == [OUTSIDE, OUTSIDE2]          # home addresses are not listed
    first, second = seen["rows"]
    assert first["failed"] == 6 and first["peak"] == 6 and "within 10 minutes" in first["brute_force"]
    assert first["abuse_email"] == CONTACT and "EXAMPLE-NET" in first["provider"] and first["can_report"]
    assert second["rejected"] == 2 and second["brute_force"] is None and not second["looked_up"] and not second["can_report"]
    assert seen["history"] == [] and seen["automatic"] is False


def test_slow_persistent_guessing_is_flagged_by_its_total():
    assert abuse_report.brute_force([i * 3600 for i in range(abuse_report.BRUTE_TOTAL)])
    assert abuse_report.brute_force([i * 3600 for i in range(4)]) is None


@pytest.mark.parametrize("said", ["success", "was successful"])
def test_an_address_that_may_have_signed_in_is_never_offered(ready, sent, said):   # noqa: F811
    calls, fake = sent
    looked_up(ready)
    ready(OUTSIDE, NOW - 20 * 86400, said=said)                           # long before the period shown
    r = row()
    assert r["let_in"] and not r["can_report"] and "may have got in" in r["why_not"]
    with pytest.raises(ValueError):
        abuse_report.send_reviewed(OUTSIDE, "anything", now=NOW, send=fake)
    assert abuse_report.run(now=NOW, send=fake) == [] and calls == []     # nor by the automatic run


def test_the_email_sent_is_the_one_reviewed_and_is_recorded_once(ready, sent):    # noqa: F811
    calls, fake = sent
    looked_up(ready)
    d = abuse_report.draft(OUTSIDE, now=NOW)
    assert d["to"] == CONTACT and d["from"] == "owner@example.test" and OUTSIDE in d["subject"] and calls == []
    out = abuse_report.send_reviewed(OUTSIDE, d["review"], now=NOW, send=fake)
    assert out["result"] == "sent"
    (subject, body, cfg), = calls
    assert (subject, body, cfg["to_address"]) == (d["subject"], d["body"], d["to"])
    history = abuse_report.overview(7, now=NOW)["history"]
    assert history[0]["body"] == d["body"] and history[0]["how"] == "by hand"
    assert "Already reported" in row()["why_not"]
    with pytest.raises(ValueError, match="Already reported"):             # a second click, or another tab
        abuse_report.send_reviewed(OUTSIDE, d["review"], now=NOW + 5, send=fake)
    assert abuse_report.run(now=NOW + 10, send=fake) == [] and len(calls) == 1


def test_nothing_is_sent_if_the_email_changed_after_review(ready, sent):  # noqa: F811
    calls, fake = sent
    looked_up(ready)
    d = abuse_report.draft(OUTSIDE, now=NOW)
    ready(OUTSIDE, NOW - 5)
    with pytest.raises(ValueError, match="changed"):
        abuse_report.send_reviewed(OUTSIDE, d["review"], now=NOW, send=fake)
    assert calls == []


@pytest.mark.parametrize("why, result, waits", [
    ("login step failed", "failed", False),
    ("send step failed. Not retried: the message may already have been delivered.", "unconfirmed", True)])
def test_a_failed_send_is_recorded_and_waits_only_if_it_may_have_gone(ready, why, result, waits):
    def broken(*a, **kw):
        raise RuntimeError(why)
    looked_up(ready)
    d = abuse_report.draft(OUTSIDE, now=NOW)
    assert abuse_report.send_reviewed(OUTSIDE, d["review"], now=NOW, send=broken)["result"] == result
    assert abuse_report.overview(7, now=NOW)["history"][0]["result"] == result
    assert row()["can_report"] is not waits


def test_the_location_name_is_not_put_on_mail_to_a_provider(ready, monkeypatch):
    delivered = []
    monkeypatch.setattr(mailer, "location_tag", lambda: "Example Home")
    monkeypatch.setattr(mailer, "_deliver", lambda host, port, cfg, text, step: delivered.append(text))
    looked_up(ready)
    d = abuse_report.draft(OUTSIDE, now=NOW)
    abuse_report.send_reviewed(OUTSIDE, d["review"], now=NOW, send=mailer.send_email)
    assert len(delivered) == 1 and "Example Home" not in delivered[0] and f"Subject: {d['subject']}" in delivered[0]


@pytest.mark.parametrize("bad", ["a@example.test, b@example.test", "a@example.test\nBcc: b@example.test", "<script>@x", "", None])
def test_a_registry_contact_that_is_not_one_plain_address_is_refused(ready, monkeypatch, bad):
    monkeypatch.setattr(abuse_report, "requests", _ns(get=rdap({OUTSIDE: bad})))
    looked_up(ready)
    assert row()["abuse_email"] is None and not row()["can_report"]


def test_shared_ranges_and_unknown_addresses_are_not_looked_up(ready):
    attempts(ready, "100.64.0.9", 6, NOW, gap=60)
    assert not row("100.64.0.9")["public"] and not row("100.64.0.9")["can_report"]
    for ip in ("100.64.0.9", "198.51.100.200", "not an address"):          # the last two are not in the log
        with pytest.raises(ValueError):
            abuse_report.look_up(ip, 30, now=NOW)


# ------------------------------------------------------------- the API
LAN = {"REMOTE_ADDR": "192.168.88.77"}
ROUTES = [("get", "/router-log/outside"), ("get", f"/router-log/outside/draft?ip={OUTSIDE}"),
          ("post", "/router-log/outside/lookup"), ("post", "/router-log/outside/send")]


@pytest.mark.parametrize("method, path", ROUTES)
def test_every_route_needs_the_login_and_none_is_on_the_share_server(method, path):
    r = getattr(monitor_api.app.test_client(), method)(path, environ_overrides=LAN, **({"json": {}} if method == "post" else {}))
    assert r.status_code == 401
    assert getattr(share_server.app.test_client(), method)(path).status_code in (404, 405)


def test_sending_through_the_api_needs_json_and_an_explicit_confirm(ready, monkeypatch):
    monkeypatch.setattr(monitor_api.apiauth, "trusted", lambda *a: True)
    monkeypatch.setattr(abuse_report.time, "time", lambda: NOW)
    calls = []
    monkeypatch.setattr(mailer, "_deliver", lambda *a: calls.append(a))
    looked_up(ready)
    c = monitor_api.app.test_client()
    d = c.get(f"/router-log/outside/draft?ip={OUTSIDE}&days=7&network=all").get_json()
    good = {"ip": OUTSIDE, "review": d["review"], "confirm": True}
    for body in ({**good, "confirm": False}, {**good, "confirm": "true"}, {k: v for k, v in good.items() if k != "confirm"}):
        assert c.post("/router-log/outside/send?days=7&network=all", json=body).status_code == 400
    assert c.post("/router-log/outside/send?days=7&network=all", data=good).status_code == 400      # a form post
    assert c.get("/router-log/outside/send").status_code == 405 and calls == []
    r = c.post("/router-log/outside/send?days=7&network=all", json=good)
    assert r.status_code == 200 and r.get_json()["result"] == "sent" and len(calls) == 1
    assert c.post("/router-log/outside/send?days=7&network=all", json=good).status_code == 409 and len(calls) == 1
    seen = c.get("/router-log/outside?days=7&network=all")
    assert seen.headers["Cache-Control"] == "no-store" and seen.get_json()["history"][0]["to"] == CONTACT
