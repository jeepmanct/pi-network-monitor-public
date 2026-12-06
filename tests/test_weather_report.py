"""The weather/outage check must not cry wolf: it needs enough data, and compares against hours of exposure."""
import random

import weather_report as wr

H = 3600
T0 = 1_800_000_000 // H * H


def hours(n, temp=lambda i: 20.0, hum=lambda i: 50.0, rain=lambda i: 0.0):
    return [{"time": T0 + i * H, "t": temp(i), "h": hum(i), "r": rain(i)} for i in range(n)]


def test_binomial_test_is_exact_and_sane():
    assert wr.binom_two_sided(0, 0, 0.3) == 1.0
    assert abs(wr.binom_two_sided(5, 10, 0.5) - 1.0) < 1e-9                      # exactly as expected
    assert wr.binom_two_sided(10, 10, 1 / 3) < 0.001                             # everything in one third: not chance
    assert 0.4 < wr.binom_two_sided(4, 10, 1 / 3) <= 1.0                         # 4 vs 3.3 expected: unremarkable


def test_tiny_p_values_are_not_printed_as_zero():
    assert wr.p_text(0.0) == wr.p_text(0.0009) == "p<0.001"
    assert wr.p_text(0.001) == "p=0.001" and wr.p_text(0.0234) == "p=0.023"


def test_only_the_bands_described_in_the_findings_are_marked_notable():
    temp = lambda i: 10.0 + (i % 24)
    hot = [i for i in range(24 * 14) if temp(i) >= 29][::5][:11]                  # one hot hour on each of 11 days or so
    rain = lambda i: 1.0 if i in hot else 0.0                                     # 11 rainy hours: too few to judge
    out = wr.analyse([T0 + i * H + 600 for i in hot], hours(24 * 14, temp=temp, rain=rain), 30)
    bands = {(f["name"], b["label"]): b for f in out["factors"] for b in f["bands"]}
    assert next(b for (name, label), b in bands.items() if name == "Temperature" and label.startswith("Warmest"))["notable"]
    wet = bands[("Rain", "Rainy hours")]
    assert wet["p"] < out["alpha"] and not wet.get("notable")
    assert not any("during rainy hours" in f for f in out["findings"])


def test_binomial_test_handles_thousands_of_events():
    assert abs(wr.binom_two_sided(2500, 5000, 0.5) - 1.0) < 1e-9
    assert 0.9 < wr.binom_two_sided(1667, 5000, 1 / 3) <= 1.0
    assert wr.binom_two_sided(2500, 5000, 1 / 3) < 1e-9 and wr.binom_two_sided(0, 5000, 1 / 3) < 1e-9
    # 5000 drops, all in the warmest hours: the whole analysis must get through, not overflow
    temp = lambda i: 10.0 + (i % 24)
    hot = [i for i in range(24 * 14) if temp(i) >= 29]
    out = wr.analyse([T0 + hot[i % len(hot)] * H + i % H for i in range(5000)], hours(24 * 14, temp=temp), 30)
    t = next(f for f in out["factors"] if f["name"] == "Temperature")
    assert out["matched"] == 5000 and t["bands"][2]["outages"] == 5000 and t["bands"][2]["p"] < 0.01


def test_too_few_outages_or_too_little_weather_says_so_instead_of_guessing():
    out = wr.analyse([T0 + 5 * H, T0 + 9 * H, T0 + 30 * H], hours(24 * 10), 30)
    assert not out["enough"] and "Too early" in out["findings"][0] and "at least 8 outages" in out["findings"][0]
    out = wr.analyse([T0 + i * 7 * H for i in range(10)], hours(24 * 3), 30)
    assert not out["enough"] and "at least a week" in out["findings"][0]
    assert wr.analyse([T0], [], 30)["findings"][0].startswith("No weather has been logged")


def test_outages_clustered_in_the_hottest_third_are_flagged():
    temp = lambda i: 10.0 + (i % 24)                                              # a daily cycle: 10..33 C
    hot_hours = [i for i in range(24 * 14) if temp(i) >= 29]
    outages = [T0 + i * H + 600 for i in hot_hours[::5][:12]]                     # 12 outages in the hottest hours, on different days
    out = wr.analyse(outages, hours(24 * 14, temp=temp), 30)
    assert out["enough"]
    t = next(f for f in out["factors"] if f["name"] == "Temperature")
    assert t["bands"][2]["outages"] == 12 and t["bands"][2]["p"] < 0.01
    assert any(f.startswith("Temperature:") and "12 of 12 outages" in f and "unlikely to be chance, even counting whole days and after allowing for" in f for f in out["findings"])
    assert "association, not a cause" in out["findings"][-1]


