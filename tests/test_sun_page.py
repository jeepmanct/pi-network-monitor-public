"""The Sun and Drops page's figures: drops, outages and packet loss against sunlight and cloud."""
from datetime import datetime

import blipmon
import known_causes
import pytest
import sun_page

DAY = datetime(2026, 12, 10).timestamp()                          # local midnight
at = lambda h, day=0: DAY + day * 86400 + h * 3600


def wx(t, solar, direct, cloud, is_day=1):
    return {"time": int(t), "solar_wm2": solar, "direct_wm2": direct, "is_day": is_day, "cloud_pct": cloud}


def hour(h, day, sunny, dark=False):
    return [wx(at(h, day) + i * 900, 0 if dark else 350 if sunny else 40, 600 if sunny and not dark else 0, 5 if sunny else 95, 0 if dark else 1) for i in range(4)]


def test_rates_by_sun_by_cloud_and_by_hour():
    weather = hour(9, 0, True) + hour(9, 1, False) + hour(22, 0, True, dark=True)
    d = sun_page.build(weather, [at(9)], [at(9), at(9) + 60, at(9, 1)], [(at(9), 10), (at(9) + 300, 20), (at(9, 1), 0)])
    assert d["conditions"]["sun"] == {"hours": 1.0, "little_data": True, "drops": 2.0, "outages": 1.0, "loss": 15.0}
    assert (d["conditions"]["other"]["drops"], d["conditions"]["other"]["loss"]) == (1.0, 0.0)
    assert d["conditions"]["night"]["loss"] is None                                      # not measured is not the same as none lost
    assert [b["hours"] for b in d["by_sun"]] == [1.0, 0.0, 0.0, 1.0] and d["by_sun"][1]["drops"] is None
    assert [b["hours"] for b in d["by_cloud"]["day"]] == [1.0, 0.0, 0.0, 1.0]            # a clear night is kept apart from a clear day
    assert [b["hours"] for b in d["by_cloud"]["night"]] == [1.0, 0.0, 0.0, 0.0]
    assert [(h["hour"], h["sun"]["drops"], h["other"]["drops"]) for h in d["by_hour"]] == [(9, 2.0, 1.0)]
    assert d["same_hours"]["drops"] == {"times": 2.0, "low": None, "high": None}         # two days cannot give a range
    s = d["slots"]
    assert len({len(v) for v in s.values()}) == 1 and set(s["state"]) == {"sun", "other", "night"} and s["loss"][:2] == [15.0, None]


@pytest.mark.parametrize("cloud, band", [(0, 0), (20, 0), (21, 1), (50, 1), (80, 2), (81, 3), (100, 3)])
def test_cloud_bands_end_where_their_labels_say(cloud, band):
    day = sun_page.build([wx(at(12), 100, 0, cloud)], [], [], [])["by_cloud"]["day"]
    assert [i for i, b in enumerate(day) if b["hours"]] == [band]


def test_the_range_needs_a_week_and_holds_the_figure():
    weather, drops = [], []
    for day in range(10):
        weather += hour(9, day, day % 2 == 0)
        drops += [at(9, day) + i for i in range(6 + day if day % 2 == 0 else 2)]
    d = sun_page.build(weather, [], drops, [])
    same = d["same_hours"]["drops"]
    assert same["times"] == 5.0 and 1 < same["low"] <= 5.0 <= same["high"]
    assert same == sun_page.build(weather, [], drops, [])["same_hours"]["drops"]          # the same data gives the same answer
    assert d["same_hours"]["outages"]["times"] is None and d["same_hours"]["loss"]["times"] is None


def test_a_time_of_day_pattern_is_not_taken_for_the_sun():
    weather = [r for day in range(8) for r in hour(9, day, True) + hour(15, day, False)]
    assert sun_page.build(weather, [], [at(9, day) for day in range(8)], [])["same_hours"]["drops"]["times"] is None


def test_report_reads_one_place_and_leaves_out_known_causes(monkeypatch):
    asked = []

    def query(sql):
        asked.append(sql)
        if "FROM weather" in sql:
            return hour(9, 0, True) + hour(10, 0, True)
        return [{"time": at(9) + 100, "value": 40}] if "outage" in sql else [{"time": at(10), "value": 5}, {"time": at(10) + 300, "value": None}]
    monkeypatch.setattr(blipmon, "load_blips", lambda net, since: [{"t": at(h), "target": "internet", "confirmed": True, "seconds": 3} for h in (9, 10)])
    monkeypatch.setattr(blipmon, "trusted", lambda b: True)
    monkeypatch.setattr(known_causes, "load", lambda a, b: [{"id": "x", "start": at(9), "end": at(10), "reason": "private words"}])
    d = sun_page.report("net-a", "network_id = 'net-a'", 7, query, now=at(12))
    assert all("network_id = 'net-a'" in q for q in asked) and len(asked) == 4
    assert d["conditions"]["sun"] == {"hours": 1.0, "little_data": True, "drops": 1.0, "outages": 0.0, "loss": 5.0}
    assert d["known"] == [{"start": int(at(9)), "end": int(at(10))}]                      # when, not why: shared pages show this too


