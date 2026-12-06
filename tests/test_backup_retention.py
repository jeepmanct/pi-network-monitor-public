"""Backups taken by `netmon update` must not push the daily ones out."""
import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run(app, tools, **env):
    clean = {k: v for k, v in os.environ.items() if not k.startswith("BACKUP_")}
    r = subprocess.run(["bash", str(app / "scripts" / "backup.sh")], capture_output=True, text=True, timeout=60,
                       env={**clean, "PATH": f"{tools}:{os.environ['PATH']}", **env})
    assert r.returncode == 0, r.stdout + r.stderr


def test_update_and_daily_backups_are_pruned_apart(tmp_path):
    app, tools = tmp_path / "app", tmp_path / "tools"
    (app / "scripts").mkdir(parents=True)
    tools.mkdir()
    shutil.copy(ROOT / "scripts" / "backup.sh", app / "scripts")
    for name in ("influxd", "curl"):                       # never touch the real database
        (tools / name).write_text("#!/bin/sh\nexit 0\n")
        (tools / name).chmod(0o755)
    (app / "netmon.conf").write_text("BACKUP_KEEP=3\nBACKUP_KEEP_UPDATE=2\n")
    folder = app / "data" / "backups"
    folder.mkdir(parents=True)
    for i, prefix in enumerate(["netmon-"] * 4 + ["netmon-update-"] * 4):
        f = folder / f"{prefix}20260101-00000{i}.tar.gz"
        f.write_text("x")
        os.utime(f, (1_700_000_000 + i, 1_700_000_000 + i))

    def names():
        all_ = sorted(p.name for p in folder.iterdir())
        return [n for n in all_ if "update" not in n], [n for n in all_ if "update" in n]

    run(app, tools, BACKUP_KIND="update")
    daily, update = names()
    assert len(daily) == 4 and len(update) == 2            # an update prunes only update backups
    run(app, tools)
    daily, update = names()
    assert len(daily) == 3 and len(update) == 2
    assert "netmon-20260101-000000.tar.gz" not in daily and "netmon-20260101-000003.tar.gz" in daily


def test_backup_includes_the_json_history_files(tmp_path):
    import tarfile
    app, tools = tmp_path / "app", tmp_path / "tools"
    (app / "scripts").mkdir(parents=True)
    tools.mkdir()
    shutil.copy(ROOT / "scripts" / "backup.sh", app / "scripts")
    for name in ("influxd", "curl"):
        (tools / name).write_text("#!/bin/sh\nexit 0\n")
        (tools / name).chmod(0o755)
    (app / "data").mkdir()
    (app / "data" / "outage_log.json").write_text('{"outages": []}')
    (app / "data" / "events.json").write_text("[]")
    run(app, tools)
    (tarball,) = (app / "data" / "backups").glob("netmon-2*.tar.gz")
    with tarfile.open(tarball) as t:
        names = t.getnames()
    assert "./data/outage_log.json" in names and "./data/events.json" in names
    assert "./data/blips.json" not in names                  # absent files are skipped, not an error
