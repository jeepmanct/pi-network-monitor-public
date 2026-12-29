"""Browser tests must not leave Chromium folders behind: each launch gets a throwaway profile, removed even after a timeout."""
import subprocess
from pathlib import Path

import conftest
import pytest


@pytest.mark.parametrize("times_out", [False, True])
def test_each_launch_has_its_own_profile_and_removes_it(monkeypatch, times_out):
    profiles = []

    def fake_run(cmd, **kw):
        profile = Path(next(a for a in cmd if a.startswith("--user-data-dir=")).split("=", 1)[1])
        assert profile.is_dir()
        (profile / "Default").mkdir()
        (profile / "Default" / "Cache").write_text("x")
        profiles.append(profile)
        if times_out:
            raise subprocess.TimeoutExpired(cmd, 90)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(conftest, "CHROME", "chromium")
    monkeypatch.setattr(conftest.subprocess, "run", fake_run)
    for _ in range(2):
        if times_out:
            with pytest.raises(pytest.skip.Exception):
                conftest.run_chromium("about:blank")
        else:
            conftest.run_chromium("about:blank")
    assert len(set(profiles)) == 2 and not any(p.exists() for p in profiles)
