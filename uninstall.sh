#!/bin/bash
# Removes the Pi Network Monitor services, the `netmon` command and the sudo rule.
# Keeps your data (InfluxDB, data/ and logs/ in this folder) unless you pass --purge-data.
# InfluxDB itself, the apt packages and this folder are left alone.
#
#   ./uninstall.sh                 ask, then remove the services
#   ./uninstall.sh --yes           do not ask
#   ./uninstall.sh --purge-data    also delete data/, logs/ and the InfluxDB database (asks again)
#   ./uninstall.sh --dry-run       show what would happen
#   ./uninstall.sh --no-services   only delete files; do not call systemctl (containers, testing)
set -u
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
UNIT_DIR="${NETMON_UNIT_DIR:-$HOME/.config/systemd/user}"
YES=0; PURGE=0; DRY=0; NOSVC=0
for a in "$@"; do
  case "$a" in
    -y|--yes) YES=1 ;; --purge-data) PURGE=1 ;; --dry-run) DRY=1 ;; --no-services) NOSVC=1 ;;
    -h|--help) sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $a"; exit 2 ;;
  esac
done
doit() { if [ "$DRY" -eq 1 ]; then echo "[dry-run] $*"; else "$@"; fi; }
sc() { [ "$NOSVC" -eq 1 ] || doit systemctl --user "$@"; }
ask() { [ "$YES" -eq 1 ] && return 0; local a; read -rp "$1 [y/N] " a || return 1; [[ "$a" =~ ^[Yy] ]]; }

ask "Stop and remove the monitor services?" || { echo "Nothing was changed."; exit 0; }
. "$APP_DIR/scripts/units.sh"
for u in $TIMER_LIST; do
  sc disable --now "$u.timer" 2>/dev/null
  doit rm -f "$UNIT_DIR/$u.timer" "$UNIT_DIR/$u.service"
done
for u in $SERVICE_LIST; do
  sc disable --now "$u.service" 2>/dev/null
  doit rm -f "$UNIT_DIR/$u.service"
done
sc daemon-reload
[ -L "$HOME/.local/bin/netmon" ] && [ "$(readlink -f "$HOME/.local/bin/netmon")" = "$APP_DIR/bin/netmon" ] && doit rm -f "$HOME/.local/bin/netmon"
if [ -f /etc/sudoers.d/pi-network-monitor ]; then doit sudo rm -f /etc/sudoers.d/pi-network-monitor; fi
doit rm -f "$APP_DIR/web/config.js"
if [ "$PURGE" -eq 1 ]; then
  if ask "Really delete $APP_DIR/data, $APP_DIR/logs and the InfluxDB database?"; then
    doit rm -rf "$APP_DIR/data" "$APP_DIR/logs"
    [ -f "$APP_DIR/netmon.conf" ] && { set -a; . "$APP_DIR/netmon.conf"; set +a; }
    if [ "$DRY" -eq 1 ]; then echo "[dry-run] DROP DATABASE ${INFLUX_DB:-netmon} at ${INFLUX_URL:-http://localhost:8086}"
    else curl -fsS -XPOST "${INFLUX_URL:-http://localhost:8086}/query" --data-urlencode "q=DROP DATABASE ${INFLUX_DB:-netmon}" >/dev/null && echo "InfluxDB database dropped."; fi
  fi
fi
echo "Removed. The code in $APP_DIR is untouched; delete the folder yourself if you want it gone."
