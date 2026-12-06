#!/usr/bin/env python3
"""Monthly report: on the 1st, emails you a PDF covering the previous month
(availability, outages and their causes, short drops, speed against plan, the
service credit estimate) so a paper trail builds up without any effort.

The report is fingerprinted in the tamper-evident ledger, and the email carries
the ledger head hash. Turn it on with "Email me a monthly report" in Mail
Settings. `netmon run monthly_report` sends one now.
"""
import calendar
import logging
import time
from datetime import datetime

import config
import evidence
import ledger
import mailer
import notify
import sla
from network_id import get_label, get_network_id


def previous_month(now=None):
    d = datetime.fromtimestamp(now or time.time()).astimezone()
    return (d.year - 1, 12) if d.month == 1 else (d.year, d.month - 1)


def build(now=None, net_id=None):
    """(subject, body, filename, pdf_bytes) for the previous calendar month."""
    nid = net_id or get_network_id()
    year, month = previous_month(now)
    days = calendar.monthrange(year, month)[1]
    data = evidence.gather(days, nid)
    data["report_id"] = ledger.next_id()
    path = config.DATA_DIR / "evidence" / f"monthly-{year}-{month:02d}-{nid}.pdf"
    evidence.build_pdf(path, data)
    entry = ledger.record_file(path, "monthly", meta={"year": year, "month": month, "network_id": nid})
    credit = sla.compute(year, month, nid)
    place = get_label(nid)
    lines = [f"Your internet service report for {calendar.month_name[month]} {year}" + (f" at {place}" if place != nid else "") + ".", ""]
    lines += ["- " + f for f in data["report"]["findings"]]
    lines += ["- " + f for f in data["drops"]["findings"][:2] if data["drops"]["count"]]
    if credit["price"]:
        lines += ["", "Service credit: " + sla.describe(credit)]
    head = ledger.head()
    lines += ["", f"The full report is attached. Report ID {data['report_id']}; fingerprint {entry['sha256'][:16]}...; "
                  f"ledger head {head['hash'][:16]}... (verify a copy any time with: netmon verify <file>)."]
    return f"Monthly report: {calendar.month_name[month]} {year}", "\n".join(lines), path.name, path.read_bytes()


def main():
    config.setup_logging("monthly_report")
    cfg = mailer.load_config()
    if not cfg.get("monthly_report_enabled"):
        print("Monthly report is off (enable it under Settings > Email).")
        return
    if not mailer.is_configured(cfg):
        print("Mail is not configured.")
        return
    subject, body, filename, pdf = build()
    mailer.send_email(subject, body, cfg, attachments=[(filename, pdf, "pdf")])
    logging.info("monthly report sent: %s", filename)
    try:
        if notify.configured():
            notify.send("Monthly report emailed", subject, 3, ["page_facing_up"])
    except Exception as e:
        logging.error("push notification failed: %s", e)
    print("Sent:", subject)


if __name__ == "__main__":
    main()
