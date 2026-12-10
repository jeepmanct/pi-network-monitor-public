"""TCP/HTTPS checks during drops, and the rolling packet capture's keep-or-delete rule."""
from datetime import datetime

import capture
import drop_probe
import web_check


def test_connections_are_recorded_with_each_burst(monkeypatch):
    def refuse(ip):
        raise TimeoutError
    monkeypatch.setattr(web_check, "_tcp", refuse)
    lost = {"gateway": {"ip": "g", "loss": 0.0, "avg": 1.0}, "hops": [], "dests": [{"ip": "d", "loss": 100.0, "avg": None}]}
    entry = drop_probe.run(measure=lambda **k: dict(lost), now=lambda: 5000.0)
    assert web_check.failed(entry) == (3, 5) and entry["web"][0]["error"] == "TimeoutError"
    normal = {"web": [{"ok": True}] * 5}
    text = web_check.finding([entry], [normal])
    assert "failed in 1, 3 of 5" in text and "0 of 5" in text
    assert web_check.finding([{"kind": "recovered", "web": normal["web"]}], []) is None
    assert web_check.failed({}) == (0, 0)


def test_only_minutes_near_a_drop_are_kept_and_the_folder_is_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(capture, "RING", tmp_path / "ring")
    monkeypatch.setattr(capture, "KEEP", tmp_path / "drops")
    capture.RING.mkdir()
    capture.KEEP.mkdir()
    base = datetime(2026, 12, 9, 12, 0).timestamp()

    def make(minute):
        f = capture.RING / datetime.fromtimestamp(base + 60 * minute).strftime(capture.STAMP + ".pcap")
        f.write_bytes(b"x" * 100)
        return f.name
    names = [make(m) for m in (0, 5, 19)]
    capture.sweep([base + 90], now=base + 60 * 20)
    assert [f.name for f in capture.KEEP.iterdir()] == [names[0]]                  # near the drop
    assert [f.name for f in capture.RING.iterdir()] == [names[2]]                  # too new to judge; the other is gone
    monkeypatch.setattr(capture, "MAX_BYTES", 50)
    capture.sweep([], now=base + 60 * 20)
    assert not list(capture.KEEP.iterdir())


def test_without_tcpdump_the_service_exits_quietly(monkeypatch):
    monkeypatch.setattr(capture.shutil, "which", lambda *a, **k: None)
    assert capture.main() == 0
