#!/bin/bash
# Pi Network Monitor installer. Run it as your normal user (NOT with sudo), from the folder you cloned.
# It explains each step, asks for the few values it needs (with detected defaults), and is safe to re-run.
#
#   ./install.sh                 interactive install (first run) or refresh (later runs)
#   ./install.sh --yes           no questions: use detected defaults and any NETMON_* values you set in the environment
#   ./install.sh --reconfigure   ask the questions again even though netmon.conf exists
#   ./install.sh --no-system     skip apt packages, InfluxDB setup and the sudo rule (you manage those yourself;
#                                `netmon update` uses this)
#   ./install.sh --no-services   write everything but do not enable or start systemd units (containers, CI, testing)
#   ./install.sh --dry-run       show what would be done and change nothing
#   ./install.sh --help
#
# Non-interactive values (all optional; env names match netmon.conf keys with a NETMON_ prefix):
#   NETMON_PING_TARGET  NETMON_PING_TARGET_2  NETMON_NET_IFACE  NETMON_WEB_PORT  NETMON_API_PORT  NETMON_INFLUX_URL  NETMON_INFLUX_DB
#   NETMON_PLAN_DOWN_MBPS  NETMON_PLAN_UP_MBPS  NETMON_DNS_RESOLVERS  NETMON_BACKUP_TARGET  NETMON_LAN_IPERF_HOST
# Choices (yes/no):
#   NETMON_INSTALL_NTFY (push alerts)  NETMON_INSTALL_ROUTERLOG  NETMON_INSTALL_TAILSCALE (sharing + remote sign-in)
#   NETMON_INSTALL_CAPTURE (packet headers around drops)  NETMON_INSTALL_SUDOERS (restart/reboot buttons)  NETMON_INSTALL_SPEEDTEST  NETMON_INSTALL_TZ (a timezone name, e.g. Europe/Paris)
#   NETMON_UNIT_DIR (where systemd user units are written; default ~/.config/systemd/user)
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
YES=0; SKIP_SYSTEM=0; NO_SERVICES=0; DRY=0; RECONF=0
for arg in "$@"; do
  case "$arg" in
    -y|--yes) YES=1 ;;
    --no-system) SKIP_SYSTEM=1 ;;
    --no-services) NO_SERVICES=1 ;;
    --dry-run) DRY=1 ;;
    --reconfigure) RECONF=1 ;;
    -h|--help) sed -n '2,21p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $arg (see --help)"; exit 2 ;;
  esac
done

say()  { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
note() { printf '    %s\n' "$*"; }
ok()   { printf '    \033[32m✓\033[0m %s\n' "$*"; }
warn() { printf '    \033[33m! %s\033[0m\n' "$*"; }
die()  { printf '\033[31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }
doit() { if [ "$DRY" -eq 1 ]; then printf '    [dry-run] %s\n' "$*"; else "$@"; fi; }

[ "$(id -u)" -ne 0 ] || die "Run as your normal user, not root/sudo. The services run as you; the script uses sudo only where needed."
USER_NAME="$(id -un)"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
CONF="$APP_DIR/netmon.conf"
VENV="$APP_DIR/.venv"
PY="$VENV/bin/python"
UNIT_DIR="${NETMON_UNIT_DIR:-$HOME/.config/systemd/user}"
INTERACTIVE=0
if [ "$YES" -eq 0 ] && [ -t 0 ] && [ -t 1 ]; then INTERACTIVE=1; fi

# ------------------------------------------------------------------ prompts
# ask VAR "question" "default"   -> sets VAR (a preset environment value wins; no tty => the default)
ask() {
  local var="$1" q="$2" def="$3" ans=""
  if [ -n "${!var:-}" ]; then return 0; fi
  if [ "$INTERACTIVE" -eq 1 ]; then
    read -r -p "    $q [$def]: " ans || true
  fi
  printf -v "$var" '%s' "${ans:-$def}"
}
# confirm VAR "question" y|n  -> sets VAR to yes/no
confirm() {
  local var="$1" q="$2" def="$3" ans="" hint="[y/N]"
  [ "$def" = y ] && hint="[Y/n]"
  if [ -n "${!var:-}" ]; then
    case "${!var}" in y|Y|yes|YES|1|true) printf -v "$var" yes ;; *) printf -v "$var" no ;; esac
    return 0
  fi
  if [ "$INTERACTIVE" -eq 1 ]; then read -r -p "    $q $hint " ans || true; fi
  ans="${ans:-$def}"
  case "$ans" in y|Y|yes|YES) printf -v "$var" yes ;; *) printf -v "$var" no ;; esac
}
valid_port() { [[ "$1" =~ ^[0-9]+$ ]] && [ "$1" -ge 1 ] && [ "$1" -le 65535 ]; }
port_busy()  { ss -ltn "sport = :$1" 2>/dev/null | tail -n +2 | grep -q .; }
# set_conf KEY VALUE: replace the KEY= line, else un-comment/replace '# KEY=', else append
set_conf() {
  [ "$DRY" -eq 1 ] && { note "[dry-run] netmon.conf: $1=$2"; return 0; }
  python3 - "$CONF" "$1" "$2" <<'PYEOF'
import re, sys
path, key, val = sys.argv[1:4]
lines = open(path).read().split("\n")
pat, cpat = re.compile(rf"^{re.escape(key)}="), re.compile(rf"^#\s*{re.escape(key)}=")
for i, l in enumerate(lines):
    if pat.match(l):
        lines[i] = f"{key}={val}"; break
else:
    for i, l in enumerate(lines):
        if cpat.match(l):
            lines[i] = f"{key}={val}"; break
    else:
        lines.append(f"{key}={val}")
open(path, "w").write("\n".join(lines))
PYEOF
}
conf_get() { grep -E "^$1=" "$CONF" 2>/dev/null | tail -1 | cut -d= -f2- || true; }

