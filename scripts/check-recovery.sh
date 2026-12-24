#!/usr/bin/env bash
# Called with the fresh, empty delegation created by check-cgroup.sh.
set -euo pipefail
root=$(realpath "${1:?delegation required}")
[[ "$root" == /sys/fs/cgroup/*/agentos-check.* && "$root" == "$AGENTOS_CGROUP_ROOT" ]]
tmp=$(mktemp -d)
pid=
other=
survivor=
finish() {
  if [[ -n "$survivor" ]]; then kill -KILL "$survivor" 2>/dev/null || true; wait "$survivor" || true; fi
  if [[ -n "$pid" ]]; then kill -TERM "$pid" 2>/dev/null || true; wait "$pid" || true; fi
  if [[ -n "$other" && -d "$other" ]]; then rmdir "$other"; fi
  rm -f "$tmp"/{db,db.lock,db-wal,db-shm,control,control.lock,input,log}
  rmdir "$tmp"
}
trap finish EXIT
ctl() { build/agentctl --socket "$tmp/control" "$@"; }
start() {
  build/agentosd --socket "$tmp/control" --database "$tmp/db" --workers 2 >> "$tmp/log" 2>&1 &
  pid=$!
  for ((n=0; n<120; n++)); do
    if ctl status >/dev/null 2>&1; then return; fi
    sleep .05
  done
  cat "$tmp/log" >&2
  return 1
}
wait_worker() {
  local tries task_pid
  for ((tries=0; tries<100; tries++)); do
    task_pid=$(ctl inspect "$id" work | jq -r '.pid // empty')
    if [[ "$task_pid" =~ ^[1-9][0-9]*$ ]]; then
      local path
      path=/sys/fs/cgroup$(cut -d: -f3 "/proc/$task_pid/cgroup")
      [[ "$path" == "$root"/agentos-"$id"-* && -d "$path" ]] || return 1
      echo "$path"
      return
    fi
    sleep .02
  done
  return 1
}
wait_frozen() {
  local group=$1 target=$2 tries
  for ((tries=0; tries<100; tries++)); do
    if grep -qx "frozen $target" "$group/cgroup.events"; then return; fi
    sleep .01
  done
  return 1
}
start
printf '%s\n' '{"tasks":[{"id":"work","op":"sleep","args":{"seconds":30},"timeout":60,"retries":1}]}' > "$tmp/input"
id=$(ctl submit "$tmp/input" --id-only)
[[ "$id" =~ ^[0-9a-f]{16}$ ]]
old=$(wait_worker)
# Even a sibling matching the same workflow prefix must never be scanned away.
other="$root/agentos-$id-0000000000000000"
mkdir "$other"
# The worker itself has PDEATHSIG. Give the test-owned group a process that
# survives daemon death so a plain rmdir cannot pass the recovery test.
sleep 60 &
survivor=$!
printf '%s\n' "$survivor" > "$old/cgroup.procs"
grep -qx "$survivor" "$old/cgroup.procs"
ctl pause "$id" work >/dev/null
[[ $(<"$old/cgroup.freeze") == 1 ]]
wait_frozen "$old" 1
ctl resume "$id" work >/dev/null
[[ $(<"$old/cgroup.freeze") == 0 ]]
wait_frozen "$old" 0
kill -KILL "$pid"
wait "$pid" || [[ $? == 137 ]]
pid=
[[ -d "$old" ]]
kill -0 "$survivor"
grep -qx "$survivor" "$old/cgroup.procs"
start
new=$(wait_worker)
[[ "$new" != "$old" && ! -d "$old" && -d "$other" ]]
rc=0
wait "$survivor" || rc=$?
survivor=
[[ $rc == 137 ]]
ctl pause "$id" work >/dev/null
ctl kill "$id" work | jq -e '.state=="CANCELLED"'
ctl watch "$id" | jq -es --arg path "$old" '
  any(.[]; .event=="worker_start" and .cgroup_path==$path) and
  any(.[]; .event=="recovered") and any(.[]; .event=="cancel_requested") and
  any(.[]; .event=="worker_exit" and .returncode==-15)'
[[ ! -d "$new" && -d "$other" ]]
echo "PASS confirmed freeze/thaw, live process cleanup after crash, sibling preservation and graceful kill"
