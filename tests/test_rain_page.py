"""The Rain and Wind page's figures: faults against rain, wind and gusts, apart from the sun and from long runs of outages."""
from datetime import datetime

import blipmon
import known_causes
import rain_page

DAY = datetime(2026, 12, 1).timestamp()                          # local midnight
at = lambda h, day=0: DAY + day * 86400 + h * 3600


def hour(h, day=0, rain=0, wind=5, sun=False, night=False, **more):
    return [{"time": int(at(h, day)) + i * 900, "solar_wm2": 350 if sun else 0, "direct_wm2": 600 if sun else 0, "is_day": 0 if night else 1, "cloud_pct": 95,
             "precip_mm": rain, "wind_kmh": wind, **more} for i in range(4)]


def build(weather, outages=(), drops=(), loss=(), known=()):
    return rain_page.build(weather, list(outages), list(drops), list(loss), known)


def test_each_quarter_hour_is_put_in_one_condition_and_the_sun_kept_apart():
    d = build(hour(8, rain=1, wind=30) + hour(9, wind=30) + hour(10, 1, rain=1) + hour(10, 2) + hour(11, 2, rain=1, wind=30, sun=True), drops=[at(8), at(8) + 5, at(11, 2)])
    # it still counts as rain in the hour after it stops: three more quarter hours
    assert d["slots"]["kind"] == ["both"] * 7 + ["wind"] + ["rain"] * 4 + ["neither"] * 4 + ["sun"] * 4
    assert (d["conditions"]["both"]["hours"], d["conditions"]["both"]["days"], d["conditions"]["both"]["drops"], d["conditions"]["sun"]["drops"]) == (1.8, 1, 1.1, 1.0)
    assert [b["hours"] for b in d["by_rain"]] == [1.2, 0.0, 1.5, 1.2]                             # rain in the hour before; none of the sunny hour


def test_missing_rain_or_wind_is_not_dry_or_calm():
    d = build(hour(8, rain=None) + hour(9, wind=None) + hour(10))
    assert d["slots"]["kind"] == [None] * 8 + ["neither"] * 4 and d["by_gust"][0]["hours"] == 0
    assert d["conditions"]["both"]["drops"] is None and d["same_hours"]["both"]["drops"] == {"times": None, "low": None, "high": None}


def test_bands_and_hours_since_the_rain():
    dry = [r for h in range(9, 24) for r in hour(h)]
    d = build(hour(8, rain=1, gust_kmh=60) + dry)
    assert [b["hours"] for b in d["by_wind"]] == [16.0, 0.0, 0.0, 0.0, 0.0]                       # 5 km/h is under 5 mph
    assert [b["hours"] for b in d["by_gust"]] == [0.0, 0.0, 0.0, 1.0]
    assert [b["hours"] for b in d["after_rain"]] == [1.8, 2.0, 3.0, 6.0, 3.2]                     # counted from the last wet quarter hour
    assert [b["hours"] for b in build(dry)["after_rain"]] == [0.0, 0.0, 0.0, 0.0, 3.0]            # no rain seen: unknown for the first 12 hours


def test_the_same_hours_are_compared():
    # a bad hour of the day (8) that is always wet and windy must not pass for an effect of the weather
    weather, drops = [], []
    for day in range(10):
        wet = day % 2 == 0
        weather += hour(8, day, rain=1, wind=30) + hour(14, day, rain=wet, wind=30 if wet else 5)
        drops += [at(8, day) + i for i in range(50)] + [at(14, day) + i for i in range(4 if wet else 2)]
    d = build(weather, drops=drops)
    assert d["conditions"]["both"]["drops"] > 10 * d["conditions"]["neither"]["drops"]
    assert d["same_hours"]["both"]["drops"] == {"times": 2.0, "low": 2.0, "high": 2.0}


def test_long_runs_are_on_the_maps_but_not_in_the_figures():
    weather = [r for h in range(0, 10) for r in hour(h, rain=1, wind=30, night=True)] + [r for h in range(0, 10) for r in hour(h, 1, night=True)]
    run = [at(1) + i * 600 for i in range(40)]                                                    # every 10 minutes for 6.5 hours
    d = build(weather, outages=[*run, at(9), at(9, 1)])
    assert d["long_runs"] == [{"start": int(run[0]), "end": int(run[-1])}] and sum(d["slots"]["outages"]) == 42 and sum(d["slots"]["run"]) == 27
    assert d["conditions"]["both"]["hours"] == 3.2 and d["conditions"]["both"]["outages"] == round(1 / 3.25, 2)
    assert d["same_hours"]["both"]["outages"]["times"] == 1.0 and d["with_long_runs"]["outages"]["times"] > 10
    assert build(weather, outages=[at(9)])["with_long_runs"] is None


def test_wet_and_windy_days_are_listed_with_sunny_faults_apart():
    d = build(hour(8, rain=1) + hour(9, sun=True) + hour(8, 1) + hour(8, 2, wind=33, gust_kmh=70), outages=[at(9)], drops=[at(8), at(9), at(9) + 1, at(8, 1)])
    assert [x["date"] for x in d["days"]] == ["2026-12-03", "2026-12-01"]
    assert (d["days"][0]["wind_kmh"], d["days"][0]["gust_kmh"], d["days"][1]["gust_kmh"]) == (33, 70, None)
    assert [x["rain_and_wind_hours"] for x in d["days"]] == [0, 0] and build(hour(8, rain=1, wind=33))["days"][0]["rain_and_wind_hours"] == 1.0
    assert {k: d["days"][1][k] for k in ("rain_mm", "drops", "drops_in_sun", "outages", "outages_in_sun", "sun_out_hours")} == {
        "rain_mm": 4, "drops": 1, "drops_in_sun": 2, "outages": 0, "outages_in_sun": 1, "sun_out_hours": 1.0}


def test_report_leaves_out_known_causes_and_adds_earlier_readings(monkeypatch):
    monkeypatch.setattr(blipmon, "load_blips", lambda ids, since: [])
    monkeypatch.setattr(known_causes, "load", lambda a, b: [{"start": at(9, 3), "end": at(10, 3), "reason": "moved it"}])
    monkeypatch.setattr(rain_page.netsetup, "move_for", lambda n: None)
    asked = []

    def query(sql):
        asked.append(sql)
        if "first(value)" in sql:
            return [{"time": at(0, 2), "v": 1}]
        return hour(8, 1, rain=1) + hour(8, 3) + hour(9, 3) if "FROM weather" in sql else []
    d = rain_page.report("net-a", "network_id = 'net-a'", 7, query, now=at(12, 3), earlier=["net-old"])
    assert d["earlier_included"] and d["earlier_until"] == at(0, 2) and len(d["slots"]["t"]) == 8 and len(d["known"]) == 1
    assert "gust_kmh" in asked[1] and "net-old" in asked[1]
    asked.clear()
    d = rain_page.report("net-a", "network_id = 'net-a'", 7, query, now=at(12, 3), earlier=["net-old"], include_earlier=False)
    assert d["earlier_until"] and not d["earlier_included"] and "net-old" not in asked[1]