printf '\n\033[1mPi Network Monitor installer\033[0m\n'
note "Folder: $APP_DIR   User: $USER_NAME"
[ "$DRY" -eq 1 ] && warn "DRY RUN: nothing will be changed."
[ "$INTERACTIVE" -eq 0 ] && note "Non-interactive: using detected defaults and NETMON_* environment values."

# ---------------------------------------------------------------- preflight
say "1/8  Checking this machine"
OS_NAME="unknown"; [ -r /etc/os-release ] && OS_NAME="$(. /etc/os-release; echo "${PRETTY_NAME:-unknown}")"
ok "OS: $OS_NAME, $(uname -m)"
command -v python3 >/dev/null || die "python3 is required (sudo apt install python3 python3-venv)."
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' || die "Python 3.9 or newer is required (found $(python3 -V))."
ok "$(python3 -V)"
if [ "$SKIP_SYSTEM" -eq 0 ]; then
  command -v apt-get >/dev/null || die "Automatic setup needs Debian/Raspberry Pi OS (apt). On another system install InfluxDB 1.x, traceroute, dnsutils and python3-venv yourself, then run ./install.sh --no-system."
  command -v sudo >/dev/null || die "sudo is required to install system packages."
fi
if [ "$NO_SERVICES" -eq 0 ]; then
  command -v systemctl >/dev/null || die "systemd is required (or use --no-services to only write the files)."
fi
AVAIL_MB="$(df -Pm "$APP_DIR" | awk 'NR==2 {print $4}')"
[ "${AVAIL_MB:-0}" -ge 500 ] || warn "Only ${AVAIL_MB:-?} MB free here; the monitor needs a few hundred MB plus room for data."
ok "disk space: ${AVAIL_MB:-?} MB free"
if curl -fsS -m 8 -o /dev/null https://pypi.org/simple/ 2>/dev/null; then ok "internet reachable"; else warn "pypi.org is not reachable; installing Python packages may fail."; fi

# --------------------------------------------------------------- questions
FIRST_RUN=1; [ -f "$CONF" ] && FIRST_RUN=0
ASK=1
if [ "$FIRST_RUN" -eq 0 ] && [ "$RECONF" -eq 0 ]; then
  ASK=0
  say "2/8  Settings"
  ok "netmon.conf already exists: keeping your settings (use --reconfigure to be asked again)"
fi

DEF_IFACE="$(ip route show default 2>/dev/null | awk '/default/ {for(i=1;i<=NF;i++) if($i=="dev") {print $(i+1); exit}}')"
DEF_GW="$(ip route show default 2>/dev/null | awk '/default/ {print $3; exit}')"
DEF_TZ="$(timedatectl show -p Timezone --value 2>/dev/null || cat /etc/timezone 2>/dev/null || echo UTC)"

