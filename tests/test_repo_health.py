"""Guards on the repository itself: things that broke before or would break an install."""
import compileall
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_every_python_file_compiles():
    assert compileall.compile_dir(str(ROOT / "src"), quiet=1, force=True)
    assert compileall.compile_dir(str(ROOT / "scripts"), quiet=1, force=True)


def test_shell_scripts_have_valid_syntax():
    for f in [ROOT / "install.sh", ROOT / "uninstall.sh", ROOT / "bin" / "netmon", *(ROOT / "scripts").glob("*.sh")]:
        r = subprocess.run(["bash", "-n", str(f)], capture_output=True, text=True)
        assert r.returncode == 0, f"{f.name}: {r.stderr}"


def test_systemd_units_match_the_unit_list():
    units = (ROOT / "scripts" / "units.sh").read_text()
    timers = re.search(r'TIMER_LIST="([^"]+)"', units).group(1).split()
    services = re.search(r'SERVICE_LIST="([^"]+)"', units).group(1).split()
    for t in timers:
        assert (ROOT / "systemd" / f"{t}.service.in").exists() and (ROOT / "systemd" / f"{t}.timer.in").exists(), t
        assert f"Unit={t}.service" in (ROOT / "systemd" / f"{t}.timer.in").read_text(), t
    for s in services:
        assert (ROOT / "systemd" / f"{s}.service.in").exists(), s
    known = {"@APP_DIR@", "@PYTHON@", "@WEB_PORT@"}
    for f in (ROOT / "systemd").glob("*.in"):
        assert set(re.findall(r"@[A-Z_]+@", f.read_text())) <= known, f.name
        for script in re.findall(r"src/(\w+\.py)", f.read_text()):
            assert (ROOT / "src" / script).exists(), f"{f.name} runs missing src/{script}"


def test_web_pages_follow_the_conventions():
    for f in (ROOT / "web").glob("*.html"):
        text = f.read_text()
        assert "http://${host}" not in text, f"{f.name}: hardcoded http breaks HTTPS access"
        if "NETMON" in text:
            assert 'src="config.js"' in text, f.name


def test_example_config_has_only_known_keys():
    keys = set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]+)=", (ROOT / "netmon.conf.example").read_text(), re.M))
    src = ("".join(p.read_text() for p in (ROOT / "src").glob("*.py")) + "".join(p.read_text() for p in (ROOT / "scripts").glob("*.sh"))
           + (ROOT / "install.sh").read_text() + (ROOT / "bin" / "netmon").read_text())
    for k in keys:
        assert k in src, f"{k} is documented in netmon.conf.example but not used anywhere"


def test_alerts_command_line_exits_cleanly():
    """Regression: the printout after a run once crashed on the '_network' marker in the state file,
    so the timer-run service exited non-zero every minute."""
    import os
    env = dict(os.environ)
    r = subprocess.run([sys.executable, str(ROOT / "src" / "alerts.py")], capture_output=True, text=True, env=env, timeout=120)
    assert r.returncode == 0, r.stderr[-500:]


def test_every_page_is_installable_as_an_app():
    for f in (ROOT / "web").glob("*.html"):
        text = f.read_text()
        if f.name == "share_more.html":                # served only to people with a share link: nothing of the owner's app
            assert not any(a in text for a in ("manifest", "pwa.js", "auth.js", "config.js")), f.name
            continue
        assert 'rel="manifest"' in text and 'src="pwa.js"' in text and 'rel="apple-touch-icon"' in text, f.name


def test_manifest_icons_and_service_worker_shell_exist():
    manifest = json.loads((ROOT / "web" / "manifest.webmanifest").read_text())
    for icon in manifest["icons"]:
        path = ROOT / "web" / icon["src"]
        data = path.read_bytes()
        assert data[:8] == b"\x89PNG\r\n\x1a\n", icon["src"]
        w, h = (int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big"))
        assert f"{w}x{h}" == icon["sizes"], icon["src"]
    for s in manifest["shortcuts"]:
        assert (ROOT / "web" / s["url"]).exists(), s["url"]
    sw = (ROOT / "web" / "sw.js").read_text()
    for name in re.findall(r"'([\w.\-]+\.(?:html|js|webmanifest|png))'", sw.split("const SHELL")[1].split("];")[0]):
        assert (ROOT / "web" / name).exists(), f"service worker caches missing {name}"
    assert "url.origin !== self.location.origin" in sw       # API (another port) must never be cached
    assert "c.put(req, res.clone())" not in sw               # cloning after an await fails: the page has read the body
    assert (ROOT / "web" / "apple-touch-icon.png").exists()
