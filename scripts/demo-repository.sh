#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
make -s all
out=$(mktemp -d "${TMPDIR:-/tmp}/agentos-repair.XXXXXXXX")
echo "Evidence: $out"
args=(build/agentos run examples/repository_repair.json --policy aware --events "$out/events.jsonl" --live)
if [[ -n ${AGENTOS_CGROUP_ROOT:-} ]]; then
  "${args[@]}" > "$out/result.json"
else
  bash scripts/with-cgroup.sh "${args[@]}" > "$out/result.json"
fi
build/agentos pstree "$out/events.jsonl"
jq -er '[.states[].result | select(.passed == true) | .patch] | last' "$out/result.json" > "$out/repair.patch"
(cd examples/repair && patch --dry-run -p1 < "$out/repair.patch")