if [ "$ASK" -eq 1 ]; then
  say "2/8  A few questions (press Enter to accept the value in brackets)"

  note "TIME ZONE. Daily summaries, quiet hours and 'busiest hour' findings use this machine's clock."
  note "Current time zone: $DEF_TZ  ($(date '+%Y-%m-%d %H:%M %Z'))"
  confirm TZ_OK "Is that your time zone?" y
  if [ "$TZ_OK" = no ]; then
    ask NETMON_INSTALL_TZ "Time zone name (like Europe/Paris, America/Chicago; list: timedatectl list-timezones)" "$DEF_TZ"
    if [ "$NETMON_INSTALL_TZ" != "$DEF_TZ" ]; then
      if [ "$SKIP_SYSTEM" -eq 0 ]; then doit sudo timedatectl set-timezone "$NETMON_INSTALL_TZ" && ok "time zone set to $NETMON_INSTALL_TZ" || warn "could not set the time zone"
      else warn "skipped (--no-system); set it with: sudo timedatectl set-timezone $NETMON_INSTALL_TZ"; fi
    fi
  elif [ -n "${NETMON_INSTALL_TZ:-}" ] && [ "$NETMON_INSTALL_TZ" != "$DEF_TZ" ] && [ "$SKIP_SYSTEM" -eq 0 ]; then
    doit sudo timedatectl set-timezone "$NETMON_INSTALL_TZ"
  fi

  echo; note "NETWORK. Detected default route: interface '${DEF_IFACE:-none found}', router (gateway) ${DEF_GW:-none found}."
  note "The monitor pings your router every second and your chosen internet host every minute, and graphs the traffic on one interface."
  if [ -n "$DEF_GW" ]; then
    if ping -c1 -W2 "$DEF_GW" >/dev/null 2>&1; then ok "router $DEF_GW answers ping"; else warn "router $DEF_GW did not answer ping (some routers block it; checks that rely on it will be limited)"; fi
  else
    warn "No default route found: is this machine connected? You can fix this later and re-run with --reconfigure."
  fi
  note "Interfaces here: $(ip -o link show 2>/dev/null | awk -F': ' '$2 != "lo" {printf "%s ", $2}')"
  ask NETMON_NET_IFACE "Interface that carries your internet connection" "${DEF_IFACE:-eth0}"
  ask NETMON_PING_TARGET "Internet host to ping to decide if the internet is up (an IP address is best)" "8.8.8.8"
  ask NETMON_PING_TARGET_2 "Second host used to confirm short drops ('off' to disable)" "1.1.1.1"
  ask NETMON_DNS_RESOLVERS "DNS servers to compare ('router' and 'system' mean what you use now)" "router,system,1.1.1.1,8.8.8.8,9.9.9.9"

  echo; note "WEB PORTS. The control panel is a web page on this machine; its API listens on a second port."
  while :; do
    ask NETMON_WEB_PORT "Web page port" "8080"
    valid_port "$NETMON_WEB_PORT" || { warn "not a valid port"; NETMON_WEB_PORT=""; [ "$INTERACTIVE" -eq 1 ] && continue || die "invalid NETMON_WEB_PORT"; }
    if port_busy "$NETMON_WEB_PORT" && ! systemctl --user is-active --quiet netmon-web 2>/dev/null; then
      warn "port $NETMON_WEB_PORT is already in use"; [ "$INTERACTIVE" -eq 1 ] && { NETMON_WEB_PORT=""; continue; } || die "port $NETMON_WEB_PORT is in use; set NETMON_WEB_PORT"
    fi
    break
  done
  while :; do
    ask NETMON_API_PORT "API port" "5050"
    valid_port "$NETMON_API_PORT" || { warn "not a valid port"; NETMON_API_PORT=""; [ "$INTERACTIVE" -eq 1 ] && continue || die "invalid NETMON_API_PORT"; }
    if [ "$NETMON_API_PORT" = "$NETMON_WEB_PORT" ]; then warn "must differ from the web port"; NETMON_API_PORT=""; [ "$INTERACTIVE" -eq 1 ] && continue || die "API port equals web port"; fi
    if port_busy "$NETMON_API_PORT" && ! systemctl --user is-active --quiet netmon-api 2>/dev/null; then
      warn "port $NETMON_API_PORT is already in use"; [ "$INTERACTIVE" -eq 1 ] && { NETMON_API_PORT=""; continue; } || die "port $NETMON_API_PORT is in use; set NETMON_API_PORT"
    fi
    break
  done

  echo; note "DATABASE. History is stored in InfluxDB 1.x. The installer sets up a local one (listening on this machine only)."
  note "If you already run InfluxDB 1.x elsewhere, enter its address; the installer then leaves InfluxDB alone."
  ask NETMON_INFLUX_URL "InfluxDB address" "http://localhost:8086"
  ask NETMON_INFLUX_DB "Database name" "netmon"
  case "$NETMON_INFLUX_URL" in http://localhost:*|http://127.0.0.1:*) ;; *) if [ "$SKIP_SYSTEM" -eq 0 ]; then warn "InfluxDB is not local: skipping its installation/configuration."; INFLUX_REMOTE=1; fi ;; esac

  echo; note "YOUR PLAN (optional). The speeds you pay for, in Mbps, so the Insights page can show how much you really get. 0 = unknown (set it later on the Locations page)."
  ask NETMON_PLAN_DOWN_MBPS "Download Mbps" "0"
  ask NETMON_PLAN_UP_MBPS "Upload Mbps" "0"

  echo; note "ALERTS. You can be told when the internet goes down or something looks wrong."
  note "Email is set up later, in the web page under Settings (it needs your mail account's details)."
  confirm NETMON_INSTALL_NTFY "Set up free push notifications to your phone with the ntfy app? (makes a private topic name)" n

  echo; note "OPTIONAL FEATURES (each is off unless you say yes; you can enable any of them later; see docs/FEATURES.md)"
  confirm NETMON_INSTALL_ROUTERLOG "Router log: will you point your router's 'Remote Log Server' at this machine?" n
  confirm NETMON_INSTALL_TAILSCALE "Remote access and read-only share links via Tailscale (needs a Tailscale account)?" n
  confirm NETMON_INSTALL_CAPTURE "Packet capture around drops: keep packet headers (ping, ARP, DNS, port 443) from the minutes around each drop? Needs sudo once" n
  ask NETMON_LAN_IPERF_HOST "LAN speed test: address of another machine running 'iperf3 -s' (blank = skip)" ""
  ask NETMON_BACKUP_TARGET "Copy nightly backups to another machine over SSH, as user@host:/path (blank = keep them on this machine only)" ""
  note "Not offered here, by design: automatic abuse reports, the self-improving loop, and cable-modem readings stay off. See docs/FEATURES.md if you want them."

  if [ "$SKIP_SYSTEM" -eq 0 ] && [ -z "${INFLUX_REMOTE:-}" ]; then
    echo
    note "ADMIN BUTTONS. The control panel can restart InfluxDB or reboot/shut down this machine. That needs one narrow sudo rule"
    note "(exactly: restart influxdb, shutdown now, reboot; nothing else)."
    confirm NETMON_INSTALL_SUDOERS "Install that sudo rule?" y
  fi
