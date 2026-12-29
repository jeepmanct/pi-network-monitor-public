#!/usr/bin/env python3
"""Outdoor temperature and humidity at the monitor's location, logged every 15 minutes,
so outages can be checked against the weather (cable plant is outdoors and reacts to heat,
cold, damp and wind).

It has to be logged continuously rather than "when an outage happens": during an outage there
is no internet to ask. Each outage is then matched with the reading nearest its start (see
outage_diag.finish). Continuous readings also give the baseline you need - how often it is 90F
and humid *without* an outage - which a note on each outage alone can't.

Source: Open-Meteo (free, no key). It is sent coordinates only, rounded to about 1 km. They come
from the IP-address lookup the monitor already does (ipinfo.io), which for cable customers can be
tens of miles off (it often points at the provider's regional hub). For better accuracy set exact
coordinates for the location:  netmon weather-set <lat> <lon>

Sunshine is logged too, to check solar heating: solar_wm2 (sunlight on flat ground), direct_wm2 (the direct beam, facing the
sun), cloud_pct and is_day. The sun counts as "out" in daylight when the direct beam is at least 120 W/m2 (the WMO definition
of sunshine). These are weather-model estimates for the area, so shade and passing clouds at the equipment are not seen.

Measurement `weather` (tagged network_id): temp_c, humidity_pct, precip_mm, wind_kmh, solar_wm2, direct_wm2, cloud_pct, is_day,
gust_kmh (the strongest gust of the 15 minutes; not in readings logged before it was collected, see `gusts`).
Measurement `cloud_layers` (tagged network_id), hourly: low_pct, mid_pct, high_pct, to tell thin high cloud from thick.
Measurement `sun_times` (tagged network_id), one point per day at local midnight: sunrise_ts, sunset_ts (epoch seconds),
daylight_h. Logged once a day with the weather; the Graphs page shades the night from it.
`weather.py backfill [days]` adds the sunshine fields to readings logged before they were collected.
`weather.py gusts [--dry-run]` adds the gusts to earlier readings, those of this address's earlier connections included.
`weather.py history [days] [--dry-run] [--no-rematch]` (netmon weather-history) replaces the location's stored weather with
Open-Meteo's record for the coordinates set by hand (every 15 minutes for the last 90 days, hourly before that, from the
archive), plus sunrise and sunset for each day. Default: since the first data stored for the location. The readings it
replaces are saved first as data/weather-backup-<network>-<time>.lp (restore: curl -XPOST '<influx>/write?db=netmon'
--data-binary @FILE). Then each logged outage is matched with the new readings again (`weather.py rematch` does only that).
"""
import bisect
import json
import logging
import shutil
import sys
import time
from datetime import datetime

import requests

import config
import netsettings
from network_id import get_network_id, same_location_ids

PLACE_FILE = config.state_file("weather_place.json")
GEO_REFRESH = 12 * 3600          # re-run the IP lookup this often (the Pi may have moved; a move also changes network_id)
MAX_AGE = 45 * 60                # a reading further than this from the moment in question is not described as "at the time"
API = "https://api.open-meteo.com/v1/forecast"
SUN_OUT_WM2 = 120                # direct beam at or above this is "sunshine" (WMO definition)
SUN_FIELDS = {"solar_wm2": "shortwave_radiation", "direct_wm2": "direct_normal_irradiance", "cloud_pct": "cloud_cover",
              "is_day": "is_day"}   # our name -> Open-Meteo's
WX_FIELDS = {"temp_c": "temperature_2m", "humidity_pct": "relative_humidity_2m", "precip_mm": "precipitation",
             "wind_kmh": "wind_speed_10m", "gust_kmh": "wind_gusts_10m", **SUN_FIELDS}
ARCHIVE_API = "https://archive-api.open-meteo.com/v1/archive"
RECENT_DAYS = 90                 # history newer than this comes every 15 minutes (forecast API); older is hourly (archive)
MAX_HISTORY_DAYS = 3650
SUN_FILE = config.state_file("weather_sun_day.json")
LAYERS = {"low_pct": "cloud_cover_low", "mid_pct": "cloud_cover_mid", "high_pct": "cloud_cover_high"}
LAYERS_FILE = config.state_file("weather_cloud_layers.json")
LAYERS_EVERY = 3000              # hourly figures; the first time, everything the service still has (92 days) is stored