def test_nothing_recorded_yet():
    d = sun_page.build([], [], [], [])
    assert d["slots"]["t"] == [] and d["conditions"]["sun"]["drops"] is None and d["by_hour"] == []


def test_earlier_connections_are_included_unless_left_out(monkeypatch):
    asked = []

    def query(sql):
        asked.append(sql)
        return [{"time": at(9, 1), "v": 0}] if "first(" in sql else hour(9, 0, True) if "FROM weather" in sql else []
    seen = []
    monkeypatch.setattr(blipmon, "load_blips", lambda ids, since: seen.append(ids) or [])
    monkeypatch.setattr(known_causes, "load", lambda a, b: [])
    monkeypatch.setattr(sun_page.netsetup, "move_for", lambda n: True)
    get = lambda days, **kw: sun_page.report("net-a", "network_id = 'net-a'", days, query, now=at(12, 1), earlier=["net-b"], **kw)
    d = get(7)
    assert d["earlier_until"] == int(at(9, 1)) and d["earlier_included"] and d["behind_router"] and seen[-1] == ["net-a", "net-b"]
    assert "(network_id = 'net-a' OR (network_id = 'net-b'))" in asked[-1]
    d = get(7, include_earlier=False)
    assert d["earlier_until"] and not d["earlier_included"] and seen[-1] == "net-a" and "net-b" not in asked[-1]
    assert get(0.05)["earlier_until"] is None and seen[-1] == "net-a"                    # a range that starts after the change needs none


def test_sun_under_heavy_cloud_is_flagged_and_shown_both_ways():
    weather, drops = [], []
    for day in range(10):
        weather += hour(9, day, day % 2 == 0)
        drops += [at(9, day) + i for i in range(8 if day % 2 == 0 else 2)]
    assert sun_page.build(weather, [], drops, [])["without_doubtful_sun"] is None          # nothing to flag
    assert not any(sun_page.build(weather, [], drops, [])["slots"]["doubt"])               # overcast without sun is no conflict
    for r in weather[:4]:
        r["cloud_pct"] = 99                                                               # the first sunny hour, now under heavy cloud
    drops = drops[8:]                                                                     # and quiet
    d = sun_page.build(weather, [], drops, [])
    w = d["without_doubtful_sun"]
    assert d["slots"]["doubt"][:5] == [True] * 4 + [False] and sum(d["slots"]["doubt"]) == 4
    assert w["hours"] == 1.0 and d["conditions"]["sun"]["hours"] == 5.0 and w["conditions"]["sun"]["hours"] == 4.0
    assert d["same_hours"]["drops"]["times"] == 3.2 and w["same_hours"]["drops"]["times"] == 4.0
    weather[0]["cloud_pct"] = 80
    assert sum(sun_page.build(weather, [], drops, [])["slots"]["doubt"]) == 3
    assert sun_page.build(weather, [], drops, [], doubt=False)["without_doubtful_sun"] is None


@pytest.mark.parametrize("state, cloud, layers, kind, doubt", [
    ("sun out", 98, (0, 10, 98), "thin", False), ("sun out", 95, (60, 0, 95), "broken", True), ("sun out", 60, (60, 0, 0), "broken", False),
    ("sun out", 100, (100, 0, 0), "solid", True), ("sun out", 99, (0, 99, 99), "solid", True), ("sun out", 99, None, "unknown", True),
    ("sun out", 50, (50, 0, 0), None, False), ("no direct sun", 100, (100, 100, 0), None, False)])
def test_what_the_sun_came_through(state, cloud, layers, kind, doubt):
    row = {**wx(at(12), 300, 600 if state == "sun out" else 0, cloud), "layers": layers}
    slots = sun_page.build([row], [], [], [])["slots"]
    assert (slots["through"], slots["doubt"]) == ([kind], [doubt])


def test_layers_are_matched_by_the_hour_and_not_needed(monkeypatch):
    monkeypatch.setattr(blipmon, "load_blips", lambda net, since: [])
    monkeypatch.setattr(known_causes, "load", lambda a, b: [])

    def query(sql, broken=False):
        if "cloud_layers" in sql:
            if broken:
                raise OSError("no")
            return [{"time": at(9), "low_pct": 0, "mid_pct": 5, "high_pct": 95}]
        return [{**r, "cloud_pct": 95} for r in hour(9, 0, True) + hour(10, 0, True)] if "FROM weather" in sql else []
    assert sun_page.report("net-a", "network_id = 'net-a'", 7, query, now=at(12))["slots"]["through"] == ["thin"] * 4 + ["unknown"] * 4
    assert sun_page.report("net-a", "network_id = 'net-a'", 7, lambda s: query(s, True), now=at(12))["slots"]["through"] == ["unknown"] * 8


def test_rain_and_wind_are_passed_on_for_the_day_chart():
    rows = [{**wx(at(12), 40, 0, 95), "precip_mm": 0.6, "wind_kmh": 30}, {**wx(at(12) + 60, 40, 0, 95), "precip_mm": 9, "wind_kmh": 9}, wx(at(13), 40, 0, 95)]
    slots = sun_page.build(rows, [], [], [])["slots"]
    assert (slots["rain"], slots["wind"]) == ([0.6, None], [30, None])      # the first reading of a quarter hour counts; missing is not zero
