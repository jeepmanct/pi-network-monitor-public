#!/usr/bin/env python3
import time, subprocess, requests, os, logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import config
import drop_probe
import mailer
import modem_link
import events
import incidents
import network_change
import notify
import outage_diag
import powerwatch
import snooze
import weather
from network_id import get_network_id

influx_url = config.INFLUX_WRITE_URL
ping_target = config.PING_TARGET
hostname = config.HOSTNAME
state_file = config.state_file("net_down_start.txt")
_network_id = None

# Setup logging
config.setup_logging("netcheck")

PING_ATTEMPTS = max(1, config.get_int("PING_ATTEMPTS", 3))


def second_target():
    """The other destination that must also be silent before the internet is called down (PING_TARGET_2; "off" disables)."""
    second = (config.get("PING_TARGET_2", "1.1.1.1") or "").strip()
    return None if second.lower() in ("", "off", ping_target) else second


def ping(attempts=None, run=subprocess.check_output, sleep=time.sleep, second=None):
    """One reachability check: up if ANY of `attempts` pings (a second apart) gets an answer. A single lost ping is routine on a lossy
    line, so it must not start an outage; only several in a row do. With `second`, that destination is pinged at the same moment as the
    main one and its answer counts too, so one server ignoring pings is not an outage while a real break still is. Returns
    (up, latency_ms of the main target), latency None when only the second destination answered."""
    attempts = attempts or PING_ATTEMPTS

    def one(target):
        try:
            output = run(["ping", "-c", "1", "-W", "2", target], stderr=subprocess.STDOUT)
            return float(output.decode().split("time=")[-1].split(" ms")[0])
        except (subprocess.CalledProcessError, ValueError, IndexError):
            return None

    targets = [ping_target] + ([second] if second else [])
    with ThreadPoolExecutor(max_workers=len(targets)) as pool:
        for n in range(1, attempts + 1):
            answers = list(pool.map(one, targets))
            if any(ms is not None for ms in answers):
                if n > 1:
                    logging.info("ping answered on attempt %d of %d", n, attempts)
                if answers[0] is None:
                    logging.info("%s did not answer but %s did, so the connection is up", ping_target, second)
                return True, answers[0]
            if n < attempts:
                sleep(1)
    return False, 0


def heartbeat(get=requests.get):
    """Check in with an outside watcher (HEARTBEAT_URL, e.g. a Healthchecks.io ping address), which raises the alarm when the
    check-ins stop. Off unless set. The address is a secret, so it is never logged."""
    url = (config.get("HEARTBEAT_URL", "") or "").strip()
    if not url:
        return
    try:
        get(url, timeout=5).raise_for_status()
    except Exception as e:
        logging.warning("Outside check-in failed (%s)", type(e).__name__)


def report(metric, value, ts=None):
    global _network_id
    if _network_id is None:
        _network_id = get_network_id()
    data = f"{metric},host={hostname},network_id={_network_id} value={value}" + (f" {int(ts * 1e9)}" if ts else "")
    try:
        requests.post(influx_url, data=data, timeout=3)
        logging.info("Logged metric: %s = %s", metric, value)
    except Exception as e:
        logging.error("Failed to send metric %s: %s", metric, e)

def weather_note(entry):
    """' Weather: 86F, 82% humidity at the start; 79F, 90% humidity at the end.' (or '')"""
    start, end = entry.get("weather"), entry.get("weather_end")
    if start and end and abs(start["temp_c"] - end["temp_c"]) < 0.5 and abs(start["humidity_pct"] - end["humidity_pct"]) < 2 \
            and weather.sun_state(start.get("direct_wm2"), start.get("is_day")) == weather.sun_state(end.get("direct_wm2"), end.get("is_day")):
        return f" Weather: {weather.describe(start)}."
    parts = [f"{weather.describe(w)} at the {when}" for when, w in (("start", start), ("end", end)) if w]
    return f" Weather: {'; '.join(parts)}." if parts else ""


def send_outage_alert(start_dt, end_dt, duration, entry=None):
    # Only reachable once the network is back up, since that's the only
    # point an email could actually be delivered from here anyway.
    # Returns True if a push or email about the outage went out.
    sent = False
    why = f"\n\nLikely cause: {entry['summary']}" if entry and entry.get("cause") != "unknown" else ""
    if snooze.active():
        logging.info("Outage alert held back (snoozed).")
        return sent
    try:
        if notify.wants("outage"):
            notify.send(f"Internet back after {duration / 60:.1f} min outage",
                        f"Down {start_dt:%H:%M:%S} to {end_dt:%H:%M:%S} UTC ({duration:.0f} seconds)." + why, 4, ["rotating_light"])
            sent = True
            logging.info("Outage push sent.")
    except Exception as e:
        logging.error("Failed to send outage push: %s", e)
    try:
        cfg = mailer.load_config()
        if not cfg.get("outage_alerts_enabled") or not mailer.is_configured(cfg):
            return sent
        body = (
            f"Your network was down and has recovered.\n\n"
            f"Start: {start_dt.isoformat()} UTC\n"
            f"End:   {end_dt.isoformat()} UTC\n"
            f"Duration: {duration:.0f} seconds ({duration / 60:.1f} minutes)\n"
            + (why.lstrip("\n") if why else "") + "\n"
        )
        mailer.send_email(f"Pi Network Monitor: outage recovered ({duration:.0f}s)", body, cfg)
        sent = True
        logging.info("Outage alert email sent.")
    except Exception as e:
        logging.error("Failed to send outage alert email: %s", e)
    return sent

