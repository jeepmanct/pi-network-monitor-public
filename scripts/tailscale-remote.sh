#!/bin/bash
# The whole app from anywhere, behind a sign-in (password + authenticator code), through Tailscale Funnel.
#   scripts/tailscale-remote.sh on|off|status
# Funnel points only at the sign-in gateway (127.0.0.1:REMOTE_LOCAL_PORT), under /netmon-app on the same port as shared links.
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
[ -f "$APP_DIR/netmon.conf" ] && { set -a; . "$APP_DIR/netmon.conf"; set +a; }
PORT=${SHARE_PORT:-10000}; LOCAL=${REMOTE_LOCAL_PORT:-5061}; PY="${NETMON_PY:-$APP_DIR/.venv/bin/python}"
case "$PORT" in 443|8443|10000) ;; *) echo "SHARE_PORT must be 443, 8443 or 10000 (the only ports Funnel allows)."; exit 1;; esac

case "${1:-status}" in
  on)
    "$PY" "$APP_DIR/src/gateway.py" configured || { echo "Set up the sign-in first: netmon remote setup"; exit 1; }
    curl -fsS -o /dev/null "http://127.0.0.1:$LOCAL/healthz" || { echo "The sign-in gateway is not running (netmon restart, then netmon status)."; exit 1; }
    echo "This puts the sign-in page for the WHOLE APP, controls included, on the public internet (port $PORT, /netmon-app)."
    echo "  Anyone who gets your password and a current code can do everything you can, including shutting down the Pi."
    if [ "${2:-}" != "--yes" ]; then read -r -p "Type 'yes' to continue: " a; [ "$a" = yes ] || { echo "Cancelled."; exit 1; }; fi
    tailscale funnel --bg --set-path /netmon-app --https="$PORT" "http://127.0.0.1:$LOCAL" || exit 1
    tailscale funnel status ;;
  off)
    tailscale funnel --https="$PORT" --set-path /netmon-app off
    "$PY" "$APP_DIR/src/gateway.py" signout
    tailscale funnel status ;;
  status) tailscale funnel status ;;
  *) echo "usage: $0 on|off|status"; exit 1 ;;
esac
