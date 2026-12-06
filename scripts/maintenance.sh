#!/bin/bash
# Weekly: prune old logs (full backups run daily via scripts/backup.sh).
set -u
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$APP_DIR/.venv/bin/python"
LOG_DIR="$("$PY" -c "import sys; sys.path.insert(0,'$APP_DIR/src'); import config; print(config.LOG_DIR)")"

find "$LOG_DIR" -name '*.log' -mtime +30 -delete
find "$APP_DIR/data/grafana_backups" -name '*.json' -mtime +90 -delete 2>/dev/null
exit 0
