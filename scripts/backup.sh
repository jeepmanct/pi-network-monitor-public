#!/bin/bash
# Full backup: InfluxDB history, settings and secrets.
# Writes one tarball to data/backups/ (keeps the newest BACKUP_KEEP; backups taken by
# `netmon update`, BACKUP_KIND=update, are named and counted apart and keep the newest
# BACKUP_KEEP_UPDATE, so a day of many updates cannot push older days out), then, if
# BACKUP_TARGET=user@host:/path is set, mirrors that folder to the remote
# machine with rsync over SSH (set it up with: netmon backup-setup).
set -uo pipefail
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
[ -f "$APP_DIR/netmon.conf" ] && { set -a; . "$APP_DIR/netmon.conf"; set +a; }
PY="$APP_DIR/.venv/bin/python"
INFLUX_URL="${INFLUX_URL:-http://localhost:8086}"; INFLUX_DB="${INFLUX_DB:-netmon}"
BACKUP_DIR="${BACKUP_DIR:-$APP_DIR/data/backups}"
BACKUP_KEEP="${BACKUP_KEEP:-14}"
BACKUP_KEEP_UPDATE="${BACKUP_KEEP_UPDATE:-5}"
BACKUP_HOST="${INFLUX_BACKUP_HOST:-127.0.0.1:8088}"
STAMP="$(date +%Y%m%d-%H%M%S)"
WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT
mkdir -p "$BACKUP_DIR"; chmod 700 "$BACKUP_DIR"
ok=1; remote_ok=-1
say() { echo "backup: $*"; }

say "InfluxDB ($INFLUX_DB)"
mkdir -p "$WORK/influx"
if command -v influxd >/dev/null && influxd backup -portable -database "$INFLUX_DB" -host "$BACKUP_HOST" "$WORK/influx" >"$WORK/influx.log" 2>&1; then :
else say "  FAILED: $(tail -2 "$WORK/influx.log" 2>/dev/null | tr '\n' ' ')"; ok=0; fi

say "settings and secrets"
mkdir -p "$WORK/config/systemd-user"
cp -p "$APP_DIR/netmon.conf" "$WORK/config/" 2>/dev/null
for f in mail_config.json api_credentials devices.json network_registry.json plan.json changes.json change_metrics.json selfcheck_history.json; do
  [ -f "$APP_DIR/data/$f" ] && cp -p "$APP_DIR/data/$f" "$WORK/config/"
done
cp -p "$HOME"/.config/systemd/user/*.timer "$WORK/config/systemd-user/" 2>/dev/null

# The outage log, events, short-drop history and alert history live in JSON files, not InfluxDB, so they are
# copied too (otherwise they exist nowhere but this SD card). Restore: copy back from data/ in the tarball by hand.
mkdir -p "$WORK/data"
for f in outage_log.json events.json blips.json alert_history.json alert_settings.json incidents.json network_settings.json \
         report_ledger.json abuse_sent.json abuse_reports.json multispeed.json ports.json \
         drop_probes.json hop_log.json watched_points.json path_log.json; do
  [ -f "$APP_DIR/data/$f" ] && cp -p "$APP_DIR/data/$f" "$WORK/data/"
done
# monthly archives of old drop, burst and hop records (src/archive.py)
[ -d "$APP_DIR/data/archive" ] && cp -rp "$APP_DIR/data/archive" "$WORK/data/"
# noise readings, places and marks (src/noise.py)
[ -d "$APP_DIR/data/noise" ] && cp -rp "$APP_DIR/data/noise" "$WORK/data/"

if [ "${BACKUP_KIND:-}" = update ]; then PREFIX=netmon-update- KEEP="$BACKUP_KEEP_UPDATE"; else PREFIX=netmon- KEEP="$BACKUP_KEEP"; fi
OUT="$BACKUP_DIR/$PREFIX$STAMP.tar.gz"
( umask 077; tar -czf "$OUT" -C "$WORK" . ) || { say "FAILED to write $OUT"; ok=0; }
[ -f "$OUT" ] && say "wrote $OUT ($(du -h "$OUT" | cut -f1))"

# keep only the newest N
ls -1t "$BACKUP_DIR/$PREFIX"[0-9]*.tar.gz 2>/dev/null | tail -n +"$((KEEP + 1))" | xargs -r rm -f

if [ -n "${BACKUP_TARGET:-}" ]; then
  say "copying to $BACKUP_TARGET"
  KEY="$APP_DIR/data/backup_key"
  if rsync -a --delete -e "ssh -i $KEY -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15" \
       "$BACKUP_DIR"/ "$BACKUP_TARGET"/ 2>"$WORK/rsync.log"; then remote_ok=1; say "  remote copy ok"
  else remote_ok=0; say "  remote copy FAILED: $(tail -2 "$WORK/rsync.log" | tr '\n' ' ')"; fi
fi

if [ "$ok" != 1 ] || [ "$remote_ok" = 0 ]; then
  "$PY" "$APP_DIR/src/events.py" record backup "Backup failed" "Local ok=$ok, remote ok=$remote_ok. Run 'netmon backup' to see the error." warning >/dev/null 2>&1
fi

# report the result so the Graphs page and alerts can notice stale backups
HOSTTAG="host=$(hostname)"
size_mb=$( [ -f "$OUT" ] && echo $(( $(stat -c %s "$OUT") / 1048576 )) || echo 0 )
lines="backup_success,$HOSTTAG value=$ok
backup_size_mb,$HOSTTAG value=$size_mb"
[ "$ok" = 1 ] && lines="$lines
backup_last_success_ts,$HOSTTAG value=$(date +%s)"
[ "$remote_ok" -ge 0 ] && lines="$lines
backup_remote_ok,$HOSTTAG value=$remote_ok"
curl -fsS -m 5 -XPOST "$INFLUX_URL/write?db=$INFLUX_DB" --data-binary "$lines" >/dev/null 2>&1 || true

[ "$ok" = 1 ] && [ "$remote_ok" != 0 ] && exit 0 || exit 1
