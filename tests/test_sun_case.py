"""The case file's sunlight pages and the inspection it asks for."""
import csv
import json
import re
from datetime import datetime

import blipmon
import casechecks
import casefile
import known_causes
import pdfutil
import pytest
import sun_case

NET = "net-test0001"
DAY = datetime(2026, 12, 1).timestamp()                          # local midnight
at = lambda h, day=0: DAY + day * 86400 + h * 3600
EMPTY = {"per_server": [], "web": [], "other_checks": [], "equipment": [], "link_changes": []}


def month(sunny=lambda day: day % 2 == 0, drops=lambda day, h: 0, outages=()):
    """12 days of daylight from 8:00 to 16:00 and a clear evening hour. Returns (query, blips)."""
    weather, blips = [], []
    for day in range(12):
        for q in range(32):
            s = sunny(day)
            weather.append({"time": int(at(8, day)) + q * 900, "solar_wm2": 350 if s else 40, "direct_wm2": 600 if s else 0, "is_day": 1, "cloud_pct": 5 if s else 95})
        weather += [{"time": int(at(20, day)) + q * 900, "solar_wm2": 0, "direct_wm2": 0, "is_day": 0, "cloud_pct": 5} for q in range(4)]
        blips += [{"t": at(h, day) + i, "seconds": 3, "target": "internet", "network_id": NET, "confirmed": True} for h in range(8, 16) for i in range(drops(day, h))]

    def query(sql):
        if "FROM weather" in sql:
            return weather
        if "outage" in sql:
            return [{"time": t + 60, "value": 60} for t in outages]
        return [{"time": at(9, d), "value": 10 if sunny(d) else 0} for d in range(12)]
    return query, blips


def gather(monkeypatch, known=(), **kw):
    query, blips = month(**kw)
    monkeypatch.setattr(blipmon, "load_blips", lambda nid, since: [b for b in blips if b["t"] >= since])
    monkeypatch.setattr(known_causes, "load", lambda *a: list(known))
    end = at(22, 11)
    return sun_case.gather(NET, end - 86400, end, query, "Example ISP")


IN_SUN = lambda day, h: ((20 if h in (10, 11, 12) else 4) if day % 2 == 0 else 1)


def test_day_and_night_cloud_hours_and_days(monkeypatch):
    s = gather(monkeypatch, drops=IN_SUN)
    assert s["from"] == "2026-12-01 08:00"                                       # looks back past the one day asked for
    assert [(r["label"], r["hours"], r["days"]) for r in s["by_condition"]] == [("Sun out", 48.0, 6), ("No direct sun", 48.0, 6), ("Night", 12.0, 12)]
    assert s["by_condition"][0]["drops_count"] == 480 and s["by_condition"][0]["drops"] == 10.0 and s["by_condition"][0]["loss"] == 10.0
    assert [r["label"] for r in s["cloud_by_day"]] == ["Clear (20% or less)", "Overcast (over 80%)"] and [r["drops"] for r in s["cloud_at_night"]] == [0.0]
    assert s["by_hour"][2]["hour"] == "10:00" and s["by_hour"][2]["sun_out"]["drops"] == 20.0 and s["by_hour"][2]["no_direct_sun"]["drops"] == 1.0
    assert s["by_day"][0] == {"date": "2026-12-01", "daylight_hours": 8.0, "sun_out_hours": 8.0, "sun_through_cloud_hours": 0.0, "median_daylight_cloud_percent": 5, "drops_sun": 80, "drops_other": 0,
                              "drops_night": 0, "outages_sun": 0, "outages_other": 0, "outages_night": 0}


def test_an_inspection_is_asked_for_in_the_worst_sunny_hours(monkeypatch):
    i = gather(monkeypatch, drops=IN_SUN)["inspection"]
    assert (i["from"], i["to"], i["with_sun"]["drops"], i["without_sun"]["drops"]) == ("10:00", "13:00", 20.0, 1.0)
    assert (i["days_with_sun_in_those_hours"], i["of_which_had_faults"]) == (6, 6)
    assert "between 10:00 and 13:00" in i["requests"][0] and "20.0 short drops an hour with the sun out, against 1.0" in i["requests"][0]
    assert "outdoor plant" in i["requests"][0] and "Example ISP's own recorded signal" in i["requests"][2]
    assert casefile.clean({"requests": i["requests"]})["requests"] == i["requests"]       # none is cut short


