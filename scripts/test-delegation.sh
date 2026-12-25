#!/usr/bin/env bash
# Run only as the main process of a fresh, delegated transient service.
set -euo pipefail
root=/sys/fs/cgroup$(cut -d: -f3 /proc/self/cgroup)
[[ $root == /sys/fs/cgroup/*/run-*.service && -w "$root/cgroup.procs" ]]
mkdir "$root/launcher"
echo "$$" > "$root/launcher/cgroup.procs"
echo '+cpu +memory +pids' > "$root/cgroup.subtree_control"
export AGENTOS_CGROUP_ROOT=$root
bash scripts/check-cgroup.sh "$root"
echo "PASS cgroup membership, cpu throttling, memory budget and cleanup"
if bwrap --unshare-all --unshare-user --ro-bind /usr /usr --ro-bind /lib /lib --ro-bind /lib64 /lib64 -- /usr/bin/true; then
  jq -n --arg dir "$PWD/build" '{context:["File: example\nHello\nHELLO\n"],tasks:[{id:"check",op:"tool",memory_mib:192,timeout:20,args:{workspace:$dir,argv:["./text-review","--worker","duplicates"]}}]}' |
    build/relayos run - | jq -e '.states.check.result.duplicates == [[1,2]]'
  echo "PASS isolated JSON tool in bubblewrap"
else
  echo "Unprivileged namespaces unavailable on this runner. Sandbox test skipped."
fi
