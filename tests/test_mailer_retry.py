import logging
import smtplib
import ssl

import pytest

import mailer

CFG = {"smtp_host": "smtp.mail.me.com", "smtp_port": 587, "smtp_user": "u", "smtp_password": "secret-pw",
       "from_address": "a@example.com", "to_address": "b@example.com"}


@pytest.fixture
def smtp(monkeypatch):
    """Fake server. `fail[step]` is a list of errors raised by that step, one per call."""
    state = {"fail": {}, "calls": [], "slept": []}

    class FakeSMTP:
        def __init__(self, *a, **k): self._do("connect")
        def _do(self, step):
            state["calls"].append(step)
            if state["fail"].get(step):
                raise state["fail"][step].pop(0)
        def starttls(self): self._do("starttls")
        def login(self, *a): self._do("login")
        def sendmail(self, *a): self._do("sendmail")
        def quit(self): self._do("quit")
        def close(self): state["calls"].append("close")

    monkeypatch.setattr(mailer.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(mailer.time, "sleep", state["slept"].append)
    monkeypatch.setattr(mailer, "location_tag", lambda: None)
    return state


@pytest.mark.parametrize("step,error", [
    ("connect", TimeoutError("timed out")),
    ("connect", OSError(-3, "Temporary failure in name resolution")),
    ("starttls", smtplib.SMTPServerDisconnected("Connection unexpectedly closed")),
    ("login", smtplib.SMTPServerDisconnected("Connection unexpectedly closed")),
    ("sendmail", smtplib.SMTPDataError(451, b"try later")),
    ("sendmail", smtplib.SMTPRecipientsRefused({"b@example.com": (450, b"busy")})),
])
def test_temporary_failure_is_retried(smtp, step, error):
    smtp["fail"][step] = [error]
    mailer.send_email("Hi", "body", CFG)
    assert smtp["slept"] == [5] and smtp["calls"].count("connect") == 2


def test_gives_up_after_three_attempts_and_says_why(smtp, caplog):
    smtp["fail"]["connect"] = [TimeoutError("timed out") for _ in range(3)]
    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError) as e:
        mailer.send_email("Hi", "body", CFG)
    assert smtp["slept"] == [5, 15]
    assert "after 3 attempt(s): connect step with smtp.mail.me.com:587 failed: TimeoutError: timed out" in str(e.value)
    assert len(caplog.records) == 2 and "secret-pw" not in caplog.text + str(e.value)


@pytest.mark.parametrize("step,error", [
    ("login", smtplib.SMTPAuthenticationError(535, b"bad password")),
    ("starttls", ssl.SSLCertVerificationError("bad certificate")),
    ("starttls", smtplib.SMTPNotSupportedError("no STARTTLS")),
    ("sendmail", smtplib.SMTPDataError(554, b"rejected")),
    ("sendmail", smtplib.SMTPServerDisconnected("Connection unexpectedly closed")),
    ("sendmail", TimeoutError("timed out")),
])
def test_permanent_or_ambiguous_failure_is_not_retried(smtp, step, error):
    smtp["fail"][step] = [error]
    with pytest.raises(RuntimeError) as e:
        mailer.send_email("Hi", "body", CFG)
    assert smtp["slept"] == [] and type(error).__name__ in str(e.value)
    assert ("app-specific" in str(e.value)) == isinstance(error, smtplib.SMTPAuthenticationError)


def test_failing_quit_does_not_hide_the_real_error(smtp):
    smtp["fail"] = {"login": [smtplib.SMTPAuthenticationError(535, b"bad password")],
                    "quit": [smtplib.SMTPServerDisconnected("please run connect() first")]}
    with pytest.raises(RuntimeError) as e:
        mailer.send_email("Hi", "body", CFG)
    assert "SMTPAuthenticationError" in str(e.value) and "connect() first" not in str(e.value)
    assert smtp["calls"][-1] == "close"


def test_failing_quit_after_sending_is_not_a_failure(smtp):
    smtp["fail"]["quit"] = [smtplib.SMTPServerDisconnected("gone")]
    mailer.send_email("Hi", "body", CFG)
    assert smtp["calls"].count("sendmail") == 1


def test_retry_can_be_turned_off(smtp):
    smtp["fail"]["connect"] = [TimeoutError("timed out")]
    with pytest.raises(RuntimeError):
        mailer.send_email("Hi", "body", CFG, retry=False)
    assert smtp["slept"] == []
