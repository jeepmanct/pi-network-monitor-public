"""Two drop probes finishing at the same moment must not damage drop_probes.json or lose an entry.

On 2026-12-13 two probe threads wrote the same .tmp file at once; the file was left with a stray tail, was set aside as
damaged, and two days of drop bursts dropped out of the case file.
"""
import json
import threading

import archive
import drop_probe
import hop_loss


def _hammer(save, n=8, per=25):
    start = threading.Barrier(n)

    def worker(k):
        start.wait()
        for i in range(per):
            save({"t": k * 1000 + i, "kind": "recovered", "pad": "x" * (k * 50)})

    threads = [threading.Thread(target=worker, args=(k,)) for k in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return n * per


def test_parallel_drop_probe_saves_keep_every_entry(tmp_path, monkeypatch):
    monkeypatch.setattr(drop_probe, "LOG_FILE", tmp_path / "drop_probes.json")
    monkeypatch.setattr(archive, "folder", lambda: tmp_path / "archive")
    total = _hammer(drop_probe._save)
    log = json.loads((tmp_path / "drop_probes.json").read_text())
    assert len(log) == total
    assert not list(tmp_path.glob("*.damaged-*")) and not list(tmp_path.glob("*.tmp"))


def test_parallel_hop_log_saves_keep_every_entry(tmp_path, monkeypatch):
    monkeypatch.setattr(hop_loss, "LOG_FILE", tmp_path / "hop_log.json")
    monkeypatch.setattr(archive, "folder", lambda: tmp_path / "archive")
    total = _hammer(hop_loss.save)
    assert len(json.loads((tmp_path / "hop_log.json").read_text())) == total


def test_failed_write_leaves_old_file(tmp_path):
    path = tmp_path / "x.json"
    archive.write_log(path, [1, 2])
    try:
        archive.write_log(path, [object()])
    except TypeError:
        pass
    assert json.loads(path.read_text()) == [1, 2] and not list(tmp_path.glob("*.tmp"))
