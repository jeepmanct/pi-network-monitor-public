"""Weather logging: conditions at each outage, without ever sending more than rounded coordinates."""
from datetime import datetime, timezone

import pytest

import netsettings
import outage_diag
import weather

NET = "net-test0001"
READING = {"temp_c": 30.0, "humidity_pct": 82.0, "precip_mm": 0.0, "wind_kmh": 5.0}


def test_describe_shows_both_units_and_only_notable_extras():
    assert weather.describe(READING) == "86°F (30°C), 82% humidity"
    wet = dict(READING, precip_mm=1.2, wind_kmh=48)
    assert "raining" in weather.describe(wet) and "30 mph" in weather.describe(wet)
    assert weather.describe(None) == ""


def test_fetch_sends_only_coordinates_rounded_to_about_a_kilometre(monkeypatch):
    seen = {}

    class R:
        def raise_for_status(self): pass
        def json(self): return {"current": {"temperature_2m": 21.5, "relative_humidity_2m": 60, "precipitation": 0.0, "wind_speed_10m": 9.1}}
    monkeypatch.setattr(weather.requests, "get", lambda url, params=None, **kw: seen.update(params=params) or R())
    assert weather.fetch(41.123456, -72.987654) == {"temp_c": 21.5, "humidity_pct": 60.0, "precip_mm": 0.0, "wind_kmh": 9.1}
    assert seen["params"]["latitude"] == 41.12 and seen["params"]["longitude"] == -72.99
    assert set(seen["params"]) == {"latitude", "longitude", "timezone", "current"}       # nothing else about the user


def test_manual_coordinates_beat_the_ip_lookup(register_networks):
    register_networks(NET)
    netsettings.update(NET, {"coords": {"lat": 40.5, "lon": -73.25}})
    assert weather.place(NET, geolocate=lambda: pytest.fail("should not look up the IP")) == (40.5, -73.25, "set manually")
    netsettings.update(NET, {"coords": {"lat": None, "lon": None}})
    assert weather.place(NET, geolocate=lambda: "41.0,-72.0")[:2] == (41.0, -72.0)


def test_bad_coordinates_are_rejected(register_networks):
    register_networks(NET)
    with pytest.raises(ValueError):
        netsettings.update(NET, {"coords": {"lat": 123, "lon": 10}})
    assert weather.place(NET, geolocate=lambda: "0,0") is None                           # (0,0) = geolocation gave up


def _rows(before=None, after=None):
    """Fake InfluxDB: answers the 'at or before' and 'after' queries with the given readings (seconds, temp)."""
    def query(sql):
        pick = before if "time <=" in sql.split("WHERE")[1].split("AND")[0] else after
        return [] if pick is None else [{"time": pick[0], "temp_c": pick[1], "humidity_pct": 80.0, "precip_mm": None, "wind_kmh": 5.0}]
    return query


def test_reading_near_picks_the_closest_reading_on_either_side():
    r = weather.reading_near(1000, NET, query=_rows(before=(1000 - 600, 30.0), after=(1000 + 120, 31.0)))
    assert r["temp_c"] == 31.0 and r["age_min"] == 2                                     # the one 2 min after beats the one 10 min before
    r = weather.reading_near(1000, NET, query=_rows(before=(1000 - 120, 30.0), after=(1000 + 600, 31.0)))
    assert r == {"temp_c": 30.0, "humidity_pct": 80.0, "precip_mm": 0, "wind_kmh": 5.0, "age_min": 2}
    assert weather.reading_near(1000, NET, query=_rows(after=(1000 + 60, 28.0)))["temp_c"] == 28.0   # only a later one exists
    assert weather.reading_near(1000, NET, query=_rows()) is None                        # nothing logged near it
    assert weather.reading_near(1000, NET, query=lambda sql: (_ for _ in ()).throw(OSError("db down"))) is None


def test_reading_near_only_looks_within_the_window_and_for_this_location():
    asked = []
    weather.reading_near(5000, NET, max_age=900, query=lambda sql: asked.append(sql) or [])
    assert len(asked) == 2 and all(f"network_id = '{NET}'" in q for q in asked)
    assert "time > 4100s" in asked[0] and "time <= 5900s" in asked[1]


def test_a_logged_outage_carries_the_weather_at_its_start_and_its_end(monkeypatch):
    start = datetime(2026, 11, 14, 15, 0, 0)                                            # naive UTC, as netcheck passes it
    end = datetime(2026, 11, 14, 15, 10, 0)
    asked = []
    monkeypatch.setattr(weather, "reading_near", lambda ts, nid=None, **kw: asked.append(ts) or dict(READING, temp_c=30.0 + len(asked), age_min=3))
    entry = outage_diag.finish(start, end, 600, network_id=NET)
    assert asked == [start.replace(tzinfo=timezone.utc).timestamp(), end.replace(tzinfo=timezone.utc).timestamp()]
    assert entry["weather"]["temp_c"] == 31.0 and entry["weather_end"]["temp_c"] == 32.0
    assert outage_diag.load_log(NET)[-1]["weather_end"]["humidity_pct"] == 82.0


