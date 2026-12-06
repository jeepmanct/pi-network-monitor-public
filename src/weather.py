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

Measurement `weather` (tagged network_id): temp_c, humidity_pct, precip_mm, wind_kmh, solar_wm2, direct_wm2, cloud_pct, is_day.
`weather.py backfill [days]` adds the sunshine fields to readings logged before they were collected.
"""
import json
import logging
import sys
import time

import requests

import config
import netsettings
from network_id import get_network_id

PLACE_FILE = config.state_file("weather_place.json")
GEO_REFRESH = 12 * 3600          # re-run the IP lookup this often (the Pi may have moved; a move also changes network_id)
MAX_AGE = 45 * 60                # a reading further than this from the moment in question is not described as "at the time"
API = "https://api.open-meteo.com/v1/forecast"
SUN_OUT_WM2 = 120                # direct beam at or above this is "sunshine" (WMO definition)
SUN_FIELDS = {"solar_wm2": "shortwave_radiation", "direct_wm2": "direct_normal_irradiance", "cloud_pct": "cloud_cover",
              "is_day": "is_day"}   # our name -> Open-Meteo's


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
                                  "current": ",".join(["temperature_2m", "relative_humidity_2m", "precipitation", "wind_speed_10m",
                                                      *SUN_FIELDS.values()])}, timeout=10)
    r.raise_for_status()
    cur = r.json()["current"]
    reading = {"temp_c": float(cur["temperature_2m"]), "humidity_pct": float(cur["relative_humidity_2m"]),
               "precip_mm": float(cur.get("precipitation") or 0), "wind_kmh": float(cur.get("wind_speed_10m") or 0)}
    reading.update({k: float(cur[v]) for k, v in SUN_FIELDS.items() if cur.get(v) is not None})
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
    else:
        main()