def c_to_f(c):
    return c * 9 / 5 + 32


def _read(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _valid(lat, lon):
    return -90 <= lat <= 90 and -180 <= lon <= 180 and not (lat == 0 and lon == 0)


def place(net_id, now=None, geolocate=None):
    """(lat, lon, source) for this location, or None. A coordinate set by hand always wins."""
    now = now or time.time()
    manual = netsettings.get(net_id).get("coords") or {}
    if manual.get("lat") not in (None, "") and manual.get("lon") not in (None, ""):
        return float(manual["lat"]), float(manual["lon"]), "set manually"
    cache = _read(PLACE_FILE)
    hit = cache.get(net_id)
    if hit and now - hit.get("at", 0) < GEO_REFRESH:
        return hit["lat"], hit["lon"], "from the public IP address"
    try:
        loc = (geolocate or _ipinfo_loc)()
        lat, lon = (float(x) for x in loc.split(","))
        if not _valid(lat, lon):
            raise ValueError(f"implausible coordinates {loc}")
    except Exception as e:
        logging.error("Could not work out the location for weather: %s", e)
        return (hit["lat"], hit["lon"], "from the public IP address") if hit else None
    cache[net_id] = {"lat": lat, "lon": lon, "at": now}
    with open(PLACE_FILE, "w") as f:
        json.dump(cache, f)
    return lat, lon, "from the public IP address"


def _ipinfo_loc():
    return requests.get("https://ipinfo.io/json", timeout=5).json()["loc"]


def sun_state(direct_wm2, is_day):
    """'sun out', 'no direct sun' or 'night'; None when it was not recorded."""
    if direct_wm2 is None or is_day is None:
        return None
    if is_day < 0.5:
        return "night"
    return "sun out" if direct_wm2 >= SUN_OUT_WM2 else "no direct sun"


def fetch(lat, lon):
    """Current conditions at (lat, lon). Coordinates are rounded to 2 decimals (~1 km) before leaving the Pi."""
    r = requests.get(API, params={"latitude": round(lat, 2), "longitude": round(lon, 2), "timezone": "GMT",
                                  "current": ",".join(["temperature_2m", "relative_humidity_2m", "precipitation", "wind_speed_10m", "wind_gusts_10m",
                                                      *SUN_FIELDS.values()])}, timeout=10)
    r.raise_for_status()
    cur = r.json()["current"]
    reading = {"temp_c": float(cur["temperature_2m"]), "humidity_pct": float(cur["relative_humidity_2m"]),
               "precip_mm": float(cur.get("precipitation") or 0), "wind_kmh": float(cur.get("wind_speed_10m") or 0)}
    reading.update({k: float(cur[v]) for k, v in {"gust_kmh": WX_FIELDS["gust_kmh"], **SUN_FIELDS}.items() if cur.get(v) is not None})
    return reading


def influx_line(reading, net_id, ts=None):
    fields = ",".join(f"{k}={v}" for k, v in reading.items())
    return f"weather,host={config.HOSTNAME},network_id={net_id} {fields}" + (f" {int(ts * 1e9)}" if ts else "")


def describe(reading):
    """'82F (28C), 74% humidity' plus rain/wind only when they're notable."""
    if not reading:
        return ""
    s = f"{c_to_f(reading['temp_c']):.0f}°F ({reading['temp_c']:.0f}°C), {reading['humidity_pct']:.0f}% humidity"
    if reading.get("precip_mm", 0) > 0:
        s += f", raining ({reading['precip_mm']:.1f} mm)"
    if reading.get("wind_kmh", 0) >= 30:
        s += f", wind {reading['wind_kmh'] * 0.621:.0f} mph"
    sun = sun_state(reading.get("direct_wm2"), reading.get("is_day"))
    if sun:
        s += f", {sun}" + (f" ({reading['solar_wm2']:.0f} W/m²)" if sun != "night" and reading.get("solar_wm2") is not None else "")
    return s


def reading_near(ts, net_id=None, max_age=MAX_AGE, query=None):
    """The logged reading closest to `ts`, before or after it, within `max_age` seconds - or None.
    Adds `age_min`: how far from `ts` it was (readings are 15 minutes apart, plus one taken the moment an outage ends)."""
    import evidence
    net_id = net_id or get_network_id()
    query = query or evidence._query
    ts = int(ts)
    scope = f"AND (network_id = '{net_id}' OR network_id = '')"
    cols = ", ".join(["temp_c", "humidity_pct", "precip_mm", "wind_kmh", *SUN_FIELDS])
    best = None
    try:
        for cmp_lo, cmp_hi, order in ((f"time <= {ts}s", f"time > {ts - int(max_age)}s", "DESC"),
                                      (f"time > {ts}s", f"time <= {ts + int(max_age)}s", "ASC")):
            rows = query(f"SELECT {cols} FROM weather WHERE {cmp_lo} AND {cmp_hi} {scope} ORDER BY time {order} LIMIT 1")
            if rows and rows[0].get("temp_c") is not None and rows[0].get("humidity_pct") is not None:
                if best is None or abs(rows[0]["time"] - ts) < abs(best["time"] - ts):
                    best = rows[0]
    except Exception as e:
        logging.error("Could not look up the weather for an outage: %s", e)
        return None
    if not best:
        return None
    return {"temp_c": best["temp_c"], "humidity_pct": best["humidity_pct"], "precip_mm": best.get("precip_mm") or 0,
            "wind_kmh": best.get("wind_kmh") or 0, "age_min": round(abs(best["time"] - ts) / 60),
            **{k: best[k] for k in SUN_FIELDS if best.get(k) is not None}}


def collect(net_id=None):
    """Take one reading now and store it. Returns (reading, how the location was found), or None."""
    net_id = net_id or get_network_id()
    if net_id == "unknown":
        logging.info("Network not identified yet; skipping.")
        return None
    where = place(net_id)
    if not where:
        return None
    reading = fetch(where[0], where[1])
    requests.post(config.INFLUX_WRITE_URL, data=influx_line(reading, net_id), timeout=5)
    try:
        log_sun_times(net_id, where[0], where[1])
    except Exception as e:
        logging.error("Could not log sunrise and sunset: %s", e)
    try:
        log_cloud_layers(net_id, where[0], where[1])
    except Exception as e:
        logging.error("Could not log the cloud layers: %s", e)
    logging.info("Weather (%s): %s", where[2], describe(reading))
    return reading, where[2]


def _query_ns(sql):
    r = requests.get(config.INFLUX_QUERY_URL, params={"db": config.INFLUX_DB, "q": sql, "epoch": "ns"}, timeout=30)
    r.raise_for_status()
    series = r.json()["results"][0].get("series")
    return [dict(zip(series[0]["columns"], row)) for row in series[0]["values"]] if series else []


def fetch_sun_history(lat, lon, days):
    """{quarter_hour_start_ts: sun fields} for the past `days` days."""
    r = requests.get(API, params={"latitude": round(lat, 2), "longitude": round(lon, 2), "timezone": "GMT", "timeformat": "unixtime",
                                  "past_days": days, "forecast_days": 1, "minutely_15": ",".join(SUN_FIELDS.values())}, timeout=30)
    r.raise_for_status()
    data = r.json()["minutely_15"]
    out = {}
    for i, ts in enumerate(data["time"]):
        vals = {k: data[v][i] for k, v in SUN_FIELDS.items()}
        if all(x is not None for x in vals.values()):
            out[int(ts)] = {k: float(x) for k, x in vals.items()}
    return out


def backfill(days=30, net_id=None, query=None, history=None, write=None):
    """Add sunshine to this location's readings that lack it. Writing the same timestamp and tags adds fields to the
    existing point, so no readings are created and temperature etc. are untouched. Returns how many were filled."""
    net_id = net_id or get_network_id()
    query = query or _query_ns                  # exact timestamps: a rounded one would create a second point instead
    days = max(1, min(int(days), 92))
    where = place(net_id)
    if net_id == "unknown" or not where:
        return 0
    rows = query(f'SELECT temp_c, direct_wm2, "host" FROM weather WHERE time > now() - {days}d AND network_id = \'{net_id}\'')
    todo = [r for r in rows if r.get("direct_wm2") is None and r.get("temp_c") is not None]
    if not todo:
        return 0
    past = (history or fetch_sun_history)(where[0], where[1], days)
    lines = []
    for r in todo:
        # each value is the average over the 15 minutes ending at its timestamp
        sun = past.get((int(r["time"]) // 10**9 // 900 + 1) * 900)
        if sun:
            fields = ",".join(f"{k}={v}" for k, v in sun.items())
            lines.append(f"weather,host={r['host']},network_id={net_id} {fields} {int(r['time'])}")
    if lines:
        write = write or (lambda body: requests.post(config.INFLUX_WRITE_URL, data=body, timeout=30).raise_for_status())
        write("\n".join(lines))
    return len(lines)


def fetch_gust_history(lat, lon, days):
    """{quarter-hour end: strongest gust in km/h} for the past `days` days."""
    block = _get(API, lat, lon, past_days=days, forecast_days=1, minutely_15=WX_FIELDS["gust_kmh"])["minutely_15"]
    return {int(t): float(v) for t, v in zip(block["time"], block[WX_FIELDS["gust_kmh"]]) if v is not None}


def backfill_gusts(net_id=None, ids=None, dry_run=False, query=None, history=None, write=None, now=None):
    """Add wind gusts to the readings of this address (all its connections) that lack them, up to 92 days back. The same timestamp
    and tags are written, so the field is added to the reading there: nothing else in it changes and no reading is created.
    Returns {network id: how many were filled}."""
    net_id = net_id or get_network_id()
    where = place(net_id) if net_id != "unknown" else None
    if not where:
        return {}
    query, now = query or _query_ns, now or time.time()
    todo = {n: [r for r in query(f'SELECT temp_c, gust_kmh, "host" FROM weather WHERE time > {int(now) - 92 * 86400}s AND network_id = \'{n}\'')
                if r.get("gust_kmh") is None and r.get("temp_c") is not None] for n in ids or same_location_ids(net_id)}
    if not any(todo.values()):
        return dict.fromkeys(todo, 0)
    oldest = min(int(r["time"]) // 10**9 for rows in todo.values() for r in rows)
    gusts = (history or fetch_gust_history)(where[0], where[1], min(92, int((now - oldest) / 86400) + 2))
    done = {}
    for n, rows in todo.items():
        # each value covers the 15 minutes ending at its timestamp
        found = [(r, gusts.get(-(-int(r["time"]) // (900 * 10**9)) * 900)) for r in rows]
        lines = [f"weather,host={r['host']},network_id={n} gust_kmh={g} {int(r['time'])}" for r, g in found if g is not None]
        if lines and not dry_run:
            _write_lines(lines, write)
        done[n] = len(lines)
    return done


# ------------------------------------------------------------------ sunrise/sunset and the full history
def _get(url, lat, lon, **params):
    r = requests.get(url, params={"latitude": round(lat, 2), "longitude": round(lon, 2), "timezone": "auto", "timeformat": "unixtime",
                                  **params}, timeout=60)
    r.raise_for_status()
    return r.json()


def _write_lines(lines, write=None):
    write = write or (lambda body: requests.post(config.INFLUX_WRITE_URL, data=body, timeout=60).raise_for_status())
    for i in range(0, len(lines), 5000):
        write("\n".join(lines[i:i + 5000]))


def sun_days(daily):
    """{local midnight ts: {sunrise_ts, sunset_ts, daylight_h}} from an Open-Meteo daily block (unixtime)."""
    out = {}
    for day, rise, sets in zip(daily.get("time", []), daily.get("sunrise", []), daily.get("sunset", [])):
        if rise and sets:                                  # none during polar day or night
            out[int(day)] = {"sunrise_ts": float(rise), "sunset_ts": float(sets), "daylight_h": round((sets - rise) / 3600, 2)}
    return out


def sun_line(day, sun, net_id):
    fields = ",".join(f"{k}={v}" for k, v in sun.items())
    return f"sun_times,host={config.HOSTNAME},network_id={net_id} {fields} {int(day) * 10**9}"


def log_sun_times(net_id, lat, lon, now=None, write=None):
    """Store today's and tomorrow's sunrise and sunset (measurement sun_times), once a day. Returns how many days were written."""
    today = time.strftime("%Y-%m-%d", time.gmtime(now or time.time()))
    done = _read(SUN_FILE)
    if done.get(net_id) == today:
        return 0
    days = sun_days(_get(API, lat, lon, daily="sunrise,sunset", forecast_days=2)["daily"])
    _write_lines([sun_line(d, s, net_id) for d, s in sorted(days.items())], write)
    done[net_id] = today
    with open(SUN_FILE, "w") as f:
        json.dump(done, f)
    return len(days)


def log_cloud_layers(net_id, lat, lon, now=None, write=None):
    """Store the hourly low, middle and high cloud (measurement cloud_layers): the last two days again each hour, since the service
    corrects recent hours, or 92 days the first time. Returns how many hours were written."""
    now = now or time.time()
    done = _read(LAYERS_FILE)
    last = done.get(net_id)
    if last and now - last < LAYERS_EVERY:
        return 0
    past = 92 if not last else max(2, min(92, int((now - last) / 86400) + 2))
    r = requests.get(API, params={"latitude": round(lat, 2), "longitude": round(lon, 2), "timezone": "GMT", "timeformat": "unixtime",
                                  "past_days": past, "forecast_days": 1, "hourly": ",".join(LAYERS.values())}, timeout=30)
    r.raise_for_status()
    block, lines = r.json()["hourly"], []
    for i, ts in enumerate(block["time"]):
        values = {k: block[v][i] for k, v in LAYERS.items()}
        if ts <= now and all(v is not None for v in values.values()):
            lines.append(f"cloud_layers,host={config.HOSTNAME},network_id={net_id} " + ",".join(f"{k}={float(v)}" for k, v in values.items()) + f" {int(ts) * 10**9}")
    _write_lines(lines, write)
    done[net_id] = now
    with open(LAYERS_FILE, "w") as f:
        json.dump(done, f)
    return len(lines)


def _readings(block, sun=None):
    """{ts: reading} from an Open-Meteo hourly or minutely_15 block. Steps without temperature and humidity are skipped.
    sun: daily sun times, to work out is_day where the block has none (the archive)."""
    out, days = {}, sorted(sun or {})
    for i, ts in enumerate(block.get("time", [])):
        r = {k: (block.get(v) or [None] * (i + 1))[i] for k, v in WX_FIELDS.items()}
        if r["temp_c"] is None or r["humidity_pct"] is None:
            continue
        if r["is_day"] is None and days:
            d = days[max(0, bisect.bisect_right(days, ts) - 1)]
            r["is_day"] = 1 if sun[d]["sunrise_ts"] <= ts < sun[d]["sunset_ts"] else 0
        out[int(ts)] = {k: float(v) for k, v in r.items() if v is not None}
    return out


def fetch_history(lat, lon, start, now):
    """({ts: reading}, {day: sun times}) from `start` to `now`: 15-minute steps for the last RECENT_DAYS days (forecast API),
    hourly before that (archive API, which runs a few days behind, so the two overlap)."""
    split = max(start, now - RECENT_DAYS * 86400)
    readings, sun = {}, {}
    if start < split:
        day = lambda t: time.strftime("%Y-%m-%d", time.gmtime(t))
        d = _get(ARCHIVE_API, lat, lon, start_date=day(start - 86400), end_date=day(split + 86400), daily="sunrise,sunset",
                 hourly=",".join(v for k, v in WX_FIELDS.items() if k != "is_day"))
        sun.update(sun_days(d["daily"]))
        readings.update({t: r for t, r in _readings(d["hourly"], sun).items() if t < split})
    d = _get(API, lat, lon, past_days=min(92, int((now - split) / 86400) + 2), forecast_days=1, daily="sunrise,sunset",
             minutely_15=",".join(WX_FIELDS.values()))
    sun.update(sun_days(d["daily"]))
    readings.update({t: r for t, r in _readings(d["minutely_15"]).items() if split <= t})
    return {t: r for t, r in readings.items() if start <= t <= now}, {d: s for d, s in sun.items() if start - 86400 <= d <= now}


def earliest(net_id, query):
    """Epoch seconds of the first connection check or weather reading stored for this location, or None."""
    times = []
    for sql in (f"SELECT first(\"value\") FROM network_up WHERE network_id = '{net_id}'",
                f"SELECT first(temp_c) FROM weather WHERE network_id = '{net_id}'"):
        times += [int(r["time"]) // 10**9 for r in query(sql)]
    return min(times) if times else None


def _influxql(sql):
    """Run a statement that changes data (DELETE): those must be POSTed."""
    r = requests.post(config.INFLUX_QUERY_URL, params={"db": config.INFLUX_DB, "q": sql}, timeout=120)
    r.raise_for_status()
    err = (r.json().get("results") or [{}])[0].get("error")
    if err:
        raise RuntimeError(err)


def backup_line(row):
    """A stored row (SELECT * with epoch ns) back as a line of InfluxDB line protocol."""
    fields = ",".join(f"{k}={v}" for k, v in row.items() if k not in ("time", "host", "network_id") and v is not None)
    return f"weather,host={row.get('host') or config.HOSTNAME},network_id={row['network_id']} {fields} {int(row['time'])}"


def history(days=None, net_id=None, dry_run=False, rematch_outages=True, now=None, query=None, fetch=None, write=None, run=None, out=print):
    """Replace this location's weather log with Open-Meteo's record for the coordinates set for it, and log the daily sun times.
    days: how far back; default since the first data stored for this location. Readings already stored in that range (which
    may have come from the IP-address location) are saved to a file under data/ first, then deleted and written again.
    Returns a summary dict; with dry_run nothing is changed."""
    net_id = net_id or get_network_id()
    query, run = query or _query_ns, run or _influxql
    now = int(now or time.time())
    where = place(net_id) if net_id != "unknown" else None
    if not where or where[2] != "set manually":
        out("Set this location's exact coordinates first (netmon weather-set LAT LON): the history is fetched for them.")
        return None
    start = now - int(float(days) * 86400) if days else earliest(net_id, query)
    if start is None:
        out("Nothing stored for this location yet.")
        return None
    start = max(start, now - MAX_HISTORY_DAYS * 86400)
    readings, sun = (fetch or fetch_history)(where[0], where[1], start, now)
    if not readings:
        out("Open-Meteo returned no readings for that range; nothing changed.")
        return None
    end = max(readings)
    old = query(f"SELECT * FROM weather WHERE network_id = '{net_id}' AND time >= {start}s AND time <= {end}s")
    stamp = lambda t: time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(t))
    backup = config.DATA_DIR / f"weather-backup-{net_id}-{now}.lp"
    summary = {"from": start, "to": end, "old_rows": len(old), "new_rows": len(readings), "sun_days": len(sun),
               "hourly_until": now - RECENT_DAYS * 86400 if start < now - RECENT_DAYS * 86400 else None, "backup": str(backup)}
    out(f"{'Would replace' if dry_run else 'Replacing'} weather for {net_id} at {where[0]}, {where[1]} from {stamp(start)} to {stamp(end)}:")
    out(f"  {len(old)} stored readings {'would be' if dry_run else 'are'} saved to {backup} and deleted,")
    out(f"  {len(readings)} readings from Open-Meteo written in their place"
        + (f" (hourly before {stamp(summary['hourly_until'])}, every 15 minutes after)" if summary["hourly_until"] else " (every 15 minutes)") + ",")
    out(f"  sunrise and sunset for {len(sun)} days.")
    if dry_run:
        summary["outages"] = rematch(net_id, dry_run=True, out=out) if rematch_outages else 0
        return summary
    with open(backup, "w") as f:
        f.write("\n".join(backup_line(r) for r in old) + "\n")
    run(f"DELETE FROM weather WHERE network_id = '{net_id}' AND time >= {start}s AND time <= {end}s")
    try:
        _write_lines([influx_line(r, net_id, t) for t, r in sorted(readings.items())], write)
    except Exception:
        out(f"Writing failed. To put the old readings back: curl -XPOST '{config.INFLUX_WRITE_URL}' --data-binary @{backup}")
        raise
    _write_lines([sun_line(d, s, net_id) for d, s in sorted(sun.items())], write)
    summary["outages"] = rematch(net_id, out=out) if rematch_outages else 0
    out("Done.")
    return summary


def rematch(net_id=None, dry_run=False, near=None, out=print):
    """Match this location's logged outages with the weather now stored for their start and end (outage_log.json fields
    weather and weather_end). A copy of the log is kept under data/ first. Returns how many outages changed."""
    import outage_diag
    net_id = net_id or get_network_id()
    near = near or reading_near
    log = outage_diag._read(outage_diag.LOG_FILE, [])
    mine = [e for e in log if e.get("network_id") == net_id]
    if dry_run:
        out(f"  the weather for {len(mine)} logged outages would be matched again.")
        return len(mine)
    found = {}                                             # (start, end) -> {key: reading or None}
    for e in mine:
        for key, moment in (("weather", "start"), ("weather_end", "end")):
            try:
                ts = datetime.fromisoformat(e[moment].replace("Z", "+00:00")).timestamp()
            except (KeyError, AttributeError, ValueError):
                continue
            found.setdefault((e.get("start"), e.get("end")), {})[key] = near(ts, net_id)
    log = outage_diag._read(outage_diag.LOG_FILE, [])     # again: an outage may have been logged while those were looked up
    changed = 0
    for e in log:
        new = found.get((e.get("start"), e.get("end"))) if e.get("network_id") == net_id else None
        if not new:
            continue
        before = (e.get("weather"), e.get("weather_end"))
        for key, w in new.items():
            if w:
                e[key] = w
            else:
                e.pop(key, None)                           # the old reading was for the wrong place
        changed += (e.get("weather"), e.get("weather_end")) != before
    if changed:
        shutil.copy(outage_diag.LOG_FILE, config.DATA_DIR / f"outage_log-before-rematch-{int(time.time())}.json")
        outage_diag._write(outage_diag.LOG_FILE, log)
    out(f"Weather matched again for {changed} of {len(mine)} logged outages.")
    return changed


def new_location_note(net_id):
    """Called the moment the Pi lands on a network: starts the weather log there straight away (no waiting for the
    15-minute timer) and says, in a sentence for the arrival message, what location it is using. Never includes
    coordinates, since that message goes out through push/email."""
    try:
        got = collect(net_id)
    except Exception as e:
        logging.error("Weather setup on arrival failed: %s", e)
        got = None
    if got and got[1] == "set manually":
        return "Weather is logged at the exact coordinates you set for this location."
    if got:
        return ("Weather logging has started here, using the area found from your internet connection. That can be miles from you "
                "(it often points at the provider's equipment). For exact readings run: netmon weather-set LAT LON")
    return ("Weather logging could not start yet (no internet, or the location could not be found); it retries every 15 minutes. "
            "For exact readings once it is up run: netmon weather-set LAT LON")


def main():
    config.setup_logging("weather")
    got = collect()
    if got:
        print(describe(got[0]), f"[{got[1]}]")


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "set":
        try:
            lat, lon = netsettings.parse_coords(" ".join(sys.argv[2:]) if len(sys.argv) != 4 else f"{sys.argv[2]}, {sys.argv[3]}")
        except ValueError as e:
            sys.exit(f"Those don't look like coordinates: {e}")
        netsettings.update(get_network_id(), {"coords": {"lat": lat, "lon": lon, "source": "typed"}})
        print(f"Weather location for {get_network_id()} set to {lat}, {lon}")
    elif len(sys.argv) == 2 and sys.argv[1] == "clear":
        netsettings.update(get_network_id(), {"coords": {"lat": None, "lon": None}})
        print("Back to locating by public IP address.")
    elif len(sys.argv) >= 2 and sys.argv[1] == "backfill":
        n = backfill(int(sys.argv[2]) if len(sys.argv) > 2 else 30)
        print(f"Added sunshine to {n} earlier readings.")
    elif len(sys.argv) >= 2 and sys.argv[1] == "gusts":
        for net, n in backfill_gusts(dry_run="--dry-run" in sys.argv).items():
            print(f"{net}: {'would add' if '--dry-run' in sys.argv else 'added'} gusts to {n} earlier readings.")
    elif len(sys.argv) >= 2 and sys.argv[1] == "history":
        args = sys.argv[2:]
        days = next((a for a in args if not a.startswith("--")), None)
        history(days, dry_run="--dry-run" in args, rematch_outages="--no-rematch" not in args)
    elif len(sys.argv) >= 2 and sys.argv[1] == "rematch":
        rematch(dry_run="--dry-run" in sys.argv)
    else:
        main()
