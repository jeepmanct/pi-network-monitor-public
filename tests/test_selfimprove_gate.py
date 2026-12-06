"""The gate: allow/deny cases, line cap, denylist, dependencies. Pure functions, no git, no network."""
import selfimprove_gate as g
from selfimprove_gate import FileChange, Facts

KNOWN = frozenset({"json", "graph_tiles", "requests", "flask"})


def facts(files, tests=True, **kw):
    base = dict(head_ref="selfimprove/x", base_ref="master", files=files, tests_passed=tests, known_modules=KNOWN)
    base.update(kw)
    return Facts(**base)


def fc(path, a=3, d=2, lines=(), **kw):
    lines = list(lines)
    if path.endswith(".py") and lines and "new_source" not in kw:
        kw["new_source"] = "\n".join(lines) + "\n"
        kw["added_linenos"] = list(range(1, len(lines) + 1))
    return FileChange(path, a, d, added_lines=lines, **kw)


def test_ui_wording_is_allowed():
    d = g.decide(facts([fc("web/health.html", lines=["<p>Nothing is wrong</p>"])]))
    assert d.allowed and d.category == "ui_wording_css"


def test_css_and_rendering_and_cleanup_allowed():
    assert g.decide(facts([fc("web/style.css", lines=[".a{color:red}"])])).allowed
    assert g.decide(facts([fc("src/graphs.py", lines=["_cache = {}"])])).category == "rendering_and_caching"
    d = fc("src/devices.py", a=0, d=2, deleted_linenos=[4, 5], deleted_lines=["import os", "import re"])
    assert g.decide(facts([d], unused={"src/devices.py": {4, 5}})).category == "unused_code"


def test_failing_tests_refuse():
    d = g.decide(facts([fc("web/health.html")], tests=False))
    assert not d.allowed and "tests" in d.text()


def test_line_cap_is_total_of_added_and_deleted():
    assert g.decide(facts([fc("web/a.html", a=30, d=30)])).allowed
    d = g.decide(facts([fc("web/a.html", a=30, d=31)]))
    assert not d.allowed and "61 lines" in d.text()
    assert not g.decide(facts([fc("web/a.html", 40, 0), fc("web/b.html", 21, 0)])).allowed


def test_file_cap():
    assert not g.decide(facts([fc(f"web/p{i}.html", 1, 1) for i in range(5)])).allowed


def test_denylist_beats_allowlist():
    for path in ["src/alerts.py", "src/mailer.py", "src/notify.py", "src/evidence.py", "src/abuse_report.py", "src/share.py",
                 "src/share_live.py", "src/gateway.py", "src/apiauth.py", "scripts/backup.sh", "scripts/update.sh", "data/x.txt",
                 "systemd/a.service.in", "src/selfimprove.py", "src/selfimprove_gate.py", "tests/test_selfimprove_gate.py",
                 "requirements.txt", "install.sh", "bin/netmon", "web/auth.js", "web/share_more.html", "netmon.conf.example",
                 "tests/conftest.py", ".github/workflows/x.yml", "src/config.py", "web/foo/settings.json", "scripts/units.sh"]:
        d = g.decide(facts([fc(path, 1, 1)]))
        assert not d.allowed, path


def test_unlisted_paths_are_refused_by_default():
    for path in ["README.md", "src/sub/x.py", "web/app.js", "web/img/a.png", "other/x.py", "/etc/passwd", "../x.py", "web/../src/alerts.py"]:
        assert not g.decide(facts([fc(path, 1, 1)])).allowed, path


def test_rename_into_denied_area_is_seen_as_both_paths():
    rows = g.parse_numstat("0\t4\tsrc/netcheck.py\n4\t0\tsrc/alerts.py\n", "", "")
    assert not g.decide(facts(rows)).allowed


# --- review of 2026-12-05: each of these was ALLOWED before and must now be refused ---------------------------------------------
def test_deleting_unflagged_lines_in_a_module_is_refused():
    d = fc("src/devices.py", a=0, d=3, deleted_linenos=[10, 11, 12], deleted_lines=["x = 1", "y = 2", "z = 3"])
    assert not g.decide(facts([d])).allowed                                     # ruff flagged nothing
    assert not g.decide(facts([d], unused={"src/devices.py": {10, 11}})).allowed  # one line outside the flagged range
    assert g.decide(facts([d], unused={"src/devices.py": {10, 11, 12}})).allowed


def test_deleting_a_flagged_line_that_touches_something_active_is_refused():
    d = fc("src/devices.py", a=0, d=1, deleted_linenos=[3], deleted_lines=["result = alerts.deliver(a)"])
    assert not g.decide(facts([d], unused={"src/devices.py": {3}})).allowed


