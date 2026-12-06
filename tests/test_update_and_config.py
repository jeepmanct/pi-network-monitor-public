"""The safe-update script (in a scratch repository) and the config validator."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import configcheck

ROOT = Path(__file__).resolve().parent.parent


# --------------------------------------------------------------------- configcheck
def test_valid_config_passes():
    errors, warnings = configcheck.check({"WEB_PORT": "8080", "API_PORT": "5050", "INFLUX_URL": "http://localhost:8086",
                                          "DNS_RESOLVERS": "router,system,1.1.1.1", "BACKUP_TARGET": "pi@nas:/srv/backups"})
    assert errors == []


def test_bad_values_are_reported_clearly():
    errors, warnings = configcheck.check({"WEB_PORT": "99999", "INFLUX_URL": "localhost:8086", "BACKUP_TARGET": "nas/backups",
                                          "NTFY_EVENTS": "outage,bogus", "PLAN_DOWN_MBPS": "fast", "API_PORT": "8080", "DNS_RESOLVERS": "ok,bad one"})
    text = "\n".join(errors)
    for needle in ("WEB_PORT=99999", "INFLUX_URL=localhost:8086", "BACKUP_TARGET", "NTFY_EVENTS", "PLAN_DOWN_MBPS"):
        assert needle in text
    assert any("DNS_RESOLVERS" in e for e in errors)


def test_typos_get_a_suggestion_and_same_ports_are_rejected():
    errors, warnings = configcheck.check({"WEB_PROT": "8080", "WEB_PORT": "5050", "API_PORT": "5050"})
    assert any("did you mean WEB_PORT" in w for w in warnings)
    assert any("must be different" in e for e in errors)


def test_the_shipped_example_config_validates():
    path = ROOT / "netmon.conf.example"
    assert configcheck.check(configcheck.read(path))[0] == []


# ----------------------------------------------------------------------- update.sh
def sh(cmd, cwd, env=None, check=True):
    r = subprocess.run(cmd, cwd=cwd, shell=True, capture_output=True, text=True, env={**os.environ, **(env or {})})
    if check and r.returncode != 0:
        raise AssertionError(f"{cmd}\n{r.stdout}\n{r.stderr}")
    return r


def make_project(tmp_path):
    """A tiny stand-in for the real project: origin + clone, with stub install/doctor scripts."""
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    sh(f"git init -q --bare -b master {origin}", tmp_path)
    sh(f"git clone -q {origin} {work}", tmp_path)
    for d in ("scripts", "src", "bin", "tests"):
        (work / d).mkdir()
    shutil.copy(ROOT / "scripts" / "update.sh", work / "scripts" / "update.sh")
    (work / "requirements.txt").write_text("")
    (work / "requirements-dev.txt").write_text("")
    (work / "src" / "configcheck.py").write_text("import sys; sys.exit(0)\n")
    (work / "src" / "thing.py").write_text("VALUE = 1\n")
    (work / "tests" / "test_thing.py").write_text("import sys\nsys.path.insert(0, 'src')\nimport thing\n\ndef test_value():\n    assert thing.VALUE >= 1\n")
    (work / "install.sh").write_text("#!/bin/bash\ntouch .installed\n")
    (work / "bin" / "netmon").write_text('#!/bin/bash\n[ "$1" = doctor ] && [ -f src/healthy.flag ] && exit 0\nexit 1\n')
    (work / "src" / "healthy.flag").write_text("")
    for f in ("install.sh", "bin/netmon", "scripts/update.sh"):
        os.chmod(work / f, 0o755)
    (work / ".gitignore").write_text(".installed\n")
    sh("git add -A && git -c user.email=t@t -c user.name=t commit -qm base && git push -q origin HEAD:master && git branch -q -u origin/master", work)
    # a second clone plays the developer pushing updates
    dev = tmp_path / "dev"
    sh(f"git clone -q {origin} {dev}", tmp_path)
    return work, dev


def push(dev, files, msg="update"):
    for name, content in files.items():
        p = dev / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    sh(f"git add -A && git -c user.email=t@t -c user.name=t commit -qm '{msg}' && git push -q origin HEAD:master", dev)


ENV = {"NETMON_PY": sys.executable, "UPDATE_SKIP_PIP": "1", "UPDATE_VERIFY_TRIES": "2", "UPDATE_VERIFY_SLEEP": "0"}


def update(work, *args):
    return sh("bash scripts/update.sh " + " ".join(args), work, ENV, check=False)


def head(work):
    return sh("git rev-parse HEAD", work).stdout.strip()


def test_up_to_date_changes_nothing(tmp_path):
    work, _ = make_project(tmp_path)
    r = update(work)
    assert r.returncode == 0 and "Already up to date" in r.stdout


def test_dirty_tree_is_refused_and_untouched(tmp_path):
    work, dev = make_project(tmp_path)
    push(dev, {"src/thing.py": "VALUE = 2\n"})
    (work / "src" / "thing.py").write_text("VALUE = 99  # my local edit\n")
    before = head(work)
    r = update(work)
    assert r.returncode == 1 and "uncommitted changes" in r.stderr
    assert head(work) == before and "99" in (work / "src" / "thing.py").read_text()      # my edit survived


def test_check_mode_applies_nothing(tmp_path):
    work, dev = make_project(tmp_path)
    push(dev, {"src/thing.py": "VALUE = 2\n"}, "good change")
    before = head(work)
    r = update(work, "--check")
    assert r.returncode == 0 and "good change" in r.stdout and head(work) == before


def test_good_update_is_applied_and_verified(tmp_path):
    work, dev = make_project(tmp_path)
    push(dev, {"src/thing.py": "VALUE = 2\n"})
    r = update(work)
    assert r.returncode == 0 and "All checks pass" in r.stdout
    assert (work / ".installed").exists() and head(work) == sh("git rev-parse origin/master", work).stdout.strip()


def test_update_that_fails_its_own_tests_is_rejected_before_applying(tmp_path):
    work, dev = make_project(tmp_path)
    before = head(work)
    push(dev, {"src/thing.py": "VALUE = 0\n"}, "breaks the test")
    r = update(work)
    assert r.returncode == 1 and "failed its own tests" in r.stderr
    assert head(work) == before and not (work / ".installed").exists()    # never reached install


def test_update_that_does_not_compile_is_rejected(tmp_path):
    work, dev = make_project(tmp_path)
    before = head(work)
    push(dev, {"src/thing.py": "VALUE = (\n"}, "syntax error")
    r = update(work)
    assert r.returncode == 1 and "does not compile" in r.stderr and head(work) == before


def test_unhealthy_system_after_update_rolls_back(tmp_path):
    work, dev = make_project(tmp_path)
    before = head(work)
    push(dev, {"src/healthy.flag": None} if False else {"src/thing.py": "VALUE = 2\n"}, "good code")
    sh("git rm -q src/healthy.flag && git -c user.email=t@t -c user.name=t commit -qm 'breaks health' && git push -q origin HEAD:master", dev)
    r = update(work)
    assert r.returncode == 1 and "rolled back" in r.stderr
    assert head(work) == before and (work / "src" / "healthy.flag").exists()


def test_live_folder_is_unchanged_while_the_new_version_is_tested(tmp_path):
    """The web server serves from the live folder, so new pages must not appear there before the API is restarted."""
    work, dev = make_project(tmp_path)
    probe = (f"from pathlib import Path\n\ndef test_live_is_still_old():\n    live = Path({str(work)!r})\n"
             "    assert not (live / 'web' / 'new.html').exists()\n    assert (live / 'src' / 'thing.py').read_text() == 'VALUE = 1\\n'\n"
             "    assert Path.cwd() != live and Path('web/new.html').exists()\n")
    push(dev, {"src/thing.py": "VALUE = 2\n", "web/new.html": "new", "tests/test_probe.py": probe})
    r = sh("bash scripts/update.sh", work, {**ENV, "UPDATE_NO_APPLY": "1"}, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (work / "web" / "new.html").exists() and not (work / ".installed").exists()


@pytest.mark.parametrize("value", [0, 2])
def test_temporary_folder_is_removed_whether_or_not_the_update_passes(tmp_path, value):
    work, dev = make_project(tmp_path)
    push(dev, {"src/thing.py": f"VALUE = {value}\n"})
    update(work)
    assert len(sh("git worktree list", work).stdout.splitlines()) == 1


def test_edit_made_to_the_live_folder_during_testing_stops_the_update(tmp_path):
    work, dev = make_project(tmp_path)
    before = head(work)
    meddle = f"from pathlib import Path\n\ndef test_meddle():\n    Path({str(work / 'src' / 'thing.py')!r}).write_text('VALUE = 99\\n')\n"
    push(dev, {"tests/test_meddle.py": meddle})
    r = update(work)
    assert r.returncode == 1 and "changed while testing" in r.stderr
    assert head(work) == before and "99" in (work / "src" / "thing.py").read_text() and not (work / ".installed").exists()
