#!/bin/bash
# Publish the monitor over HTTPS to your tailnet (never the public internet)
# with Tailscale Serve. Needs Tailscale installed and signed in, and
# HTTPS Certificates enabled in the Tailscale admin console (DNS page).
#   scripts/tailscale-serve.sh        enable
#   scripts/tailscale-serve.sh off    disable
# One-time: sudo tailscale set --operator=$USER   (so this needs no sudo)
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
[ -f "$APP_DIR/netmon.conf" ] && { set -a; . "$APP_DIR/netmon.conf"; set +a; }
WEB=${WEB_PORT:-8080}; API=${API_PORT:-5050}
# The API already listens on its plain port on every interface, so its HTTPS copy uses 8443 (the UI picks it when loaded via https).
# Never touch a port that is currently public (Funnel) for the shared Outage Summary: putting the API there would publish them.
public_port() { tailscale funnel status 2>/dev/null | grep -q ":$1 (Funnel on)"; }
serve_port() {
  if public_port "$1"; then echo "skipping port $1: it is public for shared links (run scripts/tailscale-share.sh off first)"; return; fi
  tailscale serve --bg --https="$1" "$2"
}
if [ "${1:-}" = "off" ]; then
  for p in 443 8443 10000; do public_port "$p" || tailscale serve --https=$p off; done; exit 0
fi
serve_port 443   "http://localhost:$WEB"
serve_port 8443  "http://localhost:$API"
tailscale serve status
