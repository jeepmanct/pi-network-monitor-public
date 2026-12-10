import graphs


def test_series_share_one_time_axis_with_gaps_and_a_step_no_finer_than_the_readings():
    asked = []

    def query(sql):
        asked.append(sql)
        if '"speedtest_download_mbps"' in sql:
            return [({}, [{"time": 1800, "v": 301.2345}, {"time": 3600, "v": None}])]
        return [({}, [{"time": 3600, "v": 20.0}])] if '"speedtest_upload_mbps"' in sql else []

    out = graphs.data(1, "network_id = 'n1'", query, [], now=86400)
    speed = next(p for p in out["panels"] if p["id"] == "speed")
    assert speed["step"] == 1800 and speed["t"] == [1800, 3600]
    assert [s["v"] for s in speed["series"]] == [[301.23, None], [None, 20.0]]
    assert all("time > 0s" in q for q in asked)
    for q in asked:                                              # the Pi's own cable and LAN are not tied to a location
        own = any(m in q for m in ('"link_', '"lan_'))
        assert ("network_id = 'n1'" in q) != own, q
    assert next(p for p in graphs.data(90, None, query, [], now=10**9)["panels"] if p["id"] == "loss")["step"] == 15552


def test_tagged_measurements_make_one_line_each_and_split_rather_than_reuse_a_colour():
    def query(sql):
        if '"path_hop_ms"' not in sql:
            return []
        assert 'GROUP BY time(1200s), "hop"' in sql
        return [({"hop": f"{n:02d}"}, [{"time": 1200, "v": n}]) for n in (7, 1, 2, 3, 4, 5, 6)]

    hops = [p for p in graphs.data(1, None, query, [], now=86400)["panels"] if p["id"].startswith("hops")]
    assert [p["title"] for p in hops] == ["Route hop latency, Hop 1 to Hop 5", "Route hop latency, Hop 6 to Hop 7"]
    assert [s["name"] for s in hops[1]["series"]] == ["Hop 6", "Hop 7"] and len({p["id"] for p in hops}) == 2


def test_outages_reaching_into_the_window_are_kept_and_an_open_one_runs_to_now():
    log = [{"start": "1970-01-01T00:00:00Z", "end": "1970-01-01T00:01:00Z"},
           {"start": "1970-01-01T00:10:00Z", "end": "1970-01-01T00:30:00Z"},
           {"start": "1970-01-01T00:50:00Z"}, {"start": "nonsense"}]
    assert graphs.outage_spans(log, 900, 4000) == [[600, 1800], [3000, 4000]]


def test_graphs_endpoint_ignores_an_unknown_location(influx):
    import monitor_api
    r = monitor_api.app.test_client().get("/graphs/data?days=1&network=x'%20OR%201=1")
    assert r.status_code == 200 and len(r.get_json()["panels"]) == len(graphs.wanted_panels("graphs"))


def test_maintenance_restarts_are_returned_so_the_graphs_can_mark_them(influx):
    import time
    import events
    now = int(time.time())
    events.record("maintenance", "Monitor updated", ts=now - 3600, influx=False)
    events.record("maintenance", "Long ago", ts=now - 10 * 86400, influx=False)
    events.record("outage", "Not maintenance", ts=now - 1800, influx=False)
    assert graphs.maintenance_times(now - 86400, now) == [now - 3600]
    assert graphs.data(1, None, lambda q: [], [], now=now)["maintenance"] == [now - 3600]
