"""Receiving the router's log: only the router is listened to, and the SD card is protected."""
import socket
import threading
import time

import router_log

NOW = 1796300000.0


def receiver(tmp_path, gateway=lambda: "192.168.88.1", **kw):
    return router_log.Receiver(router_log.Store(tmp_path / "log", **kw), gateway=gateway, network=lambda: "net-x", fixed="")


def test_only_the_router_is_kept_and_lines_are_stamped_and_private(tmp_path):
    r = receiver(tmp_path)
    assert r.handle(b"<14>Jan  1 00:00:05 kernel: eth0 link down\n\x00", "192.168.88.1", NOW)
    assert not r.handle(b"forged", "192.168.88.77", NOW)
    assert not r.handle(b"\r\n", "192.168.88.1", NOW)
    (line,) = r.store.tail(10)
    stamp, net, text = line.split("\t")
    assert stamp.startswith("2026-") and net == "net-x" and text == "<14>Jan  1 00:00:05 kernel: eth0 link down"
    assert r.status["kept"] == 1 and r.status["other_sender"] == 1
    (path,) = router_log.segments(r.store.directory)
    assert path.stat().st_mode & 0o777 == 0o600 and r.store.directory.stat().st_mode & 0o777 == 0o700


def test_a_datagram_cannot_add_extra_lines_or_run_long():
    assert router_log.clean(b"a\nb\tc\x1b[31m") == "a b c [31m"
    assert len(router_log.clean(b"x" * 8000)) == router_log.LINE_MAX


def test_the_router_is_remembered_while_the_gateway_cannot_be_read(tmp_path):
    answers = iter(["192.168.88.1", None])
    r = receiver(tmp_path, gateway=lambda: next(answers))
    assert r.handle(b"one", "192.168.88.1", NOW)
    assert r.handle(b"two", "192.168.88.1", NOW + 120)


def test_a_flood_is_limited_per_minute(tmp_path, monkeypatch):
    monkeypatch.setattr(router_log, "PER_MINUTE", 3)
    r = receiver(tmp_path)
    start = NOW - NOW % 60
    assert sum(r.handle(b"x", "192.168.88.1", start + i) for i in range(10)) == 3
    assert r.handle(b"x", "192.168.88.1", start + 60) and r.status["over_limit"] == 7


def test_size_limit_drops_the_oldest_lines(tmp_path):
    store = router_log.Store(tmp_path, max_bytes=5000)
    for i in range(200):
        store.add(f"line {i:03d} " + "x" * 60, "net-x", NOW + i)
    files = router_log.segments(tmp_path)
    assert sum(p.stat().st_size for p in files) <= 5000 and len(files) > 1
    kept = [line.split("\t")[2].split()[1] for line in store.tail(1000)]
    assert kept[-1] == "199" and "000" not in kept and kept == sorted(kept)
    assert [line.split("\t")[2].split()[1] for line in store.tail(7)] == [f"{i:03d}" for i in range(193, 200)]


def test_old_files_are_removed_even_when_the_router_is_quiet(tmp_path):
    r = receiver(tmp_path, keep_days=30)
    r.store.add("old", "net-x", NOW - 40 * 86400)
    (r.store.directory / "unrelated.txt").write_text("keep me")
    r.refresh(NOW)
    assert router_log.segments(r.store.directory) == [] and (r.store.directory / "unrelated.txt").exists()


def test_lines_arrive_over_udp(tmp_path):
    r = receiver(tmp_path, gateway=lambda: "127.0.0.1")
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    stop = threading.Event()
    t = threading.Thread(target=router_log.serve, args=(sock, r, lambda: not stop.is_set()))
    t.start()
    try:
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b"<30>WAN(0) link up", sock.getsockname())
        deadline = time.time() + 5
        while not r.status["kept"] and time.time() < deadline:
            time.sleep(0.05)
    finally:
        stop.set()
        t.join(5)
        sock.close()
    assert r.store.tail(1)[0].endswith("<30>WAN(0) link up")
