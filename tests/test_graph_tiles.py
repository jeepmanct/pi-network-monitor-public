import graph_tiles as gt

NOW = 100 * 86400
EVERY = dict.fromkeys(("Now", "Last 30 days", "Network", "This Pi"))


def run(values, show=True, asked=None):
    def query(sql):
        if asked is not None:
            asked.append(sql)
        for (expression, measurement), v in values.items():
            if f"SELECT {expression} AS v" in sql and f'"{measurement}"' in sql:
                return [({}, [{"time": NOW - 120, "v": v}])]
        return []

    return {(t["group"], t["label"]): t for t in gt.tiles(1, "network_id = 'n1'", query, show, NOW, EVERY)}


def test_values_are_formatted_and_judged_by_the_dashboard_limits():
    out = run({('last("value")', "cpu_temp_c"): 65.0, ('mean("value") * 100', "network_up"): 99.95,
               ('sum("value")', "network_outage_duration"): 3725, ('last("value")', "disk_free_percent"): 9.0})
    heat = out[("This Pi", "CPU temperature")]
    assert (heat["value"], heat["state"], heat["note"]) == ("65 °C", "warn", "2 min 0 s ago")
    assert out[("Last 30 days", "Uptime")]["state"] == "good"
    assert (out[("Last 30 days", "Downtime")]["value"], out[("Last 30 days", "Downtime")]["state"]) == ("1 h 2 min", "bad")
    assert out[("This Pi", "Disk free")]["state"] == "bad"


def test_missing_readings_are_not_shown_as_healthy():
    out = run({})
    assert (out[("This Pi", "CPU temperature")]["value"], out[("This Pi", "CPU temperature")]["state"]) == ("–", None)
    assert out[("Last 30 days", "Outages")]["value"] == "0" and out[("Last 30 days", "Outages")]["state"] is None
    assert out[("This Pi", "Power supply")]["state"] is None


def test_addresses_are_not_even_asked_for_unless_the_caller_may_see_them():
    asked = []
    values = {('last("value")', "public_ip"): "203.0.113.7"}
    out = run(values, show=False, asked=asked)
    assert out[("Network", "Public IP")]["value"] == "Hidden"
    assert not any('last("value") AS v FROM "public_ip' in q or "dns_response_ip" in q for q in asked)
    assert run(values)[("Network", "Public IP")]["value"] == "203.0.113.7"


def test_the_endpoint_hides_addresses_from_a_caller_without_a_login(influx):
    import monitor_api
    r = monitor_api.app.test_client().get("/graphs/data?view=network&days=1")
    assert r.status_code == 200
    assert next(t for t in r.get_json()["tiles"] if t["label"] == "Public IP")["value"] == "Hidden"


def test_tiles_that_were_not_asked_for_are_neither_returned_nor_queried():
    asked = []
    out = gt.tiles(1, None, lambda sql: asked.append(sql) or [], False, NOW, {"Now": ("Call quality",)})
    assert [t["label"] for t in out] == ["Call quality"] and len(asked) == 1


def test_the_tiles_page_gets_every_tile_and_the_other_pages_gain_none():
    import graphs
    def labels(view):
        return [(t["group"], t["label"]) for t in gt.tiles(1, None, lambda sql: [], False, NOW, graphs.VIEWS[view][1])]
    assert len(labels("tiles")) == len(set(labels("tiles"))) == 26
    assert [l for g, l in labels("strip")] == ["Download speed", "Call quality"]
    assert "Unknown devices" not in [l for g, l in labels("network")]


def test_the_main_page_gets_its_six_graphs_in_order_and_no_others():
    import graphs
    out = graphs.data(1, None, lambda sql: [], [], NOW, "main")
    assert [p["id"] for p in out["panels"]] == ["status", "latency", "loss", "jitter", "speed", "outages"]
    assert graphs.data(1, None, lambda sql: [], [], NOW, "strip")["panels"] == []