@pytest.mark.parametrize("drops", [lambda day, h: 5, lambda day, h: 0, lambda day, h: 1 if day % 2 == 0 else 9])
def test_no_inspection_is_asked_for_without_a_clear_link(monkeypatch, drops):
    assert gather(monkeypatch, drops=drops)["inspection"] is None


def test_long_runs_are_named_and_both_sets_of_figures_kept(monkeypatch):
    run = [at(8, 1) + i * 600 for i in range(40)]                                # every 10 minutes for 6.5 hours on an overcast day
    apart = [at(8, 3) + i * 1200 for i in range(24)]                             # every 20 minutes: separate outages
    assert sun_case.long_runs(run + apart) == [(run[0], run[-1])] and sun_case.long_runs(run[:30]) == []
    s = gather(monkeypatch, drops=IN_SUN, outages=run + [at(9, 2 * d) + 60 for d in range(6)] + [at(9, 5)])
    assert s["long_runs_of_outages"] == [{"from": "2026-12-02 08:00", "to": "2026-12-02 14:30"}]
    assert s["same_hours_leaving_out_long_runs"]["outages"]["times"] > s["same_hours_times_as_high_in_sun"]["outages"]["times"]
    assert s["by_condition"][1]["outages_count"] == 41                           # the main tables still count the run
    text = json.dumps([str(getattr(f, "text", "")) for f in casechecks.sections(pdfutil.Kit(), {**EMPTY, "sunlight": s})["How firm the link with sunlight is"]])
    assert "2026-12-02 08:00 to 2026-12-02 14:30" in text and "Both sets are given" in text


def test_known_causes_are_left_out_and_nothing_recorded_gives_no_pages(monkeypatch):
    s = gather(monkeypatch, drops=IN_SUN, known=[{"start": at(8), "end": at(16), "reason": "moved it"}])
    assert s["by_condition"][0]["hours"] == 40.0 and s["by_condition"][0]["drops_count"] == 400
    assert sun_case.gather(NET, at(0), at(12), lambda sql: []) is None


def test_the_pages_reach_the_pdf_in_order_and_the_spreadsheet_has_every_quarter_hour(monkeypatch, tmp_path):
    from reportlab.platypus import SimpleDocTemplate
    s = gather(monkeypatch, drops=IN_SUN)
    made = casechecks.sections(pdfutil.Kit(), {**EMPTY, "sunlight": s})
    assert tuple(made) == tuple(t for t in sun_case.TITLES if t != "Earlier readings at this address") and all(("ours", f"check:{t}") in casefile.LAYOUT for t in made)
    assert "short drops were" in made["Sunlight and drops"][1].text
    SimpleDocTemplate(str(tmp_path / "x.pdf")).build([f for v in made.values() for f in v])
    rows = list(csv.reader(open(sun_case.write_csv(str(tmp_path / "x"), s))))
    assert len(rows) == 1 + 12 * 36 and rows[1][:3] == ["2026-12-01 08:00", "Sun out", "350"]
    assert "quarter_hours" not in sun_case.facts(s) and "quarter_hours" in s and sun_case.facts(None) is None
    quiet = gather(monkeypatch, drops=lambda day, h: 0)                          # no faults at all: the pages still build
    assert "When an inspection is most likely to find the fault" not in casechecks.sections(pdfutil.Kit(), {**EMPTY, "sunlight": quiet})


def test_the_requests_are_added_to_the_draft_for_review(monkeypatch):
    s = gather(monkeypatch, drops=IN_SUN)
    given = {}
    d = {"samples": 5, "outages": [], "drop_list": [], "provider": {"name": "Example ISP"}}
    monkeypatch.setattr(casefile.evidence, "gather", lambda *a, **k: dict(d))
    monkeypatch.setattr(casefile.casechecks, "gather", lambda d: {"sunlight": s})
    monkeypatch.setattr(casefile.technical, "gather", lambda d: None)
    monkeypatch.setattr(casefile, "facts", lambda d, p, t: {"cross_checks": {"sunlight": sun_case.facts(d["checks"]["sunlight"])}})
    monkeypatch.setattr(casefile, "earlier", lambda d: None)
    monkeypatch.setattr(casefile, "_save", lambda out: given.update(out))

    def ai(data):
        return casefile.clean({"requests": ["Check the node."]}), {"dollars": 0}
    out = casefile.draft({"amount": 7, "unit": "days"}, NET, ai=ai)
    assert out["sections"]["requests"] == ["Check the node.", *s["inspection"]["requests"]] and given["id"] == out["id"]
    assert not [n for n in out["unverified"] if n in ("20.0", "1.0", "10", "13")]


