"""Sunrise/sunset logging and the full weather history, which replaces readings taken for the wrong place."""
import json

import pytest

import config
import graphs
import netsettings
import outage_diag
import weather

NET = "net-test0001"
DAY = 1_798_347_600                     # a local midnight (05:00 UTC)
SUN = {"time": [DAY, DAY + 86400], "sunrise": [DAY + 25200, DAY + 86400 + 25260], "sunset": [DAY + 59400, DAY + 86400 + 59460]}


class R:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self.payload


@pytest.fixture
def located(register_networks):
    register_networks(NET)
    netsettings.update(NET, {"coords": {"lat": 10.2349, "lon": -20.1106}})


def test_sun_days_and_their_line():
    days = weather.sun_days(dict(SUN, sunrise=[SUN["sunrise"][0], None]))      # a day without a sunrise is left out
    assert days == {DAY: {"sunrise_ts": DAY + 25200.0, "sunset_ts": DAY + 59400.0, "daylight_h": 9.5}}
    line = weather.sun_line(DAY, days[DAY], NET)
    assert line.startswith(f"sun_times,host={config.HOSTNAME},network_id={NET} sunrise_ts=") and line.endswith(f" {DAY * 10**9}")


def test_sun_times_are_logged_once_a_day(monkeypatch):
    asked, sent = [], []
    monkeypatch.setattr(weather, "_get", lambda url, lat, lon, **p: asked.append(p) or {"daily": SUN})
    assert weather.log_sun_times(NET, 10.23, -20.11, now=DAY, write=sent.append) == 2
    assert weather.log_sun_times(NET, 10.23, -20.11, now=DAY + 3600, write=sent.append) == 0
    assert len(asked) == 1 and asked[0]["daily"] == "sunrise,sunset" and len(sent[0].splitlines()) == 2
    assert weather.log_sun_times(NET, 10.23, -20.11, now=DAY + 86400, write=sent.append) == 2       # the next day


def test_history_is_hourly_from_the_archive_and_every_15_minutes_recently(monkeypatch):
    now = DAY + 100 * 86400
    split = now - weather.RECENT_DAYS * 86400
    seen = {}

    def get(url, params=None, **kw):
        seen[url] = params
        if "archive" in url:
            t = [split - 7200, split - 3600, split]                                   # the last one is the recent part's
            return R({"hourly": {"time": t, "temperature_2m": [1, None, 3], "relative_humidity_2m": [80, 80, 80],
                                 "shortwave_radiation": [0, 0, 0]}, "daily": SUN})
        t = [split, split + 900, now + 900]                                           # past now is a forecast: dropped
        return R({"minutely_15": {"time": t, "temperature_2m": [5, 6, 7], "relative_humidity_2m": [70, 70, 70], "is_day": [1, 1, 1]},
                  "daily": {"time": [], "sunrise": [], "sunset": []}})
    monkeypatch.setattr(weather.requests, "get", get)
    readings, sun = weather.fetch_history(10.2349, -20.1106, now - 95 * 86400, now)
    assert sorted(readings) == [split - 7200, split, split + 900]                     # the hour with no temperature is skipped
    assert readings[split]["temp_c"] == 5.0 and readings[split - 7200]["is_day"] == 0 # the archive has no is_day: worked out from the sun
    archive, recent = seen[weather.ARCHIVE_API], seen[weather.API]
    assert "is_day" not in archive["hourly"] and archive["latitude"] == 10.23 and archive["longitude"] == -20.11
    assert recent["past_days"] == 92 and "minutely_15" in recent and "start_date" not in recent


def _old_rows():
    return [{"time": (DAY + 600) * 10**9 + 5, "host": "pi", "network_id": NET, "temp_c": 2.5, "humidity_pct": 90, "is_day": 0, "cloud_pct": None}]


def _store(sql):
    if "first(" in sql:
        return [{"time": DAY * 10**9}]
    return _old_rows() if sql.startswith("SELECT *") else []


NEW = {DAY + 900: {"temp_c": 1.0, "humidity_pct": 85.0}, DAY + 1800: {"temp_c": 1.5, "humidity_pct": 84.0}}


def test_a_dry_run_says_what_would_change_and_changes_nothing(located):
    said = []
    fail = lambda *a: pytest.fail("a dry run must not change anything")
    s = weather.history(None, NET, dry_run=True, now=DAY + 3600, query=_store, fetch=lambda *a: (NEW, {DAY: {"sunrise_ts": 1.0}}),
                        write=fail, run=fail, out=said.append)
    assert s["from"] == DAY and s["to"] == DAY + 1800 and s["old_rows"] == 1 and s["new_rows"] == 2
    assert "Would replace" in said[0] and "10.2349" in said[0] and not list(config.DATA_DIR.glob("weather-backup-*"))


