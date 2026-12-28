"""Outages and short drops against sunlight: rates per hour of each condition, for the Graphs page and the case file."""
from datetime import datetime

import blipmon
import casechecks
import casefile
import graphs
import known_causes
import pdfutil
import pytest
import sun_drops

NET = "net-test0001"
DAY = datetime(2026, 12, 10).timestamp()                          # local midnight
at = lambda h, day=0: DAY + day * 86400 + h * 3600


def wx(t, solar, direct, is_day=1):
    return {"time": int(t), "solar_wm2": solar, "direct_wm2": direct, "is_day": is_day}


@pytest.fixture
def two_days():
    """8:00 to 16:00 on two days: the first sunny, the second overcast, plus an hour of night after the first."""
    rows = [wx(at(8) + i * 900, 350, 600) for i in range(32)] + [wx(at(8, 1) + i * 900, 40, 0) for i in range(32)]
    return rows + [wx(at(20) + i * 900, 0, 0, 0) for i in range(4)]


def test_rates_count_the_time_spent_in_each_condition(two_days):
    rows = sun_drops.readings(two_days)
    s = sun_drops.slots(rows, [at(9)], [at(9) + 5, at(9) + 9, at(10), at(11), at(9, 1), at(3)])      # 3:00 has no reading: not counted
    t = {r["label"]: r for r in sun_drops.table(s)["by_condition"]}
    assert (t["Sun out"]["hours"], t["Sun out"]["drops"], t["Sun out"]["drops_per_hour"], t["Sun out"]["outages"]) == (8, 4, 0.5, 1)
    assert (t["No direct sun"]["drops"], t["No direct sun"]["drops_per_hour"]) == (1, 0.1)
    assert t["Night"]["hours"] == 1 and t["Night"]["little_data"] and not t["Sun out"]["little_data"]
    assert [r["label"] for r in sun_drops.table(s)["by_strength"]] == ["Under 50 W/m²", "300 W/m² or more"]


def test_the_same_hours_are_compared_so_a_time_of_day_pattern_is_not_the_sun(two_days):
    rows = sun_drops.readings(two_days)
    twice = [at(9), at(9) + 60, at(9, 1)]
    assert sun_drops.same_hour_ratio(sun_drops.slots(rows, [], twice)) == 2.0
    # sunny mornings, dull afternoons and drops only in the morning: no hour has both, so nothing can be said
    split = sun_drops.readings([wx(at(9), 300, 500), wx(at(15), 20, 0)])
    assert sun_drops.same_hour_ratio(sun_drops.slots(split, [], [at(9)])) is None


def test_a_period_with_a_known_cause_loses_its_drops_and_its_time(two_days):
    rows = sun_drops.readings(two_days)
    known = [{"id": "a", "start": at(9), "end": at(10), "reason": "x"}]
    sun = sun_drops.table(sun_drops.slots(rows, [], [at(9) + 5, at(11)], known))["by_condition"][0]
    assert sun["hours"] == 7 and sun["drops"] == 1
    assert sum(sun_drops.over_time(rows, [at(9) + 5, at(11)], 900, known)["sun out"]) == 1


def test_daily_bars_and_running_averages(two_days):
    d = sun_drops.daily(sun_drops.slots(sun_drops.readings(two_days), [], [at(9), at(10), at(9, 1)] + [at(11)] * 6))
    assert d["sun"] == [1.0, None] and d["other"] == [None, 0.1]                # a condition that did not occur has no bar, not a zero
    assert d["sun_avg"] == [1.0, 1.0] and d["other_avg"] == [None, 0.1]         # and the average carries on
    assert [datetime.fromtimestamp(t).hour for t in d["t"]] == [12, 12]


def test_drops_over_time_are_coloured_by_the_sun_at_that_moment(two_days):
    d = sun_drops.over_time(sun_drops.readings(two_days), [at(9) + 100, at(20) + 60, at(3)], 3600)
    assert sum(d["sun out"]) == 1 and sum(d["night"]) == 1 and sum(d["no direct sun"]) == 0
    assert d["solar"][0] == 350 and len(d["t"]) == len(d["solar"]) == len(d["night"])


def blip(t, **kw):
    return {"t": t, "seconds": 3, "target": "internet", "network_id": NET, "confirmed": True, **kw}


def test_graphs_have_the_three_charts_for_one_location_and_none_for_all(two_days):
    query = lambda sql: [({}, two_days)] if "direct_wm2, is_day" in sql else []
    drops = lambda since: [blip(at(9)), blip(at(9), target="gateway"), blip(at(9), confirmed=False)]
    get = lambda where: {p["id"]: p for p in graphs.data(1, where, query, [], now=at(20, 1), drops=drops)["panels"]}
    got = get(f"network_id = '{NET}'")
    assert got["sunbands"]["rows"]["by_condition"][0]["drops"] == 1             # only confirmed internet drops
    assert len(got["sunrate"]["t"]) == 2 and got["sunrate"]["from"] == at(8)    # looks back further than the range chosen
    assert min(got["sundrops"]["t"]) >= at(20, 0) - 900 and got["sundrops"]["step"] == 900
    everywhere = get(None)
    assert not any(everywhere[i]["series"] or everywhere[i].get("rows") for i in ("sundrops", "sunrate", "sunbands"))


def test_case_file_table_looks_back_a_month_and_reaches_the_pdf(two_days, monkeypatch):
    asked = []

    def query(sql):
        asked.append(sql)
        return two_days if "FROM weather" in sql else [{"time": at(9) + 60, "value": 60}]
    monkeypatch.setattr(blipmon, "load_blips", lambda nid, since: [blip(at(9)), blip(at(9) + 9), blip(at(9, 1)), blip(at(23, 3))])
    monkeypatch.setattr(known_causes, "load", lambda *a: [])
    end = at(20, 1)
    c = sun_drops.case_table(NET, end - 86400, end, query)
    assert f"time > {int(end - 30 * 86400)}s" in asked[0] and c["from"] == "2026-12-10 08:00"
    assert c["by_condition"][0]["drops"] == 2 and c["by_condition"][0]["outages"] == 1 and c["same_hours_drops_times_as_frequent_in_sun"] == 2.0
    assert sun_drops.case_table(NET, end - 86400, end, lambda sql: []) is None
    empty = {"per_server": [], "web": [], "other_checks": [], "equipment": [], "link_changes": []}
    made = casechecks.sections(pdfutil.Kit(), {**empty, "sunlight": c})
    assert list(made) == ["Sunlight and drops"] and "2.0 times as frequent" in made["Sunlight and drops"][1].text
    assert ("ours", "check:Sunlight and drops") in casefile.LAYOUT
