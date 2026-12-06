#!/usr/bin/env python3
"""The self-improvement gate: a fixed, deterministic yes/no on whether a pull request may be merged and deployed without a human.

Claude's opinion plays no part. The gate is given the facts (what the diff changed, whether the full tests passed, which modules
the project already imports) and answers from the rules below. Everything not named in ALLOW is refused, and anything named in
DENY is refused even if ALLOW would let it through. The rules live in this file on purpose: this file, selfimprove.py and
their tests are themselves on the DENY list, and selfimprove.py records a fingerprint of both when the feature is switched on and
stops deploying if either changes, so a change to the rules always needs a person to look at it and switch the feature on again.

Nothing here runs git, the tests or the network; selfimprove.py collects the facts and calls decide().
"""
import fnmatch
import hashlib
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

MAX_CHANGED_LINES = 60          # lines added plus lines deleted, over the whole pull request
MAX_FILES = 4
MAX_CLEANUP_ADDED = 0           # a clean-up of unused code is pure removal: it may add no lines at all
BRANCH_PREFIX = "selfimprove/"
BASE_BRANCH = "master"

# --- what may be changed without a person looking: (name, patterns, extra rule) ---------------------------------------------
UI_FILES = ("web/*.html", "web/*.css")
UI_EXCLUDED = ("web/share_more.html",)          # served to people outside; never touched here
# Pure drawing modules only. Anything that produces the numbers people read (sla, outage_summary, insights, trends, the weekly and
# monthly reports) is on DENY: outsiders and the provider see those figures.
RENDER_MODULES = ("src/graphs.py", "src/graph_tiles.py", "src/outage_charts.py", "src/outage_patterns.py", "src/weather_report.py")
ALLOW = {
    "ui_wording_css": UI_FILES,
    "rendering_and_caching": RENDER_MODULES,
    "unused_code": ("src/*.py",),               # any module not denied, but only as a (nearly) pure deletion, see below
    "tests_added": ("tests/test_*.py",),        # new tests may be added; existing test lines may not be removed
}

# Checked first; a match here refuses the pull request whatever else is true. Patterns use fnmatch on the repo-relative path
# ("*" also matches "/", so "systemd/*" covers everything under systemd/).
DENY = (
    # alerts, notifications, mail
    "src/alerts.py", "src/snooze.py", "src/notify.py", "src/mailer.py", "src/events.py", "src/daily_summary.py",
    "src/outage_summary.py", "src/outage_insights.py", "src/insights.py", "src/trends.py", "src/sla.py", "src/weekly_report.py",
    "src/monthly_report.py", "src/insights*.py",
    # collectors that write to InfluxDB
    "src/netcheck.py", "src/speed_logger.py", "src/path_monitor.py", "src/dns_check.py", "src/link_health.py", "src/sys_monitor.py",
    "src/modem_stats.py", "src/device_scan.py", "src/lan_speed.py", "src/multi_speed.py", "src/net_advanced.py", "src/pi_health.py",
    "src/baseline.py", "src/quality.py", "src/service_check.py", "src/port_scan.py", "src/wifi_scan.py", "src/weather.py",
    "src/selfcheck.py", "src/review_digest.py", "src/changescore.py", "src/monitor_health.py", "src/powerwatch.py",
    "src/arp_watch.py", "src/device_watch.py", "src/network_change.py",
    # evidence, abuse reports, signed reports
    "src/evidence.py", "src/abuse_report.py", "src/ledger.py", "src/case.py", "src/outage_pdf.py", "src/pdfutil.py",
    "src/outage_diag.py", "src/recovery.py", "src/talking.py", "src/provider*",
    # sharing, gateway, sign-in
    "src/share*.py", "src/gateway.py", "src/apiauth.py", "src/web_server.py", "src/monitor_api.py", "src/netsettings.py",
    "web/auth.js", "web/share*", "web/login*", "web/sw.js", "web/pwa.js", "web/config.js",
    # backups, restore, data files, configuration, collectors' storage
    "scripts/*", "bin/*", "install.sh", "uninstall.sh", "data/*", "logs/*", "*.json", "*.db", "*.conf", "*.conf.example",
    "*.env", ".env*", "src/config.py", "src/configcheck.py", "src/blipmon.py", "src/router_log.py",
    # systemd units, dependencies, repository and tooling settings
    "systemd/*", "requirements*.txt", "pytest.ini", ".github/*", ".claude/*", "CLAUDE.md", ".gitignore", ".git/*", "legacy/*",
    "tests/conftest.py",
    # this feature: the code, its rules and its tests
    "src/selfimprove*.py", "tests/test_selfimprove*.py", "*selfimprove*",
)