def test_the_event_text_gives_one_weather_line_or_start_and_end():
    import netcheck
    same = {"weather": READING, "weather_end": dict(READING, temp_c=30.2)}
    assert netcheck.weather_note(same) == " Weather: 86\u00b0F (30\u00b0C), 82% humidity."
    changed = {"weather": READING, "weather_end": dict(READING, temp_c=20.0, humidity_pct=95.0)}
    note = netcheck.weather_note(changed)
    assert "at the start" in note and "at the end" in note and "95% humidity" in note
    assert netcheck.weather_note({"weather": READING}).endswith("humidity at the start.") and netcheck.weather_note({}) == ""


def test_a_fresh_reading_is_stored_the_moment_an_outage_ends(monkeypatch, tmp_path):
    import netcheck
    order = []
    monkeypatch.setattr(netcheck, "state_file", str(tmp_path / "down.txt"))
    open(netcheck.state_file, "w").write("2026-11-14T15:00:00")
    monkeypatch.setattr(netcheck, "ping", lambda **k: (True, 12.0))
    monkeypatch.setattr(netcheck, "report", lambda *a, **k: None)
    monkeypatch.setattr(netcheck.powerwatch, "startup_check", lambda: None)
    monkeypatch.setattr(netcheck.network_change, "check", lambda: None)
    monkeypatch.setattr(netcheck.weather, "collect", lambda *a, **k: order.append("collect"))
    monkeypatch.setattr(netcheck.outage_diag, "finish", lambda *a, **k: order.append("finish") or {"cause": "unknown", "summary": "", "weather": READING})
    monkeypatch.setattr(netcheck.events, "record", lambda *a, **k: None)
    monkeypatch.setattr(netcheck, "send_outage_alert", lambda *a, **k: None)
    netcheck.main()
    assert order == ["collect", "finish"]                                                # reading first, so the end of the outage has one


