"""Day-by-day outage figures: nothing before logging began, no half days compared, outages on the right day and hour."""
from datetime import datetime, timezone

import outage_patterns as op


def local(day, hour, minute=0):
    return datetime(2026, 11, day, hour, minute).timestamp()


def entry(ts, seconds):
    return {"start": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "seconds": seconds}


def test_days_hours_downtime_and_sunlight():
    log = [entry(local(10, 11), 60), entry(local(11, 9, 5), 30), entry(local(11, 9, 50), 90), entry(local(12, 1), 20)]
    weather = [{"time": local(11, h), "t": 10.0, "s": 100.0} for h in range(24)] + [{"time": local(12, 0), "t": 0.0, "s": 0.0}]
    out = op.report(30, "n1", query=lambda sql: weather, outage_log=log, now=local(12, 2, 30))["days"]
    assert [d["date"] for d in out] == ["2026-11-10", "2026-11-11", "2026-11-12"]
    began, full, today = out
    assert not began["complete"] and began["sun_kwh"] is None
    assert (full["outages"][9], full["total"], full["downtime_s"], full["sun_kwh"], full["temp_f"]) == (2, 2, 120, 2.4, 50)
    assert not today["complete"] and today["sun_kwh"] is None and today["outages"][1] == 1 and today["outages"][3] is None


def test_the_asked_range_is_kept_and_an_empty_log_gives_no_days():
    log = [entry(local(1, 11), 60), entry(local(12, 1), 20)]
    out = op.report(3, "n1", query=lambda sql: [], outage_log=log, now=local(12, 2))["days"]
    assert [d["date"] for d in out] == ["2026-11-10", "2026-11-11", "2026-11-12"] and out[0]["complete"]
    assert op.report(3, "n1", query=lambda sql: [], outage_log=[], now=local(12, 2)) == {"days": []}