def test_influx_writing_collectors_and_number_modules_are_denied():
    for path in ["src/netcheck.py", "src/speed_logger.py", "src/path_monitor.py", "src/dns_check.py", "src/link_health.py",
                 "src/sys_monitor.py", "src/modem_stats.py", "src/device_scan.py", "src/lan_speed.py", "src/multi_speed.py",
                 "src/net_advanced.py", "src/pi_health.py", "src/baseline.py", "src/quality.py",
                 "src/sla.py", "src/outage_summary.py", "src/outage_insights.py", "src/insights.py", "src/trends.py",
                 "src/weekly_report.py", "src/monthly_report.py"]:
        assert not g.decide(facts([fc(path, 0, 2, deleted_linenos=[1, 2], deleted_lines=["a", "b"])], unused={path: {1, 2}})).allowed, path
        assert not g.decide(facts([fc(path, 1, 1, lines=["x = 1"])])).allowed, path
    for path in ["src/graphs.py", "src/graph_tiles.py", "src/outage_charts.py", "src/outage_patterns.py", "src/weather_report.py"]:
        assert g.decide(facts([fc(path, 1, 1, lines=["x = 1"])])).allowed, path


def test_javascript_logic_inside_script_blocks_is_refused():
    assert not g.decide(facts([fc("web/a.html", lines=["el.innerHTML = data.name;"])])).allowed
    assert not g.decide(facts([fc("web/a.html", lines=["  label.textContent = x;"], script_added=1)])).allowed
    for line in ["x.outerHTML = y", "document.write(a)", "window.location = a", "img.src = a", "a.href = b"]:
        assert not g.decide(facts([fc("web/a.html", lines=[line])])).allowed, line
    assert g.decide(facts([fc("web/a.html", lines=["<p>Plain wording</p>"], script_added=0)])).allowed


def test_script_line_numbers():
    html = "<p>a</p>\n<script>\nlet x;\n</script>\n<p>b</p>\n<script src=x></script>\n"
    assert g.script_line_numbers(html) == {2, 3, 4, 6}


def test_hidden_python_tricks_are_refused_by_the_parser():
    for src in ['x = "#"; __import__("os").system("id")', 'getattr(__builtins__, "ex"+"ec")("1")', 'f = getattr(a, "b")',
                'import os', 'from os import path', 'y = globals()', 'z = a.__class__.__bases__', 'open("x", "w")', 'p.write_text("x")',
                'import socket', 'shutil.rmtree(p)']:
        c = FileChange("src/graphs.py", 1, 0, added_lines=[src], added_linenos=[1], new_source=src + "\n")
        assert not g.decide(facts([c])).allowed, src
    c = FileChange("src/graphs.py", 1, 0, added_lines=["def f(:"], added_linenos=[1], new_source="def f(:\n")
    assert not g.decide(facts([c])).allowed
    c = FileChange("src/graphs.py", 1, 0, added_lines=["x = 1"], added_linenos=[1], new_source=None)
    assert not g.decide(facts([c])).allowed


def test_parser_only_judges_added_lines_not_the_untouched_rest_of_the_file():
    src = "import os\nx = os.getcwd()\ny = 2\n"
    c = FileChange("src/graphs.py", 1, 1, added_lines=["y = 2"], added_linenos=[3], new_source=src)
    assert g.decide(facts([c])).allowed


def test_importing_a_never_automatic_module_is_refused():
    for line in ["import events", "from alerts import deliver", "import mailer", "from share_live import x", "import selfimprove"]:
        d = g.decide(facts([fc("src/graphs.py", lines=[line])], known_modules=KNOWN | {"events", "alerts", "mailer", "share_live", "selfimprove"}))
        assert not d.allowed, line
    assert g.decide(facts([fc("src/graphs.py", lines=["import graph_tiles"])])).allowed
    assert not g.decide(facts([fc("src/graphs.py", lines=["import config"])], known_modules=KNOWN | {"config"})).allowed


def test_dangerous_added_lines_refused():
    for line in ["import subprocess", "os.system('x')", "open(p, 'w')", "json.dump(x, f)", "from mailer import send", "eval(x)",
                 "p.write_text('x')", "requests.post(u)"]:
        d = g.decide(facts([fc("src/graphs.py", lines=[line])]))
        assert not d.allowed, line
    for line in ["<script>x</script>", "fetch('/api/x')", "<a href='https://evil.example'>", "onclick=go()", "background:url(x)"]:
        assert not g.decide(facts([fc("web/a.html", lines=[line])])).allowed, line


def test_comments_are_scanned_too_nothing_is_cut_at_a_hash():
    assert not g.decide(facts([fc("src/graphs.py", lines=["x = 1  # was: subprocess"])])).allowed
    assert not g.decide(facts([fc("src/graphs.py", lines=["x = subprocess.run(a)"])])).allowed


def test_new_dependency_refused_but_known_and_stdlib_allowed():
    assert g.decide(facts([fc("src/graphs.py", lines=["import json", "from collections import Counter", "import graph_tiles"])])).allowed
    d = g.decide(facts([fc("src/graphs.py", lines=["import numpy as np"])]))
    assert not d.allowed and "numpy" in d.text()
    assert not g.decide(facts([fc("src/graphs.py", lines=["from pandas import DataFrame"])])).allowed


