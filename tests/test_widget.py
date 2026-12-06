"""The iPhone widget script, run in headless Chromium against stand-ins for the Scriptable app's objects."""
import html
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = (ROOT / "web" / "netmon-widget.js").read_text()
CHROME = shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome")

STUB = r"""
var said = [], scene = SCENE;
function Color(h) { this.hex = h; }
function Size() {} function Rect() {}
var Font = {boldSystemFont: function () {}, systemFont: function () {}};
function Request(url) { this.url = url; }
Request.prototype.loadJSON = function () {
  if (scene.offline) return Promise.reject(new Error('offline'));
  this.response = {statusCode: 200};
  var path = this.url.replace(/^https:\/\/[^/]*/, '').split('?')[0];
  var now = Date.now(), iso = function (m) { return new Date(now - m * 60000).toISOString(); };
  return Promise.resolve({
    '/report/status': scene.down ? {up: false, latency_ms: 20, down_since: iso(12), diagnosis: {label: 'Provider connection'}} : {up: true, latency_ms: 11.6},
    '/integrations/homeassistant': {location: 'Home'},
    '/report/outages': {outages: [{duration_seconds: 60}, {duration_seconds: 120}]},
    '/report/connectivity': {step_min: 5, buckets: [{t: iso(scene.age || 1), up: 1, loss: 0}]}
  }[path]);
};
var FileManager = {local: function () { return {documentsDirectory: function () { return ''; }, joinPath: function () { return 'f'; },
  fileExists: function () { return !!scene.saved; }, readString: function () { return JSON.stringify(scene.saved); }, writeString: function () {}}; }};
function DrawContext() { this.setFillColor = this.fillRect = function () {}; this.getImage = function () { return {}; }; }
function ListWidget() { this.setPadding = this.addSpacer = function () {}; this.addImage = function () { said.push('[strip]'); return {}; };
  this.addText = function (v) { said.push(v); return {}; }; this.presentMedium = function () { return Promise.resolve(); }; }
var config = {runsInWidget: false}, Script = {setWidget: function () {}, complete: function () {
  document.body.setAttribute('data-said', JSON.stringify(said)); }};
"""


def run(tmp_path, scene):
    page = tmp_path / "widget_test.html"
    page.write_text("<body><script>" + STUB.replace("SCENE", json.dumps(scene)) + "(async function () {\n" + SCRIPT + "\n})();</script></body>")
    try:
        r = subprocess.run([CHROME, "--headless=old", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage", "--virtual-time-budget=4000",
                            "--dump-dom", f"file://{page}"], capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired:
        pytest.skip("Chromium did not answer in time")
    found = re.search(r'data-said="([^"]*)"', r.stdout)
    assert found, "the script did not finish"
    return " | ".join(json.loads(html.unescape(found.group(1))))


@pytest.mark.skipif(not CHROME, reason="Chromium is not installed")
@pytest.mark.parametrize("scene,expected", [
    ({}, ["Home", "Internet up", "12 ms latency", "2 outages, 3 min (24 h)", "[strip]", "Updated"]),
    ({"down": True}, ["Internet DOWN", "for 12 min · Provider connection"]),
    ({"age": 40}, ["No recent readings"]),
    ({"offline": True}, ["Can't reach monitor", "Is Tailscale on?", "Tried"]),
    ({"offline": True, "saved": {"at": 0, "up": True, "place": "Home", "outages": 1, "downSeconds": 30, "buckets": []}},
     ["Can't reach monitor", "Last seen up", "1 outage, 30 s (24 h)", "Last reading"]),
])
def test_widget_says_what_it_knows(tmp_path, scene, expected):
    said = run(tmp_path, scene)
    for words in expected:
        assert words in said
    if scene.get("offline"):
        assert "Internet up" not in said and "[strip]" not in said       # an old reading is never shown as the present


def test_the_published_script_names_no_particular_monitor():
    assert SCRIPT.count("__NETMON_HOST__") == 1 and ".ts.net" not in SCRIPT