def test_history_backs_up_then_deletes_then_writes(located):
    order, sent = [], []
    s = weather.history("1", NET, rematch_outages=False, now=DAY + 3600, query=_store,
                        fetch=lambda lat, lon, start, now: (NEW, {DAY: {"sunrise_ts": 1.0, "sunset_ts": 2.0, "daylight_h": 0.0}}),
                        write=lambda body: order.append("write") or sent.append(body), run=lambda sql: order.append(sql), out=lambda m: None)
    start = DAY + 3600 - 86400
    assert order[0] == f"DELETE FROM weather WHERE network_id = '{NET}' AND time >= {start}s AND time <= {DAY + 1800}s"
    assert order[1:] == ["write", "write"]
    backup = open(s["backup"]).read()
    assert backup.strip() == f"weather,host=pi,network_id={NET} temp_c=2.5,humidity_pct=90,is_day=0 {(DAY + 600) * 10**9 + 5}"
    assert sent[0].splitlines()[0] == f"weather,host={config.HOSTNAME},network_id={NET} temp_c=1.0,humidity_pct=85.0 {(DAY + 900) * 10**9}"
    assert sent[1].startswith("sun_times,")


def test_history_needs_coordinates_set_by_hand(register_networks):
    register_networks(NET)
    said = []
    assert weather.history(None, NET, query=lambda q: pytest.fail("nothing to fetch for"), out=said.append) is None
    assert "weather-set" in said[0]


def test_a_failed_write_says_how_to_put_the_old_readings_back(located):
    said = []
    with pytest.raises(OSError):
        weather.history("1", NET, now=DAY + 3600, query=_store, fetch=lambda *a: (NEW, {}), run=lambda sql: None,
                        write=lambda body: (_ for _ in ()).throw(OSError("influx down")), out=said.append)
    assert "--data-binary @" in said[-1]


def test_rematch_gives_each_outage_the_corrected_weather(located):
    log = [{"network_id": NET, "start": "2026-12-01T15:00:00Z", "end": "2026-12-01T15:10:00Z", "weather": {"temp_c": 20.0}},
           {"network_id": NET, "start": "2026-12-02T15:00:00Z", "end": "2026-12-02T15:05:00Z", "weather": {"temp_c": 21.0},
            "weather_end": {"temp_c": 21.0}},
           {"network_id": "net-other", "start": "2026-12-01T15:00:00Z", "end": "2026-12-01T15:10:00Z", "weather": {"temp_c": 9.0}}]
    outage_diag._write(outage_diag.LOG_FILE, log)
    first_start = 1796137200                                        # 2026-12-01T15:00:00Z
    near = lambda ts, nid: {"temp_c": 3.0, "humidity_pct": 70.0} if int(ts) in (first_start, first_start + 600) else None
    assert weather.rematch(NET, near=near, out=lambda m: None) == 2
    after = json.load(open(outage_diag.LOG_FILE))
    assert after[0]["weather"]["temp_c"] == 3.0 and after[0]["weather_end"]["temp_c"] == 3.0
    assert "weather" not in after[1] and "weather_end" not in after[1]          # no reading for the right place: the wrong one goes
    assert after[2]["weather"]["temp_c"] == 9.0                                 # another location is left alone
    assert list(config.DATA_DIR.glob("outage_log-before-rematch-*.json"))


def test_graphs_shade_the_night_and_count_outages_per_hour_or_day():
    def query(sql):
        if '"sun_times"' in sql and "sunrise_ts" in sql:
            return [({}, [{"time": DAY, "sunrise_ts": DAY + 25200, "sunset_ts": DAY + 59400}])]
        return []
    out = graphs.data(1, None, query, [], now=DAY + 86400)
    assert out["night"] == [[DAY, DAY + 25200], [DAY + 59400, DAY + 86400]]
    temp = next(p for p in out["panels"] if p["id"] == "temp")
    assert temp["night"] and temp["section"] == "Weather and sun"
    assert {"solar", "cloud", "daylight", "outagecount"} <= {p["id"] for p in out["panels"]}
    steps = lambda days: next(p for p in graphs.data(days, None, lambda q: [], [], now=10**9)["panels"] if p["id"] == "outagecount")["step"]
    assert (steps(1), steps(7), steps(30)) == (3600, 3600, 86400)
    assert graphs.night_spans(0, 10, None, lambda q: (_ for _ in ()).throw(OSError("down"))) == []
