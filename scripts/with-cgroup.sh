#!/usr/bin/env bash
set -euo pipefail

if [[ ${1:-} != --inside ]]; then
  exec systemd-run --scope --quiet --property=Delegate=yes -- bash "$0" --inside "$@"
fi
shift
scope="/sys/fs/cgroup$(cut -d: -f3 /proc/self/cgroup)"
case "$scope" in
  /sys/fs/cgroup/*/*.scope) ;;
  *) echo 'expected a private systemd scope' >&2; exit 2 ;;
esac
mkdir "$scope/launcher"
echo "$$" > "$scope/launcher/cgroup.procs"
echo '+cpu +memory +pids' > "$scope/cgroup.subtree_control"
export AGENTOS_CGROUP_ROOT="$scope" AGENTOS_TEST_CGROUP="$scope"
exec "$@"
