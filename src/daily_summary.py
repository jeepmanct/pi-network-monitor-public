#!/usr/bin/env python3
"""Emails a daily performance summary, if enabled in mail settings. Meant to
run once a day via cron. Mirrors the InfluxQL patterns monitor_api.py uses
for the report page, kept self-contained here to avoid importing the Flask
app just for a cron script."""
import logging

import requests

import config
import mailer
from network_id import get_network_id

INFLUX_URL = config.INFLUX_QUERY_URL
INFLUX_DB = config.INFLUX_DB

config.setup_logging("daily_summary")


def influx_query(q):
    resp = requests.get(INFLUX_URL, params={"db": INFLUX_DB, "q": q}, timeout=10)
    resp.raise_for_status()
    data = resp.json()
    try:
        series = data["results"][0]["series"]
    except (KeyError, IndexError):
        return []
    if not series:
        return []
    columns = series[0]["columns"]
    return [dict(zip(columns, row)) for row in series[0]["values"]]


def build_summary(hours=24):
    # Include legacy pre-network-tagging data as belonging to the current
    # network, same convention as monitor_api.py's report endpoints.
    where = f"WHERE time > now() - {hours}h AND (network_id = '{get_network_id()}' OR network_id = '')"

    uptime_rows = influx_query(f"SELECT mean(value) FROM network_up {where}")
    uptime_pct = round(uptime_rows[0]["mean"] * 100, 2) if uptime_rows and uptime_rows[0]["mean"] is not None else None

    outage_rows = influx_query(f"SELECT count(value), sum(value) FROM network_outage_duration {where}")
    outage_count = outage_rows[0]["count"] if outage_rows else 0
    total_downtime_s = outage_rows[0].get("sum") or 0 if outage_rows else 0

    latency_rows = influx_query(f"SELECT mean(value), max(value) FROM ping_latency_ms {where}")
    avg_latency = round(latency_rows[0]["mean"], 1) if latency_rows and latency_rows[0]["mean"] is not None else None
    max_latency = round(latency_rows[0]["max"], 1) if latency_rows and latency_rows[0]["max"] is not None else None

    jitter_rows = influx_query(f"SELECT mean(value) FROM ping_jitter_ms {where}")
    avg_jitter = round(jitter_rows[0]["mean"], 2) if jitter_rows and jitter_rows[0]["mean"] is not None else None

    loss_rows = influx_query(f"SELECT mean(value) FROM packet_loss_percent {where}")
    avg_loss = round(loss_rows[0]["mean"], 2) if loss_rows and loss_rows[0]["mean"] is not None else None

    speed_rows = influx_query(
        f"SELECT mean(value) FROM speedtest_download_mbps {where}"
    )
    avg_download = round(speed_rows[0]["mean"], 1) if speed_rows and speed_rows[0]["mean"] is not None else None
    speed_rows = influx_query(f"SELECT mean(value) FROM speedtest_upload_mbps {where}")
    avg_upload = round(speed_rows[0]["mean"], 1) if speed_rows and speed_rows[0]["mean"] is not None else None

    return {
        "uptime_pct": uptime_pct,
        "outage_count": outage_count,
        "total_downtime_s": round(total_downtime_s, 0),
        "avg_latency": avg_latency,
        "max_latency": max_latency,
        "avg_jitter": avg_jitter,
        "avg_loss": avg_loss,
        "avg_download": avg_download,
        "avg_upload": avg_upload,
    }


def format_email(stats, hours=24):
    def fmt(v, suffix=""):
        return f"{v}{suffix}" if v is not None else "n/a"

    downtime_min = stats["total_downtime_s"] / 60 if stats["total_downtime_s"] else 0

    return (
        f"Network performance summary for the last {hours} hours\n"
        f"{'=' * 48}\n\n"
        f"Uptime:            {fmt(stats['uptime_pct'], '%')}\n"
        f"Outages:           {stats['outage_count']}\n"
        f"Total downtime:    {stats['total_downtime_s']:.0f}s ({downtime_min:.1f} min)\n\n"
        f"Avg latency:       {fmt(stats['avg_latency'], ' ms')}\n"
        f"Max latency:       {fmt(stats['max_latency'], ' ms')}\n"
        f"Avg jitter:        {fmt(stats['avg_jitter'], ' ms')}\n"
        f"Avg packet loss:   {fmt(stats['avg_loss'], '%')}\n\n"
        f"Avg download:      {fmt(stats['avg_download'], ' Mbps')}\n"
        f"Avg upload:        {fmt(stats['avg_upload'], ' Mbps')}\n"
    )


def main():
    cfg = mailer.load_config()
    if not cfg.get("daily_summary_enabled") or not mailer.is_configured(cfg):
        logging.info("Daily summary disabled or mail not configured; skipping.")
        return
    try:
        stats = build_summary(24)
        body = format_email(stats, 24)
        try:
            import selfimprove
            extra = selfimprove.summary_text()
            body += f"\n{extra}\n" if extra else ""
        except Exception as e:                  # the digest must go out whatever this does
            logging.error("self-improvement summary unavailable: %s", e)
        subject = f"Pi Network Monitor: daily summary ({stats['uptime_pct']}% uptime, {stats['outage_count']} outages)"
        mailer.send_email(subject, body, cfg)
        logging.info("Daily summary email sent.")
    except Exception as e:
        logging.error("Failed to send daily summary email: %s", e)


if __name__ == "__main__":
    main()