def test_cleanup_must_be_pure_deletion():
    flagged = {"src/devices.py": set(range(1, 11))}
    ok = fc("src/devices.py", a=0, d=10, deleted_linenos=list(range(1, 11)), deleted_lines=["import os"] * 10)
    assert g.decide(facts([ok], unused=flagged)).allowed
    one_added = fc("src/devices.py", a=1, d=10, deleted_linenos=list(range(1, 11)), deleted_lines=["import os"] * 10, lines=["x = 1"])
    assert not g.decide(facts([one_added], unused=flagged)).allowed


# --- second review of 2026-12-05 ---------------------------------------------------------------------------------------------------
def test_pure_additions_are_never_a_cleanup():
    early_return = fc("src/incidents.py", a=1, d=0, lines=["    return None"], new_source="def poll():\n    return None\n    do_work()\n", added_linenos=[2])
    assert not g.decide(facts([early_return])).allowed
    guard = fc("src/devices.py", a=3, d=0, lines=["    if x:", "        return", "    y = 1"], new_source="def f(x):\n    if x:\n        return\n    y = 1\n",
               added_linenos=[2, 3, 4])
    assert not g.decide(facts([guard])).allowed


def test_deleting_a_line_that_is_not_an_unused_import_is_refused_even_if_it_looks_harmless():
    # `r = rec.save(x)` is what ruff F841 would flag; only F401 ranges are now collected, so nothing is flagged and the deletion is refused
    d = fc("src/devices.py", a=0, d=1, deleted_linenos=[7], deleted_lines=["    r = rec.save(x)"])
    assert not g.decide(facts([d], unused={"src/devices.py": set()})).allowed


def test_wording_that_merely_says_location_is_fine_but_redirects_are_not():
    assert g.decide(facts([fc("web/a.html", lines=["<p>Your location is found from the public IP.</p>"])])).allowed
    for line in ["window.location = x", "location.href = y", "document.location.replace(z)", "location = '/x'"]:
        assert not g.decide(facts([fc("web/a.html", lines=[line])])).allowed, line


def test_new_files_deleted_files_and_modes():
    assert not g.decide(facts([fc("web/new.html", old_mode="000000")])).allowed
    assert not g.decide(facts([fc("web/a.html", new_mode="000000")])).allowed
    assert not g.decide(facts([fc("web/a.html", old_mode="100644", new_mode="100755")])).allowed
    assert not g.decide(facts([fc("web/a.html", new_mode="120000")])).allowed      # symlink
    assert not g.decide(facts([FileChange("web/a.png", 0, 0, binary=True)])).allowed


def test_tests_may_be_added_not_weakened():
    assert g.decide(facts([fc("tests/test_new.py", a=20, d=0, old_mode="000000")])).category == "tests_added"
    assert not g.decide(facts([fc("tests/test_new.py", a=2, d=1)])).allowed


def test_one_kind_of_change_per_pull_request():
    d = g.decide(facts([fc("web/a.html", lines=["x"]), fc("src/graphs.py", lines=["y = 1"])]))
    assert not d.allowed and "one kind" in d.text()


def test_branch_repo_and_draft_rules():
    assert not g.decide(facts([fc("web/a.html")], head_ref="feature/x")).allowed
    assert not g.decide(facts([fc("web/a.html")], base_ref="main")).allowed
    assert not g.decide(facts([fc("web/a.html")], same_repo=False)).allowed
    assert not g.decide(facts([fc("web/a.html")], draft=True)).allowed
    assert not g.decide(facts([])).allowed


def test_all_reasons_are_reported():
    d = g.decide(facts([fc("src/alerts.py", 50, 50)], tests=False))
    assert len(d.reasons) >= 3


def test_parse_numstat_reads_modes_and_added_lines():
    numstat = "2\t1\tweb/a.html\n-\t-\tweb/i.png\n"
    raw = ":100644 100755 aaa bbb M\tweb/a.html\n:000000 100644 000 ccc A\tweb/i.png\n"
    patch = ("diff --git a/web/a.html b/web/a.html\n--- a/web/a.html\n+++ b/web/a.html\n@@ -3,1 +3,2 @@\n-old\n--- a deleted line starting with dashes\n"
             "+new line\n+another\n")
    rows = g.parse_numstat(numstat, raw, patch)
    assert rows[0].new_mode == "100755" and rows[0].added_lines == ["new line", "another"]
    assert rows[0].added_linenos == [3, 4] and rows[0].deleted_linenos == [3, 4] and rows[0].deleted_lines[1].startswith("-- a deleted")
    assert rows[1].binary and rows[1].old_mode == "000000"


def test_the_feature_protects_itself(tmp_path):
    root = tmp_path
    (root / "src").mkdir()
    for n in ("selfimprove_gate.py", "selfimprove.py"):
        (root / "src" / n).write_text("a")
    first = g.fingerprint(root)
    (root / "src" / "selfimprove_gate.py").write_text("b")
    assert g.fingerprint(root) != first
