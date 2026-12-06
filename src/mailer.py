#!/usr/bin/env python3
"""Shared SMTP config + sending helper used by monitor_api.py (settings UI),
netcheck.py (outage alerts), and daily_summary.py (daily report email)."""
import json
import logging
import os
import smtplib
import ssl
import time
import config
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

CONFIG_PATH = config.MAIL_CONFIG_PATH
RETRY_DELAYS = (5, 15)   # seconds to wait before the 2nd and 3rd attempts

DEFAULTS = {
    "smtp_host": "",
    "smtp_port": 587,
    "smtp_user": "",
    "smtp_password": "",
    "use_tls": True,
    "from_address": "",
    "to_address": "",
    "outage_alerts_enabled": False,
    "daily_summary_enabled": False,
    "new_device_alerts_enabled": False,
    "monthly_report_enabled": False,
}


def load_config():
    if not os.path.exists(CONFIG_PATH):
        return dict(DEFAULTS)
    with open(CONFIG_PATH) as f:
        data = json.load(f)
    merged = dict(DEFAULTS)
    merged.update(data)
    return merged


def save_config(updates):
    """Merge `updates` into the existing config and persist it. An empty or
    missing smtp_password in `updates` keeps whatever password is already
    stored, so the settings UI never has to round-trip the real password."""
    current = load_config()
    existing_password = current.get("smtp_password", "")
    current.update(updates)
    if not updates.get("smtp_password"):
        current["smtp_password"] = existing_password
    with open(CONFIG_PATH, "w") as f:
        json.dump(current, f, indent=2)
    os.chmod(CONFIG_PATH, 0o600)
    return current


def public_config():
    """Config safe to hand back to the browser: password presence, not value."""
    cfg = load_config()
    cfg = dict(cfg)
    cfg["smtp_password_set"] = bool(cfg.get("smtp_password"))
    del cfg["smtp_password"]
    return cfg


def is_configured(cfg=None):
    cfg = cfg or load_config()
    return bool(cfg.get("smtp_host") and cfg.get("from_address") and cfg.get("to_address"))


def location_tag():
    """The friendly name of the network this monitor is on (set it in the UI),
    so mail from several monitors says where it came from. None if unnamed."""
    try:
        import network_id
        nid = network_id.get_network_id()
        label = network_id.get_label(nid)
        label = " ".join(str(label).split())[:60]
        return label if label and label != nid else None
    except Exception:
        return None


def send_email(subject, body, cfg=None, attachments=None, retry=True, tag=True):
    """Send a plain-text email. `attachments` is [(filename, bytes, mime_subtype)], e.g. [("report.pdf", data, "pdf")].
    The location's name is put before the subject unless
    `tag` is False. Temporary failures are retried (unless `retry` is False); raises RuntimeError saying which step failed and why."""
    cfg = cfg or load_config()
    if not is_configured(cfg):
        raise RuntimeError("Mail is not configured (missing SMTP host, from address, or to address)")

    if attachments:
        msg = MIMEMultipart()
        msg.attach(MIMEText(body))
        for filename, data, subtype in attachments:
            part = MIMEApplication(data, _subtype=subtype)
            part.add_header("Content-Disposition", "attachment", filename=filename)
            msg.attach(part)
    else:
        msg = MIMEText(body)
    tag = location_tag() if tag else None
    msg["Subject"] = f"[{tag}] {subject}" if tag and not subject.startswith("[") else subject
    msg["From"] = cfg["from_address"]
    msg["To"] = cfg["to_address"]

    host = cfg["smtp_host"]
    port = int(cfg.get("smtp_port") or 587)
    delays = RETRY_DELAYS if retry else ()
    attempts = len(delays) + 1
    for attempt in range(1, attempts + 1):
        step = ["connect"]
        try:
            _deliver(host, port, cfg, msg.as_string(), step)
            if attempt > 1:
                logging.info("Email %r sent on attempt %d of %d.", msg["Subject"], attempt, attempts)
            return
        except Exception as e:
            why = f"{step[0]} step with {host}:{port} failed: {type(e).__name__}: {e}"
            again = _can_retry(e, step[0])
            if again and attempt < attempts:
                delay = delays[attempt - 1]
                logging.warning("Email %r attempt %d of %d: %s. Retrying in %ds.", msg["Subject"], attempt, attempts, why, delay)
                time.sleep(delay)
                continue
            if isinstance(e, smtplib.SMTPAuthenticationError) and any(
                    s in host for s in ("gmail.com", "mail.me.com", "office365.com", "outlook.com")):
                why += (
                    ". Gmail, iCloud, and Outlook all reject your regular account "
                    "password for SMTP -- generate an app-specific password in your "
                    "account's security settings and use that instead."
                )
            if step[0] == "send" and not isinstance(e, (smtplib.SMTPResponseException, smtplib.SMTPRecipientsRefused)):
                why += ". Not retried: the message may already have been delivered."
            raise RuntimeError(f"Email {msg['Subject']!r} not confirmed sent after {attempt} attempt(s): {why}") from e


def _can_retry(e, step):
    """True for failures that may clear up by themselves and cannot lead to a duplicate email."""
    # A 4xx reply is the server saying "not now": the message was not accepted.
    if isinstance(e, smtplib.SMTPResponseException):
        return 400 <= e.smtp_code < 500
    if isinstance(e, smtplib.SMTPRecipientsRefused):
        return all(400 <= code < 500 for code, _ in e.recipients.values())
    # Without a reply, a failure while sending may come after the server took the message.
    if step == "send":
        return False
    if isinstance(e, smtplib.SMTPServerDisconnected):
        return True
    # SMTPException and certificate errors are OSError subclasses but will not fix themselves.
    if isinstance(e, (smtplib.SMTPException, ssl.SSLCertVerificationError)):
        return False
    return isinstance(e, OSError)


def _deliver(host, port, cfg, text, step):
    """One delivery attempt. `step[0]` is kept at the name of the stage in progress."""
    if port == 465:
        server = smtplib.SMTP_SSL(host, port, timeout=10)
    else:
        server = smtplib.SMTP(host, port, timeout=10)
    try:
        if port != 465 and cfg.get("use_tls", True):
            step[0] = "STARTTLS"
            server.starttls()
        if cfg.get("smtp_user") and cfg.get("smtp_password"):
            step[0] = "login"
            server.login(cfg["smtp_user"], cfg["smtp_password"])
        step[0] = "send"
        server.sendmail(cfg["from_address"], [cfg["to_address"]], text)
    finally:
        # A failing goodbye must not replace the real error, or turn a sent email into a failed one.
        try:
            server.quit()
        except OSError:
            server.close()
