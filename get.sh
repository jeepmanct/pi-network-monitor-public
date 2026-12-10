#!/bin/bash
# Download Pi Network Monitor and run its installer. Run as your normal user, not root:
#   curl -fsSL https://raw.githubusercontent.com/jeepmanct/pi-network-monitor-public/main/get.sh | bash
# NETMON_DIR chooses the folder (default ~/pi-network-monitor). Options are passed to install.sh: ... | bash -s -- --yes
set -euo pipefail

main() {
  local repo="${NETMON_REPO:-https://github.com/jeepmanct/pi-network-monitor-public.git}" dir="${NETMON_DIR:-$HOME/pi-network-monitor}"
  [ "$(id -u)" -ne 0 ] || { echo "Run this as your normal user, not with sudo." >&2; exit 1; }
  if ! command -v git >/dev/null; then
    command -v apt-get >/dev/null || { echo "Please install git first." >&2; exit 1; }
    echo "Installing git (you may be asked for your password)..."
    sudo apt-get update -qq && sudo apt-get install -y -qq git ca-certificates
  fi
  if [ -d "$dir/.git" ]; then
    echo "$dir is already there: running its installer again. To update it, use 'netmon update'."
  elif [ -e "$dir" ]; then
    echo "$dir exists and is not a copy of this program. Set NETMON_DIR to another folder." >&2; exit 1
  else
    git clone "$repo" "$dir"
  fi
  # piped into bash, stdin is this script: give the installer the keyboard back so it can ask its questions
  if [ ! -t 0 ] && { : < /dev/tty; } 2>/dev/null; then exec "$dir/install.sh" "$@" < /dev/tty; fi
  exec "$dir/install.sh" "$@"
}

main "$@"          # a download cut off part way runs nothing