def test_outages_spread_like_the_weather_are_not_flagged():
    temp = lambda i: 10.0 + (i % 24)
    rng = random.Random(4)
    outages = [T0 + rng.randrange(24 * 14) * H + 300 for _ in range(40)]          # at random times, whatever the weather
    out = wr.analyse(outages, hours(24 * 14, temp=temp), 30)
    assert out["enough"] and out["matched"] == 40
    assert out["findings"][0].startswith("No clear link")                         # spread like the weather: nothing to report
    t = next(f for f in out["factors"] if f["name"] == "Temperature")
    assert sum(b["outages"] for b in t["bands"]) == 40 and sum(b["hours"] for b in t["bands"]) == 24 * 14


def test_hot_weather_alone_does_not_count_when_the_weather_is_always_hot():
    # Every hour is the same temperature: all outages land in one band, but that band is 100% of the time.
    out = wr.analyse([T0 + i * 20 * H for i in range(10)], hours(24 * 14, temp=lambda i: 30.0), 30)
    assert out["findings"][0].startswith("No clear link")


def test_rain_is_compared_against_how_often_it_rains():
    rain = lambda i: 1.0 if i % 10 == 0 else 0.0                                  # raining 10% of hours
    wet = [i for i in range(24 * 14) if i % 10 == 0]
    out = wr.analyse([T0 + i * H + 60 for i in wet[::3][:12]], hours(24 * 14, rain=rain), 30)      # spread over 12 days or so
    r = next(f for f in out["factors"] if f["name"] == "Rain")
    assert r["bands"][0]["label"] == "Rainy hours" and r["bands"][0]["outages"] == 12 and r["bands"][0]["p"] < 0.001


def test_an_outage_with_no_hourly_row_falls_back_to_the_reading_stored_with_it():
    far = T0 + 24 * 40 * H                                                         # outside the hourly data
    out = wr.analyse([far], hours(24 * 10), 90, fallback={far: {"temp_c": 25.0, "humidity_pct": 60.0, "precip_mm": 0}})
    assert out["matched"] == 1
    assert wr.analyse([far], hours(24 * 10), 90)["matched"] == 0


def test_report_reads_this_locations_log_and_ignores_old_outages():
    log = [{"start": "2026-11-14T15:00:00Z", "weather": {"temp_c": 20, "humidity_pct": 50, "precip_mm": 0}},
           {"start": "2025-01-01T00:00:00Z"}, {"start": "garbage"}]
    asked = []
    now = 1_794_000_000 + 40 * 86400                                               # late Dec 2026 -> only the Nov 2026 outage is in 90 days
    rep = wr.report(90, "net-x", query=lambda sql: asked.append(sql) or [], outage_log=log, now=now, blips=[])
    assert rep["outages"] == 1 and "network_id = 'net-x'" in asked[0] and "GROUP BY time(1h)" in asked[0]


def test_random_outages_rarely_raise_a_false_alarm():
    """With ~8 comparisons, an uncorrected 5% bar would flag chance patterns about 1 run in 10. It must stay near 1 in 20 or better."""
    temp = lambda i: 10.0 + (i % 24)
    hrs = hours(24 * 14, temp=temp, hum=lambda i: 40.0 + (i * 7) % 40, rain=lambda i: 1.0 if i % 9 == 0 else 0.0)
    alarms = 0
    for seed in range(200):
        rng = random.Random(seed)
        out = wr.analyse([T0 + rng.randrange(24 * 14) * H + 300 for _ in range(40)], hrs, 30)
        alarms += not out["findings"][0].startswith("No clear link")
    assert alarms <= 10                                                            # <= 5% of 200


def test_sunshine_is_compared_against_how_often_the_sun_is_out():
    rows = [dict(r, s=500.0 if 10 <= i % 24 < 16 else 0.0, d=600.0 if 10 <= i % 24 < 16 else 0.0,
                 day=1.0 if 7 <= i % 24 < 18 else 0.0) for i, r in enumerate(hours(24 * 14))]
    sunny = [i for i in range(24 * 14) if 10 <= i % 24 < 16]
    out = wr.analyse([T0 + i * H + 60 for i in sunny[::4][:20]], rows, 30)         # spread over most of the two weeks
    f = next(f for f in out["factors"] if f["name"] == "Sun")
    assert f["bands"][0]["label"] == "Sun out" and f["bands"][0]["outages"] == 20 and f["bands"][0]["p"] < 0.001


