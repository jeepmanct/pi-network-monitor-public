"""Outage Summary troubleshooting extras: baseline, modem levels, quiet-day comparison, the time-of-day weather control, the provider pack."""
from datetime import datetime

import outage_insights as oi
import weather_report as wr

DAY = 86400
H = 3600
NOW = datetime(2026, 11, 20, 12, 0).timestamp()


def outs(per_day_counts, now=NOW):
    """per_day_counts[0] is the last 24 hours, [1] the 24 before that, etc. One outage per count."""
    out = []
    for back, n in enumerate(per_day_counts, start=1):
        for i in range(n):
            t = now - (back - 1) * DAY - 2 * H - i * 60
            out.append({"_start": t, "_end": t + 60, "seconds": 60})
    return sorted(out, key=lambda o: o["_start"])


# ---- baseline
def test_baseline_learns_before_it_judges():
    b = oi.baseline(outs([5, 5, 5, 1, 1]), NOW - 5 * DAY, NOW)
    assert b["state"] == "learning" and b["need_days"] == 7 and b["have_days"] < 7


def test_baseline_flags_a_clearly_worse_spell_but_not_a_small_wobble():
    quiet = [1] * 14
    worse = oi.baseline(outs([20, 20, 20] + quiet), NOW - 17 * DAY, NOW)
    assert worse["state"] == "worse" and worse["recent_per_day"] == 20 and worse["baseline_per_day"] == 1
    wobble = oi.baseline(outs([2, 2, 2] + quiet), NOW - 17 * DAY, NOW)         # 1 -> 2 a day: double, but only +1
    assert wobble["state"] == "normal"


def test_baseline_notices_an_improvement():
    b = oi.baseline(outs([0, 0, 1] + [10] * 14), NOW - 17 * DAY, NOW)
    assert b["state"] == "better"


def test_recent_days_never_pollute_their_own_baseline():
    b = oi.baseline(outs([50, 50, 50] + [1] * 10), NOW - 13 * DAY, NOW)
    assert b["baseline_per_day"] == 1


# ---- modem
def test_healthy_levels_are_reported_as_healthy_and_point_away_from_the_signal():
    f, bad = oi.modem_assess({"snr": {0: 38.0}, "ds_max": {0: 3.0}, "ds_min": {0: -2.0}, "us_max": {0: 44.0}, "uncorr": {0: 0}}, [])
    assert not bad and "within the healthy range" in f[0]


def test_bad_levels_and_errors_in_bursts_are_called_out():
    data = {"snr": {0: 24.5}, "ds_max": {0: 11.0}, "us_max": {0: 53.0}, "uncorr": {100: 900, 200: 0, 300: 0, 400: 0}}
    f, bad = oi.modem_assess(data, [(50, 150)])
    text = " ".join(f)
    assert bad and "24.5 dB" in text and "11.0" in text and "53.0" in text and "900" in text


def test_no_modem_data_says_so_and_explains_the_fix():
    m = oi.modem(7, "n1", [], NOW, series=lambda *a: {}, settings={"modem": {"url": ""}})
    assert m["state"] == "not_collecting" and not m["configured"] and "Locations page" in m["message"]
    m = oi.modem(7, "n1", [], NOW, series=lambda *a: {}, settings={"modem": {"url": "http://192.168.100.1/"}})
    assert m["configured"] and "cannot reach" in m["message"]


# ---- worst burst vs a quiet day
def fake_series(burst_start, burst_end, quiet_start, quiet_end):
    def series(measurement, field, agg, a, b, bucket, net_id):
        if measurement == "weather":
            return {int(a): 5.0} if field == "temp_c" else {int(a): 60.0}
        bad = burst_start - 700 <= a <= burst_end + 700
        calm = quiet_start - 700 <= a <= quiet_end + 700
        if not (bad or calm):
            return {}
        vals = {"ping_latency_ms": (90.0, 12.0), "packet_loss_percent": (8.0, 0.0), "ping_jitter_ms": (30.0, 1.0)}
        if measurement not in vals:
            return {}
        return {int(a): vals[measurement][0 if bad else 1]}
    return series