def test_earlier_readings_at_the_address_are_kept_apart(monkeypatch):
    query, blips = month(drops=IN_SUN)
    move = datetime(2026, 12, 9, 0, 0)
    asked = []

    def by_id(sql):
        asked.append(sql)
        lo, hi = (int(x) for x in re.search(r"time > (\d+)s AND time <= (\d+)s", sql).groups())
        return [r for r in query(sql) if max(lo, 0 if "net-old" in sql else at(0, 8)) < r["time"] <= (hi if NET in sql else min(hi, at(0, 8)))]
    for b in blips:
        b["network_id"] = NET if b["t"] >= at(0, 8) else "net-old"
        if b["t"] < at(0, 4):
            del b["confirmed"]
    ids = lambda n: [n] if isinstance(n, str) else n
    monkeypatch.setattr(blipmon, "load_blips", lambda n, since: [b for b in blips if b["t"] >= since and b["network_id"] in ids(n)])
    monkeypatch.setattr(known_causes, "load", lambda *a: [])
    monkeypatch.setattr(sun_case, "same_location_ids", lambda n: ["net-old", NET])
    monkeypatch.setattr(sun_case.netsetup, "move_for", lambda n: move)
    s = sun_case.gather(NET, at(0, 11), at(22, 11), by_id)
    assert s["from"] == "2026-12-09 08:00" and sum(r["drops_count"] for r in s["by_condition"]) == 2 * 80 + 2 * 8        # only the present connection
    b = s["before"]
    assert b["from"] == "2026-12-01 08:00" and b["through_the_customers_router"] and b["short_drops_confirmed_by_a_second_server_since"] == "2026-12-05 08:00"
    assert b["earlier"]["conditions"]["sun"]["hours"] == 32.0 and b["together"]["conditions"]["sun"]["hours"] == 48.0
    assert b["earlier"]["same_hours_times_as_high_in_sun"]["drops"]["times"] == 10.0
    text = casechecks.sections(pdfutil.Kit(), {**EMPTY, "sunlight": s})["Earlier readings at this address"][1].text
    assert "customer's own router" in text and "before 2026-12-05 08:00 were not yet checked" in text and "None" not in text
    monkeypatch.setattr(sun_case, "same_location_ids", lambda n: [NET])
    assert sun_case.gather(NET, at(0, 11), at(22, 11), by_id)["before"] is None


def test_doubtful_sun_is_marked_and_both_results_are_in_the_file(monkeypatch, tmp_path):
    query, _ = month(drops=IN_SUN)
    for r in query("FROM weather")[:4]:
        r["cloud_pct"] = 95
    assert gather(monkeypatch, drops=IN_SUN)["leaving_out_doubtful_sun"] is None
    monkeypatch.setitem(globals(), "month", lambda **kw: (query, month_blips))
    month_blips = _
    s = gather(monkeypatch)
    assert s["leaving_out_doubtful_sun"]["hours"] == 1.0
    made = casechecks.sections(pdfutil.Kit(), {**EMPTY, "sunlight": s})
    firm = made["How firm the link with sunlight is"]
    assert "leaves out 1.0 hours that count as sun out although cloud cover was over 80% and not just thin high cloud" in firm[1].text
    assert [row[0].text for row in firm[2]._cellvalues[1:]][-3:] == [f"{n}, without doubtful sun" for n in ("Short drops", "Outages", "Packet loss")]
    rows = list(csv.reader(open(sun_case.write_csv(str(tmp_path / "x"), s))))
    assert [r[-2:] for r in rows[1:6]] == [["yes", "unknown"]] * 4 + [["", ""]]