def test_weather_without_sunshine_adds_no_sun_factor():
    out = wr.analyse([T0 + 60], hours(24 * 10), 30)
    assert not any(f["name"].startswith("Sun") for f in out["factors"])


def _sun_days(kinds):
    """One entry per day: True = sunny. Daylight is 07:00-17:00 local."""
    from datetime import datetime, timedelta
    by_hour, noon = {}, []
    for i, sunny in enumerate(kinds):
        day = datetime(2026, 6, 1) + timedelta(days=i)
        for hour in range(7, 17):
            h = int(day.replace(hour=hour).timestamp()) // 3600
            by_hour[h] = {"t": 20.0, "h": 50.0, "d": 600.0 if sunny else 0.0, "day": 1.0}
        noon.append(day.replace(hour=12).timestamp())
    return by_hour, noon


def test_sunny_days_with_more_outages_are_found():
    by_hour, noon = _sun_days([True] * 5 + [False] * 5)
    out = wr.sunny_vs_cloudy([t for t in noon[:5] for _ in range(6)] + noon[5:], by_hour)
    assert out["groups"]["sunny"]["per_10h"] == 6.0 and out["groups"]["cloudy"]["per_10h"] == 1.0
    assert out["p"] < 0.05 and "unlikely to be chance" in out["finding"]


def test_one_bad_sunny_day_is_not_proof():
    by_hour, noon = _sun_days([True] * 5 + [False] * 5)
    out = wr.sunny_vs_cloudy([noon[0]] * 50, by_hour)
    assert out["p"] > 0.05 and "could easily be chance" in out["finding"]


def test_too_few_cloudy_days_and_today_is_left_out():
    from datetime import date
    by_hour, noon = _sun_days([True] * 5 + [False] * 2)
    out = wr.sunny_vs_cloudy(noon, by_hour, today=date(2026, 6, 7))
    assert not out["enough"] and out["p"] is None and "5 sunny and 1 cloudy" in out["finding"]


def test_short_drops_count_only_confirmed_ones_beyond_the_router_and_only_since_confirmation_began():
    start = 100
    blip = lambda i, **kw: dict({"t": T0 + i * H + 5, "target": "internet", "confirmed": True, "where": "isp"}, **kw)
    blips = [blip(start), blip(start + 30), blip(5, confirmed=None), blip(120, confirmed=False), blip(130, where="gateway"),
             blip(140, target="isp")]
    out = wr.short_drops(blips, hours(24 * 10), 30)
    assert out["outages"] == 2 and out["hours"] == 24 * 10 - start
    assert all("outage" not in f for f in out["findings"])
    assert wr.drop_summary(out)[0].startswith("Short drops (2 confirmed since")
    assert wr.short_drops([blip(1, confirmed=False)], hours(48), 30) is None and wr.drop_summary(None) == []


def test_day_level_test_counts_days_not_outages():
    assert wr.day_p([]) == 1.0 and wr.day_p([40.0]) == 1.0                        # one day is one coin toss, however big
    assert wr.day_p([1.0] * 10) == 2 / 2 ** 10                                    # exact: all ten days the same way
    assert wr.day_p([1.0] * 20) < 0.001                                           # sampled beyond EXACT_DAYS
    assert wr.day_p([1.0, -1.0] * 10) == 1.0


def test_a_burst_on_a_few_days_is_held_back():
    temp = lambda i: 10.0 + (i % 24)
    hot = [i for i in range(24 * 14) if temp(i) >= 29][:10]                       # two days only
    out = wr.analyse([T0 + h * H + k * 60 for h in hot for k in range(5)], hours(24 * 14, temp=temp), 30)
    t = next(f for f in out["factors"] if f["name"] == "Temperature")["bands"][2]
    assert t["p_events"] < out["alpha"] <= t["p"] == t["p_days"] and not t.get("notable")
    assert any(f.startswith("Held back:") for f in out["findings"])
    assert not any(f.startswith("Temperature:") for f in out["findings"])


