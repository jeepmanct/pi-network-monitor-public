"""Baselines, ISP insights, call-quality score."""
import random
from datetime import datetime, timedelta, timezone

import alerts
import baseline
import insights
import quality


def _history(evening=60, other=25, night=12, days=28):
    random.seed(3)
    rows, t = [], datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) - timedelta(days=days)
    while t < datetime.now(timezone.utc) - timedelta(hours=3):
        h, wd = t.astimezone().hour, t.astimezone().weekday() < 5
        base = night if h < 6 else (evening if (19 <= h <= 22 and wd) else other)
        rows.append({"time": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "v": base + random.gauss(0, base * 0.12)})
        t += timedelta(hours=1)
    return rows


def _weekday_at(hour):
    d = datetime.now().astimezone().replace(hour=hour, minute=0, second=0, microsecond=0)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def test_baseline_flags_unusual_for_the_time_not_just_big():
    b = baseline.build(_history())
    evening, night = _weekday_at(20), _weekday_at(3)
    judge = lambda cur, when: baseline.judge(cur, baseline.lookup(b, when), "high", 2.0, 20)
    assert judge(70, evening)[1] is False                    # a normal busy evening
    assert judge(150, evening)[1] is True                    # a spike even for the evening
    assert judge(45, night)[1] is True                       # fine at 8 PM, terrible at 3 AM
    assert judge(13, night)[1] is False


def test_baseline_needs_history_and_speed_drops_are_detected():
    assert baseline.build(_history()[:4]) == {}              # too little data: stays silent
    bucket = {"median": 400, "sigma": 20, "n": 30}
    assert baseline.judge(200, bucket, "low", 1.6, 50)[1] is True
    assert baseline.judge(350, bucket, "low", 1.6, 50)[1] is False


def test_baseline_evaluate_caches_and_reports_learning(influx):
    rows = _history()
    calls = []
    q = lambda sql: (calls.append(sql), rows)[1]
    rule = {"measurement": "ping_latency_ms", "direction": "high", "threshold": 2.0, "min_delta": 20, "unit_value": "ms"}
    ratio, info = baseline.evaluate(rule, "n1", q, 150, now=_weekday_at(20).timestamp())
    assert ratio > 2 and info["typical"].endswith("ms")
    baseline.evaluate(rule, "n1", q, 30, now=_weekday_at(20).timestamp())
    assert len(calls) == 1                                   # second call used the cache
    assert baseline.evaluate(rule, "n2", lambda s: [], 150, now=_weekday_at(20).timestamp()) == (None, {})


def test_anomaly_rules_work_with_the_timestamps_the_alert_query_returns(influx):
    """alerts.influx_query asks InfluxDB for epoch seconds, not text."""
    rows = [(int(datetime.fromisoformat(r["time"].replace("Z", "+00:00")).timestamp()), r["v"]) for r in _history()]
    assert baseline.build([{"time": t, "v": v} for t, v in rows]) == baseline.build(_history())
    influx.on_query("GROUP BY time(1h)", rows)
    influx.on_query('SELECT mean("value") AS v FROM "ping_latency_ms" WHERE time > now() - 30m', [(0, 500)])
    rule = next(r for r in alerts.DEFAULT_RULES if r["id"] == "latency_anomaly")
    assert alerts.measure(dict(rule), "n1", now=_weekday_at(20).timestamp()) > rule["threshold"]


def test_mos_bands():
    assert quality.mos(15, 1, 0) >= 4.3 and quality.rating(quality.mos(15, 1, 0)) == "Excellent"
    assert quality.mos(300, 60, 5) < 3.1
    assert quality.mos(600, 100, 20) == 1.0
    assert [quality.rating(x) for x in (4.4, 4.1, 3.7, 3.2, 2.0)] == ["Excellent", "Good", "Fair", "Poor", "Bad"]


def test_short_drop_report_attributes_and_summarises():
    import time
    now = time.time()
    mk = lambda ago, s, w: {"t": now - ago, "seconds": s, "where": w, "target": "internet"}
    r = insights.blip_report([mk(100000, 12, "isp"), mk(70000, 3, "isp"), mk(20000, 41, "beyond"), mk(15000, 2, "isp"), mk(1000, 6, "gateway")], 7,
                             {"gateway": 0.05, "isp": 0.9, "internet": 1.2})
    assert r["count"] == 5 and r["longest"] == 41 and sum(r["by_hour"]) == 5
    assert any("home network was not the cause" in f for f in r["findings"])
    assert insights.blip_report([], 7)["findings"] == ["0 short drops (2 seconds or longer) in 7 days."]


def test_findings_read_naturally():
    base_out = {"count": 3, "total_seconds": 900, "longest_seconds": 600, "hours_between": 24.0, "by_hour": [0] * 24, "by_weekday": [0] * 7,
                "by_cause": {"provider": 2, "router": 1}}
    speed = {"down_by_hour": [None] * 24, "plan_pct_down": None, "tests": 0}
    f = insights.findings(base_out, speed, 3)
    assert any("2 of 3 looked like the provider's connection" in x and "1 was your router" in x for x in f)
    assert insights.findings({**base_out, "count": 0, "by_cause": {}}, speed, 1) == ["No outages recorded in the last 1 day."]


def test_short_drops_close_together_are_grouped_into_bursts():
    import insights
    mk = lambda t, s=3, w="isp": {"t": 1_800_000_000 + t, "seconds": s, "where": w}
    # three drops (the last exactly 120 s after the one before ends), a lone drop, then a pair; given out of order
    blips = [mk(900), mk(0), mk(60, 5, "beyond"), mk(185), mk(500), mk(960, 4)]
    first, second = insights.drop_bursts(blips)
    assert first == {"t": 1_800_000_000, "seconds": 188, "drops": 3, "lost_seconds": 11, "where": "isp"}
    assert second["drops"] == 2 and second["seconds"] == 64
    assert insights.drop_bursts([]) == [] and insights.drop_bursts([mk(0), mk(124)]) == []      # 121 s of quiet: two lone drops
    r = insights.blip_report(blips, 1)
    assert r["burst_count"] == 2 and [b["drops"] for b in r["bursts"]] == [2, 3]                # newest first
    assert any(f.startswith("5 of 6 drops came in 2 bursts") and "3 drops in 3 minutes" in f for f in r["findings"])
