"""Emailing abuse contacts about outside login attempts: who gets reported, when, and the safety rails
(threshold, cooldown, per-run cap, dry-run) that keep a parsing mistake from becoming a flood of email."""
from datetime import datetime, timezone

import pytest
import requests

import abuse_report
import router_analysis as ra
import router_log

NOW = 1_796_300_000.0
HEAD = "<30>Dec  3 10:00:00 RT-TEST-0000 "
OUTSIDE, OUTSIDE2, OUTSIDE3, HOME = "203.0.113.7", "203.0.113.9", "198.51.100.4", "192.168.88.23"


class FakeResponse:
    def __init__(self, payload, status=200):
        self.payload, self.status_code = payload, status

    def json(self):
        return self.payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


class _ns:
    """A tiny stand-in for the `requests` module: only .get is used by abuse_report."""

    def __init__(self, get):
        self.get = get


def rdap(contacts=None, fail_ips=()):
    """requests.get stand-in for rdap.org: `contacts` maps ip -> abuse email (missing = no abuse contact)."""
    contacts = contacts or {}

    def get(url, timeout=None, headers=None):
        ip = url.rsplit("/", 1)[-1]
        if ip in fail_ips:
            raise requests.ConnectionError("rdap.org unreachable")
        email = contacts.get(ip)
        entities = [{"roles": ["abuse"], "vcardArray": ["vcard", [
            ["version", {}, "text", "4.0"], ["email", {}, "text", email]]]}] if email else []
        return FakeResponse({"name": f"EXAMPLE-NET-{ip}", "country": "ZZ", "entities": entities})
    return get


@pytest.fixture
def log(tmp_path, monkeypatch):
    """A fake router log directory, wired in place of the real one. `add(ip, t, said="fail")` writes one
    login attempt line at absolute time `t`."""
    ra._cache.clear()
    store = router_log.Store(tmp_path / "log")
    monkeypatch.setattr(router_log, "LOG_DIR", store.directory)

    def add(ip, t, said="fail", net="net-test0001"):
        store.add(HEAD + f"HTTPD: [LOGIN][https][APP] {said} ({ip})", net, t)
    return add


@pytest.fixture
def sent(monkeypatch):
    """Records (subject, body, cfg) for every call abuse_report.run would have made to mailer.send_email."""
    calls = []

    def fake_send(subject, body, cfg=None, **kw):
        calls.append((subject, body, cfg))
    return calls, fake_send


def attempts(log, ip, n, now, said="fail", gap=600):
    for i in range(n):
        log(ip, now - (i + 1) * gap, said=said)


def test_below_threshold_is_not_reported(log, sent):
    calls, fake_send = sent
    attempts(log, OUTSIDE, abuse_report.MIN_ATTEMPTS - 1, NOW)
    result = abuse_report.run(now=NOW, send=fake_send)
    assert result == [] and calls == []


def test_eligible_address_is_reported_with_evidence(log, sent, monkeypatch):
    calls, fake_send = sent
    attempts(log, OUTSIDE, abuse_report.MIN_ATTEMPTS, NOW)
    monkeypatch.setattr(abuse_report, "requests", _ns(get=rdap({OUTSIDE: "abuse@example-net.test"})))
    result = abuse_report.run(now=NOW, send=fake_send)
    assert len(result) == 1 and result[0]["ip"] == OUTSIDE and result[0]["email"] == "abuse@example-net.test"
    assert len(calls) == 1
    subject, body, cfg = calls[0]
    assert OUTSIDE in body and cfg["to_address"] == "abuse@example-net.test"
    for i in range(abuse_report.MIN_ATTEMPTS):
        t = NOW - (i + 1) * 600
        assert datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds") in body


def test_second_run_inside_cooldown_does_not_re_report(log, sent, monkeypatch):
    calls, fake_send = sent
    attempts(log, OUTSIDE, abuse_report.MIN_ATTEMPTS, NOW)
    monkeypatch.setattr(abuse_report, "requests", _ns(get=rdap({OUTSIDE: "abuse@example-net.test"})))
    first = abuse_report.run(now=NOW, send=fake_send)
    assert len(first) == 1 and len(calls) == 1
    attempts(log, OUTSIDE, abuse_report.MIN_ATTEMPTS, NOW + 3600)   # it keeps trying
    second = abuse_report.run(now=NOW + 3600, send=fake_send)
    assert second == [] and len(calls) == 1


def test_eligible_again_after_cooldown(log, sent, monkeypatch):
    calls, fake_send = sent
    attempts(log, OUTSIDE, abuse_report.MIN_ATTEMPTS, NOW)
    monkeypatch.setattr(abuse_report, "requests", _ns(get=rdap({OUTSIDE: "abuse@example-net.test"})))
    assert len(abuse_report.run(now=NOW, send=fake_send)) == 1
    later = NOW + abuse_report.COOLDOWN_DAYS * 86400 + 10
    attempts(log, OUTSIDE, abuse_report.MIN_ATTEMPTS, later)
    second = abuse_report.run(now=later, send=fake_send)
    assert len(second) == 1 and len(calls) == 2


def test_home_addresses_are_never_reported(log, sent, monkeypatch):
    calls, fake_send = sent
    attempts(log, HOME, abuse_report.MIN_ATTEMPTS + 5, NOW)
    monkeypatch.setattr(abuse_report, "requests", _ns(get=rdap({HOME: "abuse@example-net.test"})))
    result = abuse_report.run(now=NOW, send=fake_send)
    assert result == [] and calls == []


def test_a_failed_rdap_lookup_is_skipped_without_crashing(log, sent, monkeypatch):
    calls, fake_send = sent
    attempts(log, OUTSIDE, abuse_report.MIN_ATTEMPTS, NOW)
    monkeypatch.setattr(abuse_report, "requests", _ns(get=rdap(fail_ips={OUTSIDE})))
    result = abuse_report.run(now=NOW, send=fake_send)
    assert result == [] and calls == []


def test_max_per_run_is_respected(log, sent, monkeypatch):
    calls, fake_send = sent
    monkeypatch.setattr(abuse_report, "MAX_PER_RUN", 2)
    ips = [OUTSIDE, OUTSIDE2, OUTSIDE3, "198.51.100.5"]
    counts = {OUTSIDE: 6, OUTSIDE2: 5, OUTSIDE3: 4, "198.51.100.5": 3}
    for ip in ips:
        attempts(log, ip, counts[ip], NOW)
    monkeypatch.setattr(abuse_report, "requests", _ns(get=rdap({ip: f"abuse-{i}@example-net.test" for i, ip in enumerate(ips)})))
    result = abuse_report.run(now=NOW, send=fake_send)
    assert len(result) == 2 and len(calls) == 2
    assert {r["ip"] for r in result} == {OUTSIDE, OUTSIDE2}       # the two with the most attempts


def test_dry_run_sends_no_mail_and_writes_no_state(log, sent, monkeypatch):
    calls, fake_send = sent
    attempts(log, OUTSIDE, abuse_report.MIN_ATTEMPTS, NOW)
    monkeypatch.setattr(abuse_report, "requests", _ns(get=rdap({OUTSIDE: "abuse@example-net.test"})))
    result = abuse_report.run(now=NOW, dry_run=True, send=fake_send)
    assert len(result) == 1 and result[0]["ip"] == OUTSIDE
    assert calls == [] and not abuse_report.STATE_FILE.exists()