def _sun_hours(days, temp, sun):
    """Hourly rows for 10:00-14:00 local on each day; temp and sun are functions of (day, hour)."""
    from datetime import datetime, timedelta
    by_hour = {}
    for i in range(days):
        for hour in range(10, 14):
            h = int((datetime(2026, 6, 1, hour) + timedelta(days=i)).timestamp()) // 3600
            by_hour[h] = {"t": temp(i, hour), "d": 600.0 if sun(i, hour) else 0.0, "day": 1.0}
    return by_hour


def test_sun_matters_at_the_same_temperature_and_time():
    by_hour = _sun_hours(14, lambda i, h: 20.0, lambda i, h: i % 2 == 0)
    times = [h * 3600 + 60 for h, r in by_hour.items() if r["d"]]
    out = wr.sun_at_same_temperature(times, by_hour)
    assert out["enough"] and out["sunny_outages"] == out["outages"] == 28 and out["expected"] == 14.0
    assert out["p"] < 0.05 and "unlikely to be chance" in out["finding"]


def test_warm_sunny_days_alone_are_not_credited_to_the_sun():
    # Sunny days are always warmer, so no sunny hour has a shaded hour of the same temperature to compare with.
    by_hour = _sun_hours(14, lambda i, h: 30.0 if i % 2 == 0 else 15.0, lambda i, h: i % 2 == 0)
    out = wr.sun_at_same_temperature([h * 3600 for h, r in by_hour.items() if r["d"]], by_hour)
    assert not out["enough"] and out["p"] is None and out["outages"] == 0 and "too early" in out["finding"]
    assert wr.sun_at_same_temperature([], {}) is None


def test_chart_rows_count_hours_and_outages_per_temperature_step_without_gaps():
    rows = [{"time": 0, "t": 0.0}, {"time": 3600, "t": 0.0}, {"time": 7200, "t": 10.0}]      # 32F, 32F, 50F
    out = wr.by_temperature([10, 20, 7300, 999999], {int(r["time"]) // 3600: r for r in rows})
    assert [r["from_f"] for r in out] == [30, 35, 40, 45, 50]
    assert (out[0]["hours"], out[0]["outages"], out[0]["per_hour"]) == (2, 2, 1.0)
    assert out[1]["per_hour"] is None and out[-1]["outages"] == 1 and out[0]["thin"]
    assert wr.by_temperature([10], {}) == []


def test_daily_chart_pairs_each_hours_temperature_with_the_outages_that_began_in_it():
    from datetime import datetime
    start = datetime(2026, 11, 20).timestamp()                                    # local midnight
    rows = {int(start + i * H) // 3600: {"t": 0.0 if i < 24 else 10.0} for i in range(30) if i != 3}
    days = wr.by_day([start + 2 * H + 60, start + 2 * H + 90, start + 3 * H, start - H], rows, start + 29 * H + 60)
    assert [d["date"] for d in days] == ["2026-11-20", "2026-11-21"]
    first, today = days
    assert (first["temp_f"][2], first["temp_f"][3], first["outages"][2], first["outages"][3]) == (32.0, None, 2, 1)
    assert today["temp_f"][5] == 50.0 and today["outages"][5] == 0 and today["outages"][6] is None     # not yet happened


def test_the_charts_cover_only_the_asked_period():
    out = wr.charts(7, "n1", query=lambda sql: hours(48), outage_log=[], now=T0 + 48 * H)
    assert set(out) == {"days", "by_temp", "daily", "sun_temp"} and out["by_temp"][0]["hours"] == 48


def test_sun_table_splits_finished_daylight_hours_by_sunlight_and_temperature():
    rows = {T0 // H + i: {"t": 0.0, "s": 400.0, "day": 1.0} for i in range(20)}    # 32 F, strong sun
    rows[T0 // H + 20] = {"t": 20.0, "s": 0.0, "day": 0.0}                          # night: left out
    rows[T0 // H + 21] = {"t": 20.0, "s": 50.0, "day": 1.0}                         # the hour still running: left out
    g = wr.sun_by_temperature([T0 + 60, T0 + 90, T0 + 20 * H, T0 + 21 * H], rows, T0 + 21 * H + 60)
    strong = g["rows"][2]["cells"][0]
    assert (g["hours"], strong["hours"], strong["outages"], strong["per_hour"], strong["thin"]) == (20, 20, 2, 0.1, False)
    assert g["rows"][0]["cells"][2] == {"hours": 0, "outages": 0, "per_hour": None, "thin": True}