fi
: "${NETMON_INSTALL_SUDOERS:=no}"
[ "$ASK" -eq 0 ] && NETMON_INSTALL_SUDOERS=$([ -f /etc/sudoers.d/pi-network-monitor ] && echo yes || echo no)
: "${NETMON_INSTALL_ROUTERLOG:=}" "${NETMON_INSTALL_TAILSCALE:=}" "${NETMON_INSTALL_NTFY:=}" "${NETMON_INSTALL_CAPTURE:=}"

if [ "$ASK" -eq 1 ] && [ "$INTERACTIVE" -eq 1 ]; then
  echo; confirm GO "Go ahead and install with these answers?" y
  [ "$GO" = yes ] || { echo "Nothing was changed."; exit 0; }
fi

# ------------------------------------------------------------ settings file
say "3/8  Writing netmon.conf"
if [ "$FIRST_RUN" -eq 1 ]; then
  if [ "$DRY" -eq 1 ]; then note "[dry-run] would create netmon.conf from netmon.conf.example"; else cp "$APP_DIR/netmon.conf.example" "$CONF"; chmod 600 "$CONF"; ok "created netmon.conf (readable only by you)"; fi
else
  ok "keeping the existing netmon.conf"
fi
if [ "$DRY" -eq 1 ] && [ ! -f "$CONF" ]; then CONF=/dev/null; fi
if [ "$ASK" -eq 1 ] || [ "$FIRST_RUN" -eq 1 ]; then
  for k in PING_TARGET PING_TARGET_2 NET_IFACE DNS_RESOLVERS WEB_PORT API_PORT INFLUX_URL INFLUX_DB PLAN_DOWN_MBPS PLAN_UP_MBPS LAN_IPERF_HOST BACKUP_TARGET; do
    v="NETMON_$k"
    if [ -n "${!v:-}" ]; then
      if [ "$k" = PLAN_DOWN_MBPS ] || [ "$k" = PLAN_UP_MBPS ]; then [[ "${!v}" =~ ^[0-9]+$ ]] || { warn "$k must be a whole number; ignored"; continue; }; fi
      set_conf "$k" "${!v}"
    fi
  done
