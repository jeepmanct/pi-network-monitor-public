"""The Run test menu must call the API the way the API accepts it.

PR #127 made /run/* POST-only; the page kept sending GET, so every
test failed with 405 in the browser while the server-side tests passed.
"""
import re
from pathlib import Path

from monitor_api import app

PAGE = (Path(__file__).resolve().parents[1] / "web" / "index.html").read_text()


def trigger_action_body():
    start = PAGE.index("async function triggerAction(")
    return PAGE[start:PAGE.index("\n    }\n", start)]


def test_run_routes_are_post_only():
    methods = {r.rule: r.methods - {"HEAD", "OPTIONS"} for r in app.url_map.iter_rules() if r.rule.startswith("/run/")}
    assert methods and all(m == {"POST"} for m in methods.values())


def test_page_sends_post_for_run_tests():
    body = trigger_action_body()
    assert "/run/${action}" in body
    assert re.search(r"method:\s*'POST'", body)
    assert "fetch(url)" not in body and "authedFetch(url)" not in body
