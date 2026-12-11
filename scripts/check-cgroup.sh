#!/usr/bin/env bash
set -euo pipefail

parent=${1:-/sys/fs/cgroup}
if [[ $(stat -fc '%T' "$parent") != cgroup2fs ]]; then
  echo "The parent directory must be on a writable cgroup v2 filesystem" >&2
  exit 2
fi
root=$(mktemp -d "$parent/agentos-check.XXXXXX")
trap 'rmdir "$root"' EXIT
echo '+cpu +memory' > "$root/cgroup.subtree_control"
if grep -qw pids "$root/cgroup.controllers"; then
  echo '+pids' > "$root/cgroup.subtree_control"
fi
export AGENTOS_TEST_CGROUP="$root"
python3 -B -m agentos doctor
python3 -B -m unittest discover -s tests -v
