#!/usr/bin/env bash
# Install only on explicit invocation. No root or machine-wide configuration.
set -euo pipefail
case "${1:-}" in
  --sandbox) options='--systemd' ;;
  '') options='' ;;
  *) echo 'usage: bash scripts/install-user-service.sh [--sandbox]' >&2; exit 2 ;;
esac
bin=$(command -v agentosd) || { echo 'Install agentos-runtime and activate its environment first.' >&2; exit 2; }
[[ "$bin" =~ ^/[a-zA-Z0-9_./+-]+$ ]] || { echo 'Use an absolute executable path without shell metacharacters.' >&2; exit 2; }
dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p "$dir"
file="$dir/agentos.service"
if [[ -e "$file" || -L "$file" ]]; then
  echo "Refusing to overwrite $file. Use systemctl --user edit agentos.service to customize." >&2
  exit 2
fi
umask 077
set -C
cat > "$file" <<EOF
[Unit]
Description=AgentOS user runtime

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
systemctl --user enable --now agentos.service
systemctl --user status --no-pager agentos.service