fi
[ "${NETMON_INSTALL_ROUTERLOG:-no}" = yes ] && [ -n "$DEF_GW" ] && set_conf ROUTERLOG_FROM "$DEF_GW"
if [ "$DRY" -eq 0 ]; then
  set -a; . "$CONF"; set +a
fi
INFLUX_URL="${INFLUX_URL:-${NETMON_INFLUX_URL:-http://localhost:8086}}"
INFLUX_DB="${INFLUX_DB:-${NETMON_INFLUX_DB:-netmon}}"
WEB_PORT="${WEB_PORT:-${NETMON_WEB_PORT:-8080}}"
API_PORT="${API_PORT:-${NETMON_API_PORT:-5050}}"
case "$INFLUX_URL" in http://localhost:*|http://127.0.0.1:*) ;; *) INFLUX_REMOTE=1 ;; esac

# ----------------------------------------------------------- system packages
if [ "$SKIP_SYSTEM" -eq 0 ]; then
  say "4/8  System packages and InfluxDB"
  if [ "$DRY" -eq 0 ]; then note "You may be asked for your sudo password."; sudo -v; fi
  note "Installing: python3-venv, python3-pip (Python environment), traceroute + dnsutils (network checks), ieee-data (device vendor names), curl, gpg."
  doit sudo apt-get update -qq
  doit sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-venv python3-pip traceroute dnsutils ieee-data curl ca-certificates gpg iproute2 iputils-ping
  if [ -n "${INFLUX_REMOTE:-}" ]; then
    ok "using the InfluxDB at $INFLUX_URL (not touching InfluxDB on this machine)"
  else
    if command -v influxd >/dev/null; then ok "InfluxDB already installed"
    else note "Installing InfluxDB 1.x (Debian package)."; doit sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq influxdb; fi
    if ! grep -qs '^INFLUXDB_HTTP_BIND_ADDRESS=' /etc/default/influxdb; then
      if [ "$DRY" -eq 1 ]; then note "[dry-run] would bind InfluxDB to 127.0.0.1:8086"; else
        echo "INFLUXDB_HTTP_BIND_ADDRESS=127.0.0.1:8086" | sudo tee -a /etc/default/influxdb >/dev/null; ok "InfluxDB bound to 127.0.0.1 (not exposed to your network)"; fi
    fi
    if [ "$DRY" -eq 0 ]; then
      sudo systemctl enable --now influxdb >/dev/null 2>&1 || true
      sudo systemctl restart influxdb
      for _ in $(seq 1 30); do curl -fsS "$INFLUX_URL/ping" >/dev/null 2>&1 && break; sleep 1; done
      curl -fsS "$INFLUX_URL/ping" >/dev/null 2>&1 || die "InfluxDB did not come up at $INFLUX_URL (check: sudo journalctl -u influxdb)"
    fi
  fi
  if [ "$DRY" -eq 0 ]; then
    curl -fsS -XPOST "$INFLUX_URL/query" --data-urlencode "q=CREATE DATABASE $INFLUX_DB WITH DURATION INF REPLICATION 1 NAME autogen" >/dev/null || die "could not create database $INFLUX_DB at $INFLUX_URL"
    curl -fsS -XPOST "$INFLUX_URL/query" --data-urlencode "q=ALTER RETENTION POLICY autogen ON $INFLUX_DB DURATION INF REPLICATION 1 DEFAULT" >/dev/null
    ok "database '$INFLUX_DB' ready, keeping data forever"
  fi
  if [ "${NETMON_INSTALL_CAPTURE:-no}" = yes ]; then
    # only this user may run tcpdump, and it may only capture; a tcpdump package upgrade resets this
    doit sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq tcpdump libcap2-bin
    if doit sudo chgrp "$(id -gn)" /usr/bin/tcpdump && doit sudo chmod 750 /usr/bin/tcpdump && doit sudo setcap cap_net_raw=eip /usr/bin/tcpdump; then ok "tcpdump may capture for $USER_NAME"
    else warn "could not give tcpdump capture permission; see 'Packet capture' in docs/FEATURES.md"; fi
  fi
  if [ "$NETMON_INSTALL_SUDOERS" = yes ]; then
    SUDOERS_TMP="$(mktemp)"
    cat > "$SUDOERS_TMP" <<EOF