def handle_power_gap():
    """After a reboot: note a power loss, and close an outage that was open when the Pi went dark
    (its "down since" marker survives a power cut and would otherwise swallow the time the Pi was off)."""
    try:
        gap = powerwatch.startup_check()
        if not gap:
            return
        if os.path.exists(state_file):
            with open(state_file) as f:
                start_dt = datetime.fromisoformat(f.read().strip())
            end_dt = datetime.utcfromtimestamp(gap["last_seen"])
            duration = (end_dt - start_dt).total_seconds()
            if duration > 0:
                report("network_outage_duration", duration, ts=gap["last_seen"])
                events.record("outage", f"Internet outage (at least {duration / 60:.1f} min)",
                              "The Pi lost power during this outage, so how it ended is unknown; it is counted up to the last check before power was lost.",
                              "warning", ts=gap["last_seen"], key=f"outage-{end_dt:%Y%m%dT%H%M%S}")
            os.remove(state_file)
            try:
                os.remove(outage_diag.CURRENT)
            except OSError:
                pass
        if gap["power_loss"]:
            span = powerwatch.describe(gap["off_seconds"])
            report("pi_power_off_seconds", round(gap["off_seconds"]), ts=gap["boot"])
            events.record("power", f"The Pi was off for {span}",
                          f"No checks ran from {datetime.fromtimestamp(gap['last_seen']):%H:%M} until it booted at "
                          f"{datetime.fromtimestamp(gap['boot']):%H:%M}: a power loss or shutdown, not an internet outage. "
                          f"That time is left out of the uptime figures.",
                          "warning", ts=gap["boot"], key=f"power-{int(gap['boot'])}")
            logging.info("Power gap recorded: off for %s", span)
    except Exception as e:
        logging.error("Power gap check failed: %s", e)


def main():
    handle_power_gap()
    try:
        network_change.check()
    except Exception as e:
        logging.error("Network change check failed: %s", e)
    success, latency = ping(second=second_target())
    if success:
        if latency is not None:
            report("ping_latency_ms", latency)
        report("network_up", 1)
        heartbeat()
        if os.path.exists(state_file):
            with open(state_file) as f:
                start = f.read().strip()
            start_dt = datetime.fromisoformat(start)
            end_dt = datetime.utcnow()
            duration = (end_dt - start_dt).total_seconds()
            report("network_outage_duration", duration)
            os.remove(state_file)
            logging.info("Outage duration reported: %.2f seconds", duration)
            try:
                weather.collect()               # internet is back: take a reading now so the outage's end has one
            except Exception as e:
                logging.error("Weather reading after the outage failed: %s", e)
            try:
                entry = outage_diag.finish(start_dt, end_dt, duration)
                logging.info("Outage diagnosis: %s", entry["cause"])
            except Exception as e:
                logging.error("Outage diagnosis failed: %s", e)
                entry = None
            if duration >= incidents.AUTO_OUTAGE_SECONDS:
                try:
                    incidents.create(f"Internet outage of {duration / 60:.0f} minutes", start_dt.replace(tzinfo=timezone.utc).timestamp(),
                                     end_dt.replace(tzinfo=timezone.utc).timestamp(), source="auto-outage", key=f"outage-{end_dt:%Y%m%dT%H%M%S}",
                                     note="Created automatically because the outage lasted " + f"{duration / 60:.0f} minutes. " + (entry["summary"] if entry else ""))
                except Exception as e:
                    logging.error("Could not create an incident: %s", e)
            events.record("outage", f"Internet outage ({duration / 60:.1f} min)" if duration >= 60 else f"Internet outage ({duration:.0f} s)",
                          ((entry["summary"] + weather_note(entry)) if entry else ""),
                          "warning", ts=end_dt.replace(tzinfo=timezone.utc).timestamp(),
                          key=f"outage-{end_dt:%Y%m%dT%H%M%S}")
            sent = send_outage_alert(start_dt, end_dt, duration, entry)
            if entry:
                try:
                    outage_diag.mark_notified(entry, sent)
                except Exception as e:
                    logging.error("Could not record whether the outage was announced: %s", e)
    else:
        report("network_up", 0)
        if not os.path.exists(state_file):
            try:
                os.remove(outage_diag.CURRENT)      # leftovers from a crashed earlier outage
            except OSError:
                pass
        try:
            snap = outage_diag.diagnose()
            outage_diag.record_check(snap)
            logging.info("Outage check: cause=%s gateway=%s reachable=%s", snap["cause"] or "brief", snap.get("gateway"), snap.get("reachable"))
        except Exception as e:
            logging.error("Outage diagnosis check failed: %s", e)
        try:
            ip, res = modem_link.probe(count=modem_link.DROP_SAMPLES)    # a modem reading from inside the drop
            logging.info("Modem during outage: %s loss=%s%%", ip, res["loss"])
        except Exception as e:
            logging.error("Modem check during the outage failed: %s", e)
        drop_probe.run_safely(source="check")        # a burst of fast pings: clean outage or partial loss (skipped if the drop monitor just took one)
        if not os.path.exists(state_file):
            with open(state_file, "w") as f:
                f.write(datetime.utcnow().isoformat())
            logging.info("Network down start recorded.")

if __name__ == "__main__":
    main()
