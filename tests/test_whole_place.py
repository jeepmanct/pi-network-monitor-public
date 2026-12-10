import json

import blipmon
import network_id


def test_linked_routers_are_read_as_one_place(tmp_path, monkeypatch):
    log = tmp_path / "blips.json"
    log.write_text(json.dumps([{"t": 1, "network_id": "net-aaaaaaaa"}, {"t": 2, "network_id": "net-bbbbbbbb"},
                               {"t": 3, "network_id": "net-cccccccc"}, {"t": 4}]))
    monkeypatch.setattr(blipmon, "BLIPS_FILE", str(log))
    assert [b["t"] for b in blipmon.load_blips(["net-aaaaaaaa", "net-bbbbbbbb"])] == [1, 2, 4]
    assert [b["t"] for b in blipmon.load_blips("net-aaaaaaaa")] == [1, 4]
    assert network_id.influx_scope(["a", "b"]) == "(network_id = 'a' OR network_id = 'b' OR network_id = '')"
    assert network_id.influx_scope("a") == "(network_id = 'a' OR network_id = '')"