# Installed by pi-network-monitor/install.sh - exactly these commands, nothing else.
$USER_NAME ALL=(root) NOPASSWD: /usr/bin/systemctl restart influxdb, /usr/sbin/shutdown now, /usr/sbin/reboot
EOF
    if [ "$DRY" -eq 1 ]; then note "[dry-run] would install /etc/sudoers.d/pi-network-monitor"
    elif sudo visudo -cf "$SUDOERS_TMP" >/dev/null; then
      sudo install -m 0440 -o root -g root "$SUDOERS_TMP" /etc/sudoers.d/pi-network-monitor; ok "sudo rule installed (/etc/sudoers.d/pi-network-monitor)"
    else warn "sudoers validation failed; the restart/reboot buttons will not work"; fi
    rm -f "$SUDOERS_TMP"
  else
    note "No sudo rule: the control panel's restart/reboot buttons will not work."
  fi
else
  say "4/8  Skipping system packages and InfluxDB (--no-system)"
  if [ "$DRY" -eq 0 ] && curl -fsS -m 5 "$INFLUX_URL/ping" >/dev/null 2>&1; then
    curl -fsS -XPOST "$INFLUX_URL/query" --data-urlencode "q=CREATE DATABASE $INFLUX_DB WITH DURATION INF REPLICATION 1 NAME autogen" >/dev/null 2>&1 \
      && ok "InfluxDB at $INFLUX_URL has database '$INFLUX_DB'" || warn "could not create database '$INFLUX_DB'"
  else warn "InfluxDB did not answer at $INFLUX_URL (fine for a dry run)"; fi
fi

# ------------------------------------------------------------------- Python
say "5/8  Python environment and tools"
if [ "$DRY" -eq 1 ]; then note "[dry-run] would create $VENV and install requirements.txt"; else
  [ -d "$VENV" ] || python3 -m venv "$VENV" || die "could not create the virtualenv (sudo apt install python3-venv)"
  "$PY" -m pip install -q --upgrade pip
  "$PY" -m pip install -q -r "$APP_DIR/requirements.txt"
  ok "Python packages installed in $VENV"
fi
mkdir -p "$APP_DIR/bin" "$APP_DIR/data" "$APP_DIR/logs"
if [ -x "$APP_DIR/bin/speedtest" ] || command -v speedtest >/dev/null 2>&1; then ok "speedtest CLI already available"
else
  note "Speed tests use Ookla's free 'speedtest' command-line tool. Downloading it means you accept Ookla's license/terms (speedtest.net/about/eula)."
  [ "$ASK" -eq 1 ] || NETMON_INSTALL_SPEEDTEST="${NETMON_INSTALL_SPEEDTEST:-yes}"
  confirm NETMON_INSTALL_SPEEDTEST "Download it now?" y
  if [ "$NETMON_INSTALL_SPEEDTEST" = yes ]; then
    case "$(uname -m)" in aarch64|arm64) ST_ARCH=aarch64 ;; armv7l|armv6l) ST_ARCH=armhf ;; x86_64) ST_ARCH=x86_64 ;; *) ST_ARCH="" ;; esac
    if [ "$DRY" -eq 1 ]; then note "[dry-run] would download speedtest for ${ST_ARCH:-unknown arch}"
    elif [ -n "$ST_ARCH" ] && curl -fsSL "https://install.speedtest.net/app/cli/ookla-speedtest-1.2.0-linux-$ST_ARCH.tgz" | tar -xz -C "$APP_DIR/bin" speedtest 2>/dev/null; then
      ok "speedtest installed in bin/"
    else warn "could not fetch speedtest; speed panels stay empty until you install it and set SPEEDTEST_BIN in netmon.conf"; fi
  else warn "skipped: speed panels stay empty until you install a 'speedtest' command and (if needed) set SPEEDTEST_BIN in netmon.conf"; fi
