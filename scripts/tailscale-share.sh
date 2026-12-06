#!/bin/bash
# Make the read-only shared Outage Summary reachable from the PUBLIC internet with Tailscale Funnel.
#   scripts/tailscale-share.sh on       enable (asks first)
#   scripts/tailscale-share.sh off      disable, and the links stop working from outside straight away
#   scripts/tailscale-share.sh status
#
# Only the small share server (127.0.0.1:SHARE_LOCAL_PORT) is exposed, and only under the path /netmon: read-only routes behind an unguessable link.
# The control panel, API and every other page are NOT exposed.
#
# Funnel can only use ports 443, 8443 and 10000, and tailscale-serve.sh uses all three for your private tailnet access.
# SHARE_PORT (default 10000) is the port given to the share server.
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
[ -f "$APP_DIR/netmon.conf" ] && { set -a; . "$APP_DIR/netmon.conf"; set +a; }
PORT=${SHARE_PORT:-10000}; LOCAL=${SHARE_LOCAL_PORT:-5060}
case "$PORT" in 443|8443|10000) ;; *) echo "SHARE_PORT must be 443, 8443 or 10000 (the only ports Funnel allows)."; exit 1;; esac

case "${1:-status}" in
  on)
    curl -fsS -o /dev/null "http://127.0.0.1:$LOCAL/" 2>/dev/null; [ $? -eq 7 ] && { echo "The share server is not running (netmon restart, then netmon status)."; exit 1; }
    echo "This will make the shared Outage Summary reachable by ANYONE ON THE INTERNET who has a link, on port $PORT."
    echo "  - Only people holding an unguessable link can see anything; links expire and can be revoked on the page."
    echo "  - Nothing else is exposed. The page shows no IP addresses, device names or location."
    [ "$PORT" = 8443 ] && echo "  - The API over https (port 8443) will stop being served while this is on: the dashboard over https will not work."
    [ "$PORT" = 443 ] && echo "  - The dashboard over https (port 443) will stop being served while this is on."
    if [ "${2:-}" != "--yes" ]; then read -r -p "Type 'yes' to continue: " a; [ "$a" = yes ] || { echo "Cancelled."; exit 1; }; fi
    # clear a tailnet-only use of the port, but never the owner's sign-in, which shares it
    tailscale funnel status 2>/dev/null | grep -q "/netmon-app " || tailscale serve --https="$PORT" off >/dev/null 2>&1
    tailscale funnel --bg --set-path /netmon --https="$PORT" "http://127.0.0.1:$LOCAL" || exit 1
    tailscale funnel status ;;
  off)
    tailscale funnel --https="$PORT" off
    tailscale serve --https="$PORT" off >/dev/null 2>&1
    echo "Public sharing is off. To restore the private tailnet ports run: scripts/tailscale-serve.sh" ;;
  status) tailscale funnel status; echo; tailscale serve status ;;
  *) echo "usage: $0 on|off|status"; exit 1 ;;
esac