# Added lines may not contain these. They are the ways a small edit could send something out, change what is stored, run
# something, or reach for another part of the system. A real fix almost never needs them.
DANGEROUS_PY = re.compile(
    r"\b(subprocess|os\.system|os\.popen|os\.remove|os\.unlink|os\.replace|os\.rename|shutil|socket|smtplib|requests|urllib|http\.client"
    r"|eval|exec|compile|__import__|importlib|pickle|ctypes|mailer|notify|alerts|gateway|apiauth|evidence|share|ledger|deliver"
    r"|json\.dump|\.write|\.unlink|\.touch|\.mkdir|\.rmdir|\.write_text|\.write_bytes|influx_write|/write\b|DROP|DELETE|environ|secret"
    r"|password|token|credential)\b|open\([^)]*['\"][wax+]",
    re.I)
DANGEROUS_WEB = re.compile(
    r"(<script|<iframe|<form|<object|<embed|<link|<meta\s+http-equiv|\bfetch\s*\(|XMLHttpRequest|sendBeacon|WebSocket|\beval\s*\("
    r"|new\s+Function|document\.cookie|localStorage|sessionStorage|import\s*\(|\bon[a-z]+\s*=|javascript:|https?://|//[a-z0-9.-]+\.[a-z]{2,}"
    r"|/api/|@import|url\s*\(|innerHTML|outerHTML|insertAdjacent|document\.write|\blocation\.(?:href|assign|replace|reload)|\blocation\s*=(?!=)|window\.location|document\.location|\.src\b|\.href\s*=)", re.I)
IMPORT_LINE = re.compile(r"^\s*(?:import\s+([\w.]+)|from\s+([\w.]+)\s+import\b)")


@dataclass
class FileChange:
    path: str
    added: int
    deleted: int
    old_mode: str = "100644"        # "000000" for a new file
    new_mode: str = "100644"        # "000000" for a deleted file
    binary: bool = False
    added_lines: list = field(default_factory=list)     # the text of the added lines
    added_linenos: list = field(default_factory=list)   # their line numbers in the new file
    deleted_linenos: list = field(default_factory=list) # line numbers of deleted lines in the old file
    deleted_lines: list = field(default_factory=list)
    new_source: str = None                              # the whole new .py file (None = could not be read)
    script_added: int = 0                               # added lines of an .html file that sit inside a <script> block


@dataclass
class Facts:
    head_ref: str
    base_ref: str
    files: list
    tests_passed: bool
    known_modules: frozenset = frozenset()      # modules the base tree already imports, plus the project's own
    same_repo: bool = True
    draft: bool = False
    unused: dict = field(default_factory=dict)  # path -> line numbers ruff (F401, unused imports) flags as unused in the BASE file


@dataclass
class Decision:
    allowed: bool
    reasons: list                   # why not (empty when allowed)
    category: str = ""              # which ALLOW rule it fell under, when allowed

    def text(self):
        return f"allowed ({self.category})" if self.allowed else "refused: " + "; ".join(self.reasons)


def _match(path, patterns):
    return any(fnmatch.fnmatchcase(path, p) for p in patterns)


def denied(path):
    p = path.replace("\\", "/")
    return p.startswith("/") or ".." in p.split("/") or _match(p, DENY)


def _category(path):
    if _match(path, UI_FILES) and path not in UI_EXCLUDED:
        return "ui_wording_css"
    if path in RENDER_MODULES:
        return "rendering_and_caching"
    if _match(path, ALLOW["unused_code"]) and "/" not in path[len("src/"):]:
        return "unused_code"
    if _match(path, ALLOW["tests_added"]) and "/" not in path[len("tests/"):]:
        return "tests_added"
    return None


def _new_modules(change, known):
    out = set()
    for line in change.added_lines:
        m = IMPORT_LINE.match(line)
        if m:
            name = (m[1] or m[2]).split(".")[0]
            if name not in known and name not in sys.stdlib_module_names:
                out.add(name)
    return out


