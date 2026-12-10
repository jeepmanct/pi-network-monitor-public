"""The Live Drops page's data: unanswered pings, capture state, and who may read it."""
from datetime import datetime

from werkzeug.security import generate_password_hash

import capture
import config
import live_drops
import monitor_api
import share_server


def line(kind, seq):
    a, b = ("10.0.0.2", "8.8.8.8") if kind == "request" else ("8.8.8.8", "10.0.0.2")
    return f"IP {a} > {b}: ICMP echo {kind}, id 7, seq {seq}, length 64"


def test_pings_without_a_reply_are_marked_once_there_was_time_for_one():
    rows = [(100.0, line("request", 1)), (100.1, line("reply", 1)), (101.0, line("request", 2)), (109.5, line("request", 3))]
    assert [p["unanswered"] for p in live_drops.mark_unanswered(rows, now=110.0)] == [False, False, True, False]
    assert not any(p["unanswered"] for p in live_drops.mark_unanswered(rows, now=110.0, silent={"8.8.8.8"}))


def test_packets_come_from_the_files_around_the_time(tmp_path, monkeypatch):
    monkeypatch.setattr(capture, "RING", tmp_path / "ring")
    monkeypatch.setattr(capture, "KEEP", tmp_path / "drops")
    capture.RING.mkdir()
    capture.KEEP.mkdir()
    base = datetime(2026, 12, 9, 12, 0).timestamp()
    for folder, minute in ((capture.KEEP, 0), (capture.RING, 30)):
        (folder / datetime.fromtimestamp(base + 60 * minute).strftime(capture.STAMP + ".pcap")).write_bytes(b"x")
    d = live_drops.packets(base + 30, now=base + 3600, reader=lambda p: [(base + 31, line("request", 1))])
    assert d["files"] == 1 and d["total"] == 1 and d["unanswered"] == 1
    assert live_drops.status(now=base + 3600)["saved_files"] == 1


def test_it_needs_the_login_and_is_never_shared():
    with open(config.API_CREDENTIALS_FILE, "w") as f:
        f.write("admin:" + generate_password_hash("pw"))
    client = monitor_api.app.test_client()
    for path in ("/live-drops", "/live-drops/packets"):
        assert client.get(path).status_code == 401
        ok = client.get(path, auth=("admin", "pw"))
        assert ok.status_code == 200 and ok.headers["Cache-Control"] == "no-store"
        assert share_server.app.test_client().get(path).status_code == 404
    assert client.get("/live-drops/packets?at=nan", auth=("admin", "pw")).status_code == 400