def test_quiet_day_comparison_finds_the_clean_day_and_flags_real_differences():
    start = datetime(2026, 11, 19, 10, 0).timestamp()
    end = start + 3600
    q0 = datetime(2026, 11, 18, 10, 0).timestamp()
    episodes = [{"start": datetime.utcfromtimestamp(start).strftime("%Y-%m-%dT%H:%M:%SZ"), "end": datetime.utcfromtimestamp(end).strftime("%Y-%m-%dT%H:%M:%SZ"),
                 "count": 9, "total_seconds": 600}]
    # Fake in UTC strings -> _local converts; build the episode from the real ts so the round trip is exact
    from datetime import timezone
    episodes[0]["start"] = datetime.fromtimestamp(start, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    episodes[0]["end"] = datetime.fromtimestamp(end, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    c = oi.compare_quiet([{"_start": start, "_end": start + 60, "seconds": 60}], episodes, {"2026-11-19"}, 7, "n1", NOW,
                         series=fake_series(start, end, q0, q0 + 3600 + 1200))
    assert c["available"] and c["quiet_day"] == "2026-11-18"
    worse = {r["label"] for r in c["rows"] if r["worse"]}
    assert {"Average latency", "Packet loss", "Jitter"} <= worse and "clearly worse" in c["verdict"]


def test_no_quiet_day_means_no_comparison_rather_than_a_guess():
    o = [{"_start": NOW - DAY, "_end": NOW - DAY + 60, "seconds": 60}]
    days = {datetime.fromtimestamp(NOW - n * DAY).strftime("%Y-%m-%d") for n in range(1, 4)}
    c = oi.compare_quiet(o, [], days, 3, "n1", NOW, series=lambda *a: {})
    assert not c["available"] and "No outage-free day" in c["reason"]
    assert oi.compare_quiet([], [], set(), 3, "n1", NOW, series=lambda *a: {})["available"] is False


# ---- weather: the time-of-day control
T0 = datetime(2026, 11, 1, 0, 0).timestamp() // H * H


def hourly_rows(days, temp):
    return [{"time": T0 + i * H, "t": temp(i), "h": 50.0, "r": 0} for i in range(days * 24)]


def test_warm_afternoons_alone_do_not_look_like_a_temperature_effect():
    """Outages happen every afternoon and afternoons are warm. Outages are NOT more likely on the warmer afternoons."""
    temp = lambda i: 5 + (i % 24) * 0.8 + (i // 24 % 3)                           # daily cycle, plus a little day-to-day variation
    times = []
    for d in range(20):
        for hr in (13, 14, 15):
            times.append(T0 + d * DAY + hr * H + 600)
    rep = wr.analyse(times, hourly_rows(20, temp), 20)
    assert rep["enough"]
    assert any("disappears" in f and "time of day" in f for f in rep["findings"]), rep["findings"]
    assert rep["same_hours"] and rep["same_hours"]["share"] == 100


def test_temperature_swing_is_a_factor():
    temp = lambda i: 10 + (8 if (i // 6) % 2 else 0)                              # steps of 8 C every 6 hours
    rep = wr.analyse([T0 + 40 * H], hourly_rows(2, temp), 2)
    assert [f["name"] for f in rep["factors"]][-1] == "Temperature swing"


# ---- provider pack
def sample_summary():
    item = lambda cause, own=False: {"cause": cause, "flags": {"own_equipment_fault": own}}
    return {"days": 7, "generated": "2026-11-17T18:30:00Z", "count": 3, "total_seconds": 300, "longest_seconds": 150, "quiet_days": 1,
            "episodes": [{"start": "2026-11-16T16:00:00Z", "end": "2026-11-16T17:00:00Z", "count": 3, "total_seconds": 300}],
            "day_list": [{"date": "2026-11-16", "count": 3, "total_seconds": 300, "longest_seconds": 150,
                          "outages": [item("provider"), item("provider"), item("route")]}]}


def test_provider_pack_is_plain_and_contains_no_addresses_or_names():
    t = oi.provider_pack(sample_summary(), {"baseline": {"state": "worse", "message": "Worse than normal: 9.0 outages a day lately against 1.0 usually."},
                                            "modem": {"state": "not_collecting"}, "weather": {"enough": False}})
    assert "3 outages" in t and "2 of 3 outages my router was still working" in t and "Worse than normal" in t
    assert "A line test" in t and "ticket" in t
    import re
    assert not re.search(r"\d+\.\d+\.\d+\.\d+", t)


def test_one_failing_part_does_not_take_the_page_down(monkeypatch):
    monkeypatch.setattr(oi, "weather", lambda *a: (_ for _ in ()).throw(RuntimeError("influx down")))
    monkeypatch.setattr(oi, "compare_quiet", lambda *a, **k: {"available": False, "reason": "x"})
    monkeypatch.setattr(oi, "modem", lambda *a, **k: {"state": "not_collecting", "message": "m"})
    import outage_summary
    monkeypatch.setattr(outage_summary, "load_outages", lambda *a, **k: [])
    out = oi.collect(sample_summary(), [], "n1", NOW, NOW - 10 * DAY)
    assert "influx down" in out["weather"]["error"] and out["baseline"]["state"] in ("learning", "normal")
    assert out["provider_pack"].startswith("INTERNET OUTAGE REPORT")