fi
if [ "$DRY" -eq 0 ]; then printf 'window.NETMON = { apiPort: %s };\n' "$API_PORT" > "$APP_DIR/web/config.js"; fi

# --------------------------------------------------------- control-panel login
say "6/8  Control-panel login"
CRED_FILE="$APP_DIR/data/api_credentials"
NEW_API_PASS=""
if [ ! -s "$CRED_FILE" ]; then
  if [ "$DRY" -eq 1 ]; then note "[dry-run] would create the 'admin' login"; else
    NEW_API_PASS="$(head -c 18 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 16)"
    "$PY" - "$CRED_FILE" "$NEW_API_PASS" <<'PYEOF'
import os, sys
from werkzeug.security import generate_password_hash
path, pw = sys.argv[1:3]
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    f.write("admin:" + generate_password_hash(pw))
PYEOF
    ( umask 077; printf 'Control panel login (user: admin)\npassword: %s\nChange it with: netmon passwd   -- then delete this file.\n' "$NEW_API_PASS" > "$APP_DIR/data/initial_credentials.txt" )
    ok "created login 'admin' (the password is shown once at the end)"
  fi
else ok "login already set up (kept)"; fi

# -------------------------------------------------------------- systemd units
say "7/8  Services"
. "$APP_DIR/scripts/units.sh"
DISABLED="$APP_DIR/data/disabled_units"
if [ "$ASK" -eq 1 ] && [ "$DRY" -eq 0 ]; then
  : > "$DISABLED"
  [ "${NETMON_INSTALL_ROUTERLOG:-no}" = yes ] || echo "netmon-routerlog.service" >> "$DISABLED"
  [ "${NETMON_INSTALL_CAPTURE:-no}" = yes ] || echo "netmon-capture.service" >> "$DISABLED"
  if [ "${NETMON_INSTALL_TAILSCALE:-no}" != yes ]; then printf 'netmon-share.service\nnetmon-gateway.service\n' >> "$DISABLED"; fi
  printf 'selfimprove.timer\nabuse_report.timer\n' >> "$DISABLED"           # always opt-in, by hand
elif [ ! -f "$DISABLED" ] && [ "$DRY" -eq 0 ]; then
  printf 'selfimprove.timer\nabuse_report.timer\n' > "$DISABLED"
