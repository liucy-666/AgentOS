#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
parent=${1:-${AGENTOS_CGROUP_ROOT:-/sys/fs/cgroup}}
[[ $(stat -fc '%T' "$parent") == cgroup2fs ]]
root=$(mktemp -d "$parent/agentos-check.XXXXXXXX")
trap 'rmdir "$root"' EXIT
echo '+cpu +memory +pids' > "$root/cgroup.subtree_control"
export AGENTOS_CGROUP_ROOT="$root"
make -s all
diagnostics=$(build/agentos doctor)
printf '%s\n' "$diagnostics"
jq -e --arg root "$root" '
  .cgroup_v2 and .cgroup_root.path==$root and .cgroup_root.exists and .cgroup_root.writable
  and (.cgroup_root.subtree_controllers | contains(["cpu","memory","pids"]))
  and (.cgroup_root.sandbox_ready==.bwrap_available) and (.sandbox_configured==.cgroup_root.sandbox_ready)' <<< "$diagnostics"
work=$(mktemp -d)
trap 'rm -f "$work/events" "$work/summary"; rmdir "$work" "$root"' EXIT
rc=0
printf '%s\n' '{"tasks":[{"id":"quota","op":"cpu_bound","cpu_percent":25,"cpu_seconds":1,"memory_mib":64,"timeout":15}]}' |
  build/agentos run - --events "$work/events" > "$work/summary" || rc=$?
[[ $rc == 1 ]]
jq -es --argjson page "$(getconf PAGESIZE)" 'any(.[]; .event=="worker_limits" and (.cgroup["memory.high"] | tonumber) <= (60397977 + $page) and (.cgroup["memory.high"] | tonumber) >= (60397977 - $page) and .cgroup["cpu.max"]=="25000 100000" and .cgroup["memory.max"]=="67108864") and
        any(.[]; .event=="worker_exit" and .returncode == -9 and (.cgroup["cpu.stat"] | test("nr_throttled [1-9]")))' "$work/events"
bash scripts/check-recovery.sh "$root"
[[ -z $(find "$root" -mindepth 1 -type d -print -quit) ]]
