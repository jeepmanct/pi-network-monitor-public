#!/usr/bin/env python3
"""Central configuration for Pi Network Monitor.

Every script imports its paths, URLs and credentials from here, so nothing
is hardcoded to one user or one machine. Settings come from (highest
priority first):

  1. real environment variables (e.g. NETMON_API_PORT=6000)
  2. <repo>/netmon.conf   - simple KEY=VALUE lines, created by install.sh
  3. the defaults below

The same netmon.conf is also sourced by the bash helpers, so keep it to
plain KEY=VALUE lines (no spaces around '=', no shell expansions).
"""
import os
import shutil
import socket
import sys
import logging
from datetime import datetime
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent
APP_DIR = SRC_DIR.parent
CONF_FILE = Path(os.environ.get("NETMON_CONF", APP_DIR / "netmon.conf"))


def _read_conf(path):
    values = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                values[key.strip()] = val.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return values


_FILE = _read_conf(CONF_FILE)


def get(key, default=None):
    """Look up NETMON_<key> in the environment, then <key> in netmon.conf."""
    return os.environ.get(f"NETMON_{key}", _FILE.get(key, default))


def get_int(key, default):
    try:
        return int(get(key, default))
    except (TypeError, ValueError):
        return default


def default_interface():
    """Interface that carries the default route (eth0, wlan0, ...)."""
    try:
        with open("/proc/net/route") as f:
            next(f)
            for line in f:
                fields = line.split()
                if fields[1] == "00000000" and int(fields[3], 16) & 2:
                    return fields[0]
    except Exception:
        pass
    return "eth0"


# --- InfluxDB (1.x HTTP API) ------------------------------------------------
INFLUX_URL = get("INFLUX_URL", "http://localhost:8086")
INFLUX_DB = get("INFLUX_DB", "netmon")
INFLUX_WRITE_URL = f"{INFLUX_URL}/write?db={INFLUX_DB}"
INFLUX_QUERY_URL = f"{INFLUX_URL}/query"

# --- Web UI / API -----------------------------------------------------------
API_PORT = get_int("API_PORT", 5050)
WEB_PORT = get_int("WEB_PORT", 8080)

# --- Monitoring targets -----------------------------------------------------
PING_TARGET = get("PING_TARGET", "8.8.8.8")
NET_IFACE = get("NET_IFACE") or default_interface()
HOSTNAME = socket.gethostname()

# --- Files ------------------------------------------------------------------
DATA_DIR = Path(get("DATA_DIR", APP_DIR / "data"))   # state, credentials, mail config
LOG_DIR = Path(get("LOG_DIR", APP_DIR / "logs"))
STATE_DIR = DATA_DIR / "state"
for _d in (DATA_DIR, LOG_DIR, STATE_DIR):
    try:
        _d.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass

MAIL_CONFIG_PATH = str(DATA_DIR / "mail_config.json")
API_CREDENTIALS_FILE = str(DATA_DIR / "api_credentials")
NETWORK_REGISTRY_FILE = str(DATA_DIR / "network_registry.json")

# --- External tools ---------------------------------------------------------
_local_speedtest = APP_DIR / "bin" / "speedtest"
SPEEDTEST_BIN = get("SPEEDTEST_BIN") or (str(_local_speedtest) if _local_speedtest.exists()
                                         else shutil.which("speedtest") or "speedtest")

# --- systemd (user units, so the API can retime checks without root) --------
SYSTEMD_USER_DIR = Path(get("SYSTEMD_USER_DIR", Path.home() / ".config" / "systemd" / "user"))
APP_NAME = "pi-network-monitor"


def state_file(name):
    return str(STATE_DIR / name)


class LogFormatter(logging.Formatter):
    """"<time> message", and for errors "<time> ERROR[file.py:12 SomeError] message", so errors can be counted by where
    they happen without reading the message (see review_digest.py)."""

    def format(self, record):
        text = super().format(record)
        if record.levelno < logging.ERROR:
            return text
        path, line, kind = Path(record.pathname), record.lineno, None
        args = record.args if isinstance(record.args, tuple) else ()
        caught = next((a for a in args if isinstance(a, BaseException)), None)
        if record.exc_info and record.exc_info[1] is not None:
            caught, tb = record.exc_info[1], record.exc_info[2]
            while tb:                       # the deepest frame in our own code
                if Path(tb.tb_frame.f_code.co_filename).parent == SRC_DIR:
                    path, line = Path(tb.tb_frame.f_code.co_filename), tb.tb_lineno
                tb = tb.tb_next
        if caught is not None:
            kind = type(caught).__name__
        stamp = self.formatTime(record)
        marker = f"{record.levelname}[{path.name}:{line}{' ' + kind if kind else ''}]"
        return f"{stamp} {marker}{text[len(stamp):]}"


def _log_crash(kind, value, tb):
    logging.critical("the job crashed", exc_info=(kind, value, tb))
    sys.__excepthook__(kind, value, tb)


def setup_logging(name):
    """Daily log file in LOG_DIR; falls back to stderr (journal) if that
    isn't writable, so a log problem can never stop metric collection."""
    fmt = "%(asctime)s %(message)s"
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(LOG_DIR / f"{name}_{datetime.now():%Y-%m-%d}.log")
    except Exception:
        handler = logging.StreamHandler()
    handler.setFormatter(LogFormatter(fmt))
    logging.basicConfig(level=logging.INFO, handlers=[handler])       # does nothing if logging is already set up
    sys.excepthook = _log_crash