BANNED_NAMES = {"getattr", "setattr", "delattr", "globals", "locals", "vars", "__builtins__", "__import__", "eval", "exec", "compile",
                "open", "breakpoint", "input", "subprocess", "os", "shutil", "socket", "sys", "importlib", "ctypes", "pickle", "marshal",
                "requests", "urllib", "smtplib", "http", "builtins"}
BANNED_ATTRS = {"system", "popen", "Popen", "run", "check_output", "check_call", "call", "write", "writelines", "write_text", "write_bytes",
                "unlink", "remove", "rename", "replace", "rmdir", "mkdir", "touch", "dump", "send", "post", "put", "request", "urlopen",
                "load", "loads", "read_text", "read_bytes", "open", "chmod", "symlink_to"}
ALLOWED_DUNDER = {"__name__", "__doc__", "__init__"}


def ast_problem(c):
    """Why the added Python is not safe to accept automatically, or None. Looks at the parsed whole new file, at the added lines only."""
    import ast
    if c.new_source is None:
        return "the new file could not be read"
    try:
        tree = ast.parse(c.new_source)
    except SyntaxError:
        return "the new file does not parse"
    added = set(c.added_linenos)
    for node in ast.walk(tree):
        lo, hi = getattr(node, "lineno", None), getattr(node, "end_lineno", None)
        if lo is None or not any(lo <= n <= (hi or lo) for n in added):
            continue
        name = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else None
        if name and (name in BANNED_NAMES or (isinstance(node, ast.Attribute) and name in BANNED_ATTRS)
                     or (name.startswith("__") and name.endswith("__") and name not in ALLOWED_DUNDER)):
            return f"added code uses {name!r}"
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            mods = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
            for m in mods:
                if m.split(".")[0] in BANNED_NAMES:
                    return f"added code imports {m!r}"
    return None


def unused_problem(c, flagged):
    """A clean-up of unused code may delete only lines the linter flags as unused in the base file, and nothing that looks active."""
    if not c.deleted_linenos:
        return None
    bad = [n for n in c.deleted_linenos if n not in flagged]
    if bad:
        return f"{c.path}: deleted line(s) {bad[:5]} are not flagged as unused (F401, unused imports) in the base version"
    for line in c.deleted_lines:
        if DANGEROUS_PY.search(line):
            return f"{c.path}: a deleted line touches something not allowed in an automatic change ({line.strip()[:50]!r})"
    return None


def decide(f):
    """Allowed only if every rule holds. Returns every reason found, not just the first."""
    why = []
    if not f.head_ref.startswith(BRANCH_PREFIX) or f.base_ref != BASE_BRANCH:
        why.append(f"the branch must be {BRANCH_PREFIX}* into {BASE_BRANCH}")
    if not f.same_repo:
        why.append("the branch is not in this repository")
    if f.draft:
        why.append("the pull request is still a draft")
    if not f.tests_passed:
        why.append("the full tests did not pass")
    if not f.files:
        why.append("the change is empty")
    if len(f.files) > MAX_FILES:
        why.append(f"{len(f.files)} files changed (limit {MAX_FILES})")
    total = sum(c.added + c.deleted for c in f.files)
    if total > MAX_CHANGED_LINES:
        why.append(f"{total} lines changed (limit {MAX_CHANGED_LINES})")
    categories = set()
    for c in f.files:
        path = c.path.replace("\\", "/")
        if denied(path):
            why.append(f"{path} is on the never-automatic list")
            continue
        if c.binary:
            why.append(f"{path} is a binary file")
            continue
        if c.old_mode not in ("100644", "000000") or c.new_mode not in ("100644", "000000") or (
                c.old_mode != "000000" and c.new_mode != "000000" and c.old_mode != c.new_mode):
            why.append(f"{path} changes file type or permissions")
            continue
        cat = _category(path)
        if not cat:
            why.append(f"{path} is not in an area that may change automatically")
            continue
        categories.add(cat)
        if c.new_mode == "000000" and cat != "unused_code":
            why.append(f"{path} is deleted")
        if c.old_mode == "000000" and cat != "tests_added":
            why.append(f"{path} is a new file")
        if cat == "unused_code" and c.added > MAX_CLEANUP_ADDED:
            why.append(f"{path}: a clean-up of unused code may add at most {MAX_CLEANUP_ADDED} lines, this adds {c.added}")
        if cat == "tests_added" and c.deleted:
            why.append(f"{path}: existing test lines may not be removed")
        if cat == "ui_wording_css" and c.script_added:
            why.append(f"{path}: {c.script_added} added line(s) are inside a <script> block (logic, not wording)")
        pattern = DANGEROUS_WEB if cat == "ui_wording_css" else DANGEROUS_PY
        for line in c.added_lines:
            if pattern.search(line):
                why.append(f"{path}: an added line uses something not allowed in an automatic change ({line.strip()[:50]!r})")
                break
        if cat == "unused_code":
            problem = unused_problem(c, f.unused.get(path, set()))
            if problem:
                why.append(problem)
        if path.endswith(".py"):
            problem = ast_problem(c) if c.added_lines else None
            if problem:
                why.append(f"{path}: {problem}")
            for line in c.added_lines:
                m = IMPORT_LINE.match(line)
                if m and denied(f"src/{(m[1] or m[2]).split('.')[0]}.py"):
                    why.append(f"{path}: imports {(m[1] or m[2]).split('.')[0]}, which is on the never-automatic list")
            fresh = _new_modules(c, f.known_modules)
            if fresh:
                why.append(f"{path}: new dependency {', '.join(sorted(fresh))}")
    if len(categories) > 1 and not why:
        why.append("one pull request may change one kind of thing (" + ", ".join(sorted(categories)) + ")")
    if why:
        return Decision(False, why)
    return Decision(True, [], next(iter(categories)))