fi
is_disabled() { [ -f "$DISABLED" ] && grep -qx "$1" "$DISABLED"; }
if [ "$DRY" -eq 1 ]; then note "[dry-run] would write $(ls "$APP_DIR"/systemd/*.in | wc -l) unit files into $UNIT_DIR"; else
  mkdir -p "$UNIT_DIR"
  for tpl in "$APP_DIR"/systemd/*.in; do
    name="$(basename "${tpl%.in}")"
    if [[ "$name" == *.timer && -f "$UNIT_DIR/$name" ]]; then continue; fi    # the control panel edits timer intervals: keep them
    sed -e "s|@APP_DIR@|$APP_DIR|g" -e "s|@PYTHON@|$PY|g" -e "s|@WEB_PORT@|$WEB_PORT|g" "$tpl" > "$UNIT_DIR/$name"
  done
  ok "unit files written to $UNIT_DIR"
fi
if [ "$NO_SERVICES" -eq 1 ] || [ "$DRY" -eq 1 ]; then
  note "Services not started ($([ "$DRY" -eq 1 ] && echo dry run || echo --no-services))."
else
  if ! loginctl enable-linger "$USER_NAME" 2>/dev/null; then sudo loginctl enable-linger "$USER_NAME" 2>/dev/null || warn "could not enable linger; services will only run while you are logged in"; fi
  systemctl --user daemon-reload
  for t in $TIMER_LIST; do
    if is_disabled "$t.timer"; then systemctl --user disable --now "$t.timer" >/dev/null 2>&1 || true; else systemctl --user enable --now "$t.timer" >/dev/null 2>&1; fi
  done
  for s in $SERVICE_LIST; do
    if is_disabled "$s.service"; then systemctl --user disable --now "$s.service" >/dev/null 2>&1 || true
    else systemctl --user enable "$s.service" >/dev/null 2>&1; systemctl --user restart "$s.service"; fi
  done
  ok "services and timers running"
  [ -s "$DISABLED" ] && note "Left switched off (opt-in): $(tr '\n' ' ' < "$DISABLED")"
fi
if [ "$DRY" -eq 0 ]; then
  mkdir -p "$HOME/.local/bin"; ln -sf "$APP_DIR/bin/netmon" "$HOME/.local/bin/netmon"
  case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) warn "add ~/.local/bin to your PATH to use the 'netmon' command (or run $APP_DIR/bin/netmon)";; esac
fi

# ---------------------------------------------------------------- health check
say "8/8  Health check"
HC_BAD=0
hc() { if eval "$2" >/dev/null 2>&1; then ok "$1"; else warn "$1: FAILED  ($3)"; HC_BAD=1; fi; }
if [ "$DRY" -eq 1 ]; then note "[dry-run] skipped"
elif [ "$NO_SERVICES" -eq 1 ]; then note "skipped (--no-services): nothing is running"; hc "netmon.conf is valid" "$PY $APP_DIR/src/configcheck.py" "run: $APP_DIR/bin/netmon config-check"
else
  note "Waiting for the services to come up..."
  for _ in $(seq 1 40); do curl -fsS "http://localhost:$API_PORT/report/status" >/dev/null 2>&1 && curl -fsS "http://localhost:$WEB_PORT/index.html" >/dev/null 2>&1 && break; sleep 1; done
  hc "InfluxDB answers" "curl -fsS $INFLUX_URL/ping" "sudo systemctl status influxdb"
  hc "API answers on port $API_PORT" "curl -fsS http://localhost:$API_PORT/report/status" "netmon logs netmon-api"
  hc "web page answers on port $WEB_PORT" "curl -fsS http://localhost:$WEB_PORT/index.html" "netmon logs netmon-web"
  hc "settings are valid" "$PY $APP_DIR/src/configcheck.py" "netmon config-check"
  hc "no failed services" 'test -z "$(systemctl --user --failed --no-legend)"' "netmon status"
  hc "first check runs" "$PY $APP_DIR/src/netcheck.py" "netmon run netcheck"
fi

# --------------------------------------------------------------------- done
HOST="$(hostname)"
IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
say "Done"
cat <<EOF

  Open the control panel:  http://${IP:-$HOST}:$WEB_PORT   (or http://$HOST.local:$WEB_PORT)
EOF
if [ -n "$NEW_API_PASS" ]; then cat <<EOF

  Control-panel login (needed for settings, reboot, mail):
      user: admin     password: $NEW_API_PASS
  Saved in data/initial_credentials.txt. Change it with 'netmon passwd', then delete that file.
EOF
fi
cat <<EOF

  Manage it:   netmon status | doctor | logs | restart | config | update | uninstall
  Settings:    $APP_DIR/netmon.conf     (then: netmon restart)
  Data shows up within a minute; the first speed test within a few.
EOF
if [ "${NETMON_INSTALL_NTFY:-no}" = yes ] && [ "$DRY" -eq 0 ]; then
  echo; echo "  Push notifications: run  netmon notify-setup  (it prints your private topic and sends a test)."
fi
if [ "${NETMON_INSTALL_ROUTERLOG:-no}" = yes ]; then
  echo; echo "  Router log: in your router's admin page set the Remote Log Server / syslog to ${IP:-the address of this machine}, port 5514 (UDP)."
fi
if [ "${NETMON_INSTALL_TAILSCALE:-no}" = yes ]; then
  echo; echo "  Tailscale: install it ('curl -fsSL https://tailscale.com/install.sh | sh', then 'sudo tailscale up'), run 'sudo tailscale set --operator=\$USER',"
  echo "  then see docs/FEATURES.md ('Shared Outage Summary links' and 'The whole app from anywhere')."
fi
[ -n "${NETMON_BACKUP_TARGET:-}" ] && { echo; echo "  Remote backups: run  netmon backup-setup ${NETMON_BACKUP_TARGET}  (it asks for that machine's password once)."; }
echo
[ "$HC_BAD" -eq 0 ] || { echo "  Some checks failed: see the messages above, then 'netmon doctor'."; exit 1; }
