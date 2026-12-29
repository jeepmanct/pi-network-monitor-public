"""Test harness: every test runs against a throwaway data directory and a fake
InfluxDB, so tests can never touch real data or the network.

The environment must be set BEFORE any monitor module is imported (they read
paths and URLs from config at import time), which is why it happens at the top
of this file.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_TMP = Path(tempfile.mkdtemp(prefix="netmon-tests-"))
os.environ.update({
    "NETMON_CONF": str(_TMP / "netmon.conf"),       # does not exist: defaults only
    "NETMON_DATA_DIR": str(_TMP / "data"),
    "NETMON_LOG_DIR": str(_TMP / "logs"),
    "NETMON_INFLUX_URL": "http://127.0.0.1:9",      # nothing listens here
    "NETMON_NTFY_TOPIC": "",
    "NETMON_SYSTEMD_USER_DIR": str(_TMP / "systemd-user"),
    "NETMON_AUTH_MODE": "always",                    # the Flask test client looks like loopback; the login tests need the login enforced (test_api_auth.py covers the tailnet mode)
})
sys.path.insert(0, str(ROOT / "src"))

import config  # noqa: E402
import network_id
import web_check  # noqa: E402
import requests  # noqa: E402

NET = "net-test0001"
CHROME = shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome")


def run_chromium(*args):
    """Run headless Chromium once with a throwaway profile and return the finished process.

    Without a profile folder of its own, each launch leaves a new one behind in ~/.cache/chromium-headless and
    ~/.config/chromium-headless; that filled 11 GB of the Pi's card in three weeks.
    """
    with tempfile.TemporaryDirectory(prefix="chromium-", dir=_TMP, ignore_cleanup_errors=True) as profile:
        try:
            return subprocess.run([CHROME, "--headless=old", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
                                   f"--user-data-dir={profile}", *args], capture_output=True, text=True, timeout=90)
        except subprocess.TimeoutExpired:
            pytest.skip("Chromium did not answer in time")


def pytest_sessionfinish(session, exitstatus):
    shutil.rmtree(_TMP, ignore_errors=True)


class FakeResponse:
    def __init__(self, payload=None, status=200):
        self._payload, self.status_code = payload if payload is not None else {}, status
        self.text = json.dumps(self._payload)
        self.ok = status < 400

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}")


class FakeInflux:
    """Stands in for requests.get/post. Records writes; answers queries from registered handlers."""

    def __init__(self):
        self.writes, self.queries, self.handlers, self.other_posts = [], [], [], []

    def on_query(self, contains, rows=None, columns=("time", "v"), tags=None):
        """Answer any InfluxQL query containing `contains` with these rows (list of dicts or tuples)."""
        self.handlers.append((contains, rows or [], columns, tags))

    def _series(self, rows, columns, tags):
        if not rows:
            return {"results": [{"statement_id": 0}]}
        values = [[r.get(c) for c in columns] if isinstance(r, dict) else list(r) for r in rows]
        s = {"name": "m", "columns": list(columns), "values": values}
        if tags:
            s["tags"] = tags
        return {"results": [{"statement_id": 0, "series": [s]}]}

    def get(self, url, params=None, **kw):
        q = (params or {}).get("q", "")
        self.queries.append(q)
        for contains, rows, columns, tags in reversed(self.handlers):
            if contains in q:
                return FakeResponse(self._series(rows, columns, tags))
        return FakeResponse({"results": [{"statement_id": 0}]})

    def post(self, url, data=None, json=None, **kw):
        if "/write" in url:
            self.writes.append(data if isinstance(data, str) else (data or b"").decode() if data else "")
        else:
            self.other_posts.append((url, data, json))
        return FakeResponse({}, 204)

    def written(self, measurement):
        return [line for blob in self.writes for line in blob.splitlines() if line.startswith(measurement + ",")]


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    """Fresh data dir, a fixed network id, and no real HTTP for every test."""
    for p in config.DATA_DIR.iterdir():
        shutil.rmtree(p) if p.is_dir() else p.unlink()
    config.STATE_DIR.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(network_id, "_compute_network_id", lambda: NET)
    monkeypatch.setattr(network_id, "CACHE_TTL", 0)
    fake = FakeInflux()
    monkeypatch.setattr(requests, "get", fake.get)
    monkeypatch.setattr(requests, "post", fake.post)
    monkeypatch.setattr(web_check, "_tcp", lambda ip: None)
    monkeypatch.setattr(web_check, "_https", lambda host, path: None)
    yield fake


@pytest.fixture
def influx(isolated):
    return isolated


@pytest.fixture
def net():
    return NET


@pytest.fixture
def register_networks():
    """Put networks in the registry: register_networks("net-a", "net-b")."""
    def _reg(*ids):
        for i in ids:
            network_id._register_if_new(i)
    return _reg