def parse_numstat(numstat, raw, patch=""):
    """Build FileChange rows from `git diff --numstat --no-renames`, `git diff --raw --no-renames` and the patch text."""
    modes = {}
    for line in raw.splitlines():
        m = re.match(r":(\d{6}) (\d{6}) \S+ \S+ [A-Z]\t(.+)$", line)
        if m:
            modes[m[3]] = (m[1], m[2])
    added_text, current, info = {}, None, {}
    old_ln = new_ln = 0
    header = old_path = None
    for line in patch.splitlines():
        if line.startswith("diff --git"):
            header, current, old_path = True, None, None
        elif header and line.startswith("+++ "):
            current = line[4:].removeprefix("b/") if line[4:] != "/dev/null" else None
            if current:
                added_text.setdefault(current, [])
        elif header and line.startswith("--- "):
            if line[4:] != "/dev/null":
                info.setdefault(line[4:].removeprefix("a/"), {"dn": [], "dt": [], "an": []})
                old_path = line[4:].removeprefix("a/")
            else:
                old_path = None
        elif line.startswith("@@"):
            header = False
            m = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)", line)
            old_ln, new_ln = (int(m[1]), int(m[2])) if m else (0, 0)
        elif line.startswith("+") and current and not header:
            added_text[current].append(line[1:])
            info.setdefault(current, {"dn": [], "dt": [], "an": []})["an"].append(new_ln)
            new_ln += 1
        elif line.startswith("-") and not header:
            tgt = info.setdefault(old_path, {"dn": [], "dt": [], "an": []}) if old_path else None
            if tgt is not None:
                tgt["dn"].append(old_ln)
                tgt["dt"].append(line[1:])
            old_ln += 1
    out = []
    for line in numstat.splitlines():
        a, d, path = line.split("\t", 2)
        old, new = modes.get(path, ("100644", "100644"))
        binary = a == "-" or d == "-"
        i = info.get(path, {})
        out.append(FileChange(path, 0 if binary else int(a), 0 if binary else int(d), old, new, binary, added_text.get(path, []),
                              i.get('an', []), i.get('dn', []), i.get('dt', [])))
    return out


def fingerprint(root):
    """Hash of the gate and the orchestrator as they are on disk."""
    h = hashlib.sha256()
    for name in ("src/selfimprove_gate.py", "src/selfimprove.py", "src/selfimprove_extras.py"):
        path = Path(root) / name
        h.update(name.encode() + b"\0" + (path.read_bytes() if path.exists() else b"") + b"\0")
    return h.hexdigest()


def script_line_numbers(html):
    """Line numbers (1-based) of an HTML file that are inside <script> ... </script>, tags included."""
    inside, out = False, set()
    for n, line in enumerate(html.splitlines(), 1):
        low = line.lower()
        if "<script" in low:
            inside = True
        if inside:
            out.add(n)
        if "</script" in low:
            inside = False
    return out