def test_an_outage_is_still_logged_when_the_weather_lookup_breaks(monkeypatch):
    monkeypatch.setattr(weather, "reading_near", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    entry = outage_diag.finish(datetime(2026, 11, 14, 16, 0), datetime(2026, 11, 14, 16, 5), 300, network_id=NET)
    assert entry["seconds"] == 300 and "weather" not in entry


def test_arriving_on_a_network_starts_the_weather_log_and_says_how_to_make_it_exact(monkeypatch):
    monkeypatch.setattr(weather, "collect", lambda net_id=None: (READING, "from the public IP address"))
    note = weather.new_location_note(NET)
    assert "netmon weather-set LAT LON" in note and "miles" in note
    monkeypatch.setattr(weather, "collect", lambda net_id=None: (READING, "set manually"))
    assert "exact coordinates you set" in weather.new_location_note(NET) and "LAT LON" not in weather.new_location_note(NET)
    monkeypatch.setattr(weather, "collect", lambda net_id=None: None)
    assert "retries every 15 minutes" in weather.new_location_note(NET)
    monkeypatch.setattr(weather, "collect", lambda net_id=None: (_ for _ in ()).throw(OSError("offline")))
    assert "could not start yet" in weather.new_location_note(NET)                       # never raises into the move announcement


def test_the_move_announcement_includes_the_weather_note_and_no_coordinates(monkeypatch, register_networks):
    import alerts
    import network_change
    register_networks("net-a", "net-b")
    sent = []
    monkeypatch.setattr(alerts, "deliver", lambda t, b, s, st=None: sent.append(b) or [])
    monkeypatch.setattr(weather, "collect", lambda net_id=None: ({**READING}, "from the public IP address"))
    monkeypatch.setattr(network_change, "get_network_id", lambda: "net-a")
    network_change.check()
    monkeypatch.setattr(network_change, "get_network_id", lambda: "net-b")
    network_change.check()
    assert "now on a network it hasn't seen before" in sent[-1]                          # still the arrival message...
    assert sent[-1].endswith("netmon weather-set LAT LON")                               # ...with the weather location appended


# ---------------------------------------------------------------- exact location from a phone / pasted link
@pytest.mark.parametrize("text,expected", [
    ("41.1234, -72.9876", (41.1234, -72.9876)),
    ("41.1234,-72.9876", (41.1234, -72.9876)),
    ("  41.1234 , -72.9876  ", (41.1234, -72.9876)),
    ("41.1234° N, 72.9876° W", (41.1234, -72.9876)),
    ("33.5 S 151.2 E", (-33.5, 151.2)),
    ("https://www.google.com/maps/@41.1234,-72.9876,17z", (41.1234, -72.9876)),
    ("https://www.google.com/maps/place/Home/data=!3m1!4b1!4m6!3m5!1s0x0:0x1!7e2!8m2!3d41.1234!4d-72.9876", (41.1234, -72.9876)),
    ("https://www.google.com/maps?q=41.1234,-72.9876", (41.1234, -72.9876)),
    ("https://www.google.com/maps?q=41.1234%2C-72.9876", (41.1234, -72.9876)),
    ("https://maps.apple.com/?ll=41.1234,-72.9876&q=Dropped%20Pin", (41.1234, -72.9876)),
    ("https://www.openstreetmap.org/#map=17/41.1234/-72.9876", (41.1234, -72.9876)),
])
def test_parse_coords_understands_what_you_can_copy_on_a_phone(text, expected):
    assert netsettings.parse_coords(text) == expected


@pytest.mark.parametrize("text", ["", "hello", "12, 5", "91.5, 20.1", "41.1, 200.5", "0.0, 0.0", "https://example.com/page?id=12"])
def test_parse_coords_rejects_things_that_are_not_a_place(text):
    with pytest.raises(ValueError):
        netsettings.parse_coords(text)


def test_pasted_phone_and_cleared_coordinates_round_trip(register_networks):
    register_networks(NET)
    c = netsettings.update(NET, {"coords": {"text": "https://maps.apple.com/?ll=41.5,-72.5"}})["coords"]
    assert (c["lat"], c["lon"], c["source"]) == (41.5, -72.5, "pasted")
    c = netsettings.update(NET, {"coords": {"lat": 41.6, "lon": -72.6, "source": "phone", "accuracy_m": 18.4}})["coords"]
    assert (c["lat"], c["source"], c["accuracy_m"]) == (41.6, "phone", 18)
    assert weather.place(NET, geolocate=lambda: pytest.fail("manual coordinates must win"))[:2] == (41.6, -72.6)
    c = netsettings.update(NET, {"coords": {"lat": None, "lon": None}})["coords"]
    assert c == {"lat": None, "lon": None, "source": None, "accuracy_m": None}
    with pytest.raises(ValueError):
        netsettings.update(NET, {"coords": {"text": "nowhere"}})
    with pytest.raises(ValueError):
        netsettings.update(NET, {"coords": {"lat": 95, "lon": 10}})


def test_sun_state_uses_the_direct_beam_and_daylight():
    assert weather.sun_state(500, 1) == "sun out" and weather.sun_state(20, 1) == "no direct sun"
    assert weather.sun_state(0, 0) == "night" and weather.sun_state(None, 1) is None
    assert "sun out (640 W/m²)" in weather.describe(dict(READING, direct_wm2=700, solar_wm2=640, is_day=1))


def test_backfill_adds_sunshine_to_the_same_point_only_where_missing(register_networks):
    register_networks(NET)
    netsettings.update(NET, {"coords": {"lat": 40.5, "lon": -73.25}})
    t = 1_800_000_000 // 900 * 900
    ns = t * 10**9 + 123456789
    rows = [{"time": ns, "temp_c": 5.0, "direct_wm2": None, "host": "pi"},
            {"time": ns + 1, "temp_c": 5.0, "direct_wm2": 300.0, "host": "pi"}]
    sun = {"solar_wm2": 400.0, "direct_wm2": 600.0, "cloud_pct": 10.0, "is_day": 1.0}
    sent = []
    assert weather.backfill(7, NET, query=lambda q: rows, history=lambda *a: {t + 900: sun}, write=sent.append) == 1
    assert sent[0].startswith(f"weather,host=pi,network_id={NET} solar_wm2=400.0") and sent[0].endswith(f" {ns}")


def test_gusts_are_added_to_old_readings_without_touching_anything_else(monkeypatch):
    T = 1796914800                                                                        # a quarter hour
    rows = {"net-a": [{"time": T * 10**9, "temp_c": 5, "gust_kmh": None, "host": "pi"}, {"time": T * 10**9 + 7, "temp_c": 5, "gust_kmh": None, "host": "pi"},
                      {"time": (T + 900) * 10**9, "temp_c": 5, "gust_kmh": 3.0, "host": "pi"}],
            "net-old": [{"time": (T - 86400) * 10**9, "temp_c": 5, "gust_kmh": None, "host": "old"}]}
    monkeypatch.setattr(weather, "place", lambda net: (41.0, -72.0, "set manually"))
    asked, written = [], []

    def run(**kw):
        return weather.backfill_gusts("net-a", ids=list(rows), query=lambda sql: next(v for k, v in rows.items() if f"'{k}'" in sql), now=T + 1000,
                                      history=lambda lat, lon, days: asked.append(days) or {T: 20.0, T + 900: 30.0}, write=written.append, **kw)
    assert run(dry_run=True) == {"net-a": 2, "net-old": 0} and not written
    assert run() == {"net-a": 2, "net-old": 0} and asked == [3, 3]                        # the old one is not in the service's answer
    assert "".join(written).strip().split("\n") == [f"weather,host=pi,network_id=net-a gust_kmh=20.0 {T * 10**9}", f"weather,host=pi,network_id=net-a gust_kmh=30.0 {T * 10**9 + 7}"]
    monkeypatch.setattr(weather, "place", lambda net: None)
    assert run() == {}


def test_a_reading_has_the_gust_when_the_service_gives_one(monkeypatch):
    class R:
        def raise_for_status(self): pass
        def json(self): return {"current": {"temperature_2m": 1, "relative_humidity_2m": 60, "precipitation": 0, "wind_speed_10m": 9, "wind_gusts_10m": 31}}
    monkeypatch.setattr(weather.requests, "get", lambda *a, **kw: R())
    assert weather.fetch(41, -72)["gust_kmh"] == 31.0
