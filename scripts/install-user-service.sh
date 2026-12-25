#!/usr/bin/env bash
# Install only on explicit invocation. No root or machine-wide configuration.
set -euo pipefail
case "${1:-}" in
  --sandbox) options='--systemd' ;;
  '') options='' ;;
  *) echo 'usage: bash scripts/install-user-service.sh [--sandbox]' >&2; exit 2 ;;
esac
bin=$(command -v relayosd) || { echo 'Run make install and add its bin directory to PATH first.' >&2; exit 2; }
[[ "$bin" =~ ^/[a-zA-Z0-9_./+-]+$ ]] || { echo 'Use an absolute executable path without shell metacharacters.' >&2; exit 2; }
dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p "$dir"
file="$dir/relayos.service"
if [[ -e "$file" || -L "$file" ]]; then
  echo "Refusing to overwrite $file. Use systemctl --user edit relayos.service to customize." >&2
  exit 2
fi
umask 077
set -C
cat > "$file" <<EOF
[Unit]
Description=RelayOS user runtime

[Service]
Type=simple
ExecStart=$bin $options
Restart=on-failure
RestartSec=3
Delegate=cpu memory pids
UMask=0077

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now relayos.service
systemctl --user status --no-pager relayos.service
