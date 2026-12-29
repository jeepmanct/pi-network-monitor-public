"""The case file's rain and wind pages and the check they ask for."""
import re
from datetime import datetime

import blipmon
import casechecks
import casefile
import known_causes
import pdfutil
import pytest
import rain_case

NET = "net-test0001"
DAY = datetime(2026, 12, 1).timestamp()
at = lambda h, day=0: DAY + day * 86400 + h * 3600
EMPTY = {"per_server": [], "web": [], "other_checks": [], "equipment": [], "link_changes": []}


@pytest.fixture
def gather(monkeypatch):
    def run(wet_drops=6, move=None):
        """12 overcast days, 8:00 to 16:00; every other day is wet and windy. With `move`, days before it belong to net-old."""
        weather = [{"time": int(at(8, d)) + q * 900, "solar_wm2": 40, "direct_wm2": 0, "is_day": 1, "cloud_pct": 95, "precip_mm": 0 if d % 2 else 1.0, "wind_kmh": 5 if d % 2 else 35, "gust_kmh": 60}
                   for d in range(12) for q in range(32)]
        cut = at(0, move) if move else 0
        blips = [{"t": at(h, d) + i, "seconds": 3, "target": "internet", "network_id": NET if at(h, d) >= cut else "net-old", "confirmed": True}
                 for d in range(12) for h in range(8, 16) for i in range(2 if d % 2 else wet_drops)]

        def query(sql):
            if "first(value)" in sql:
                return [{"time": cut or at(8), "v": 1}]
            if "FROM weather" not in sql:
                return []
            lo, hi = (int(x) for x in re.search(r"time > (\d+)s AND time <= (\d+)s", sql).groups())
            return [r for r in weather if lo < r["time"] <= hi and (NET if r["time"] >= cut else "net-old") in sql]
        ids = lambda n: [n] if isinstance(n, str) else n
        monkeypatch.setattr(blipmon, "load_blips", lambda n, since: [b for b in blips if b["t"] >= since and b["network_id"] in ids(n)])
        monkeypatch.setattr(known_causes, "load", lambda *a: [])
        monkeypatch.setattr(rain_case, "same_location_ids", lambda n: ["net-old", NET] if move else [NET])
        monkeypatch.setattr(rain_case.netsetup, "move_for", lambda n: datetime(2026, 12, 5))
        return rain_case.gather(NET, at(0, 11), at(22, 11), query)
    return run


def texts(made):
    return " ".join(getattr(f, "text", "") for v in made.values() for f in v)


def test_a_clear_link_is_reported_and_a_check_asked_for(gather, tmp_path):
    from reportlab.platypus import SimpleDocTemplate
    r = gather()
    assert r["now"]["same_hours_times_as_high_as_dry_and_calm"]["both"]["drops"]["times"] == 3.0 and r["earlier"] is None
    assert len(r["requests"]) == 1 and "water getting in" in r["requests"][0] and "2026-12-11" in r["requests"][0] and "2026-12-10" not in r["requests"][0]
    assert casefile.clean({"requests": r["requests"]})["requests"] == r["requests"]                 # not cut short
    made = casechecks.sections(pdfutil.Kit(), {**EMPTY, "rain_and_wind": r})
    assert tuple(made) == rain_case.TITLES and all(("ours", f"check:{t}") in casefile.LAYOUT for t in made)
    rows = [[c.text for c in row] for row in made["How firm the link with rain and wind is"][2]._cellvalues[1:]]
    assert rows[0] == ["Short drops, this connection", "Rain and wind", "3.0 times", "3.0 to 3.0 times", "Higher in this weather"]
    assert "in the sun" not in str(rows) and "None" not in texts(made)
    SimpleDocTemplate(str(tmp_path / "x.pdf")).build([f for v in made.values() for f in v])


def test_nothing_is_asked_for_without_a_clear_link(gather):
    r = gather(wet_drops=2)
    assert r["requests"] == [] and "What to check" not in texts(casechecks.sections(pdfutil.Kit(), {**EMPTY, "rain_and_wind": r}))


def test_earlier_readings_get_rows_of_their_own(gather):
    r = gather(move=5)
    assert (r["now"]["from"], r["earlier"]["from"], r["earlier"]["to"]) == ("2026-12-06 08:00", "2026-12-01 08:00", "2026-12-06 00:00")
    hours = lambda k: sum(c["hours"] for c in r[k]["conditions"].values())
    assert (hours("now"), hours("earlier"), hours("together")) == (56.0, 40.0, 96.0)
    made = casechecks.sections(pdfutil.Kit(), {**EMPTY, "rain_and_wind": r})
    text = texts(made)
    assert "EARLIER is 2026-12-01 08:00 to 2026-12-06 00:00, measured through the customer's own router" in text
    labels = [row[0].text for row in made["How firm the link with rain and wind is"][2]._cellvalues[1:]]
    assert "Short drops, together" in labels and "Outages, earlier" in labels and "Packet loss, this connection" in labels
    assert len(made["Wet and windy days"][2]._cellvalues) == 1 + 6


def test_no_readings_give_no_pages(monkeypatch):
    monkeypatch.setattr(blipmon, "load_blips", lambda n, since: [])
    monkeypatch.setattr(known_causes, "load", lambda *a: [])
    assert rain_case.gather(NET, at(0), at(12), lambda sql: []) is None
    assert "Rain, wind and faults" not in casechecks.sections(pdfutil.Kit(), {**EMPTY, "rain_and_wind": None})
