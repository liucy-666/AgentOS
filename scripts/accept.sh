#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
out=${1:-/out}
mkdir -p "$out"
make -j2
build/agentos doctor | tee "$out/platform.json"
make test 2>&1 | tee "$out/tests.txt"
build/agentos run examples/unicode_repair.json --policy aware --events "$out/repair.jsonl" > "$out/repair-summary.json"
build/agentos pstree "$out/repair.jsonl" | tee "$out/repair-tree.txt"
build/agentos inspect "$out/repair.jsonl" audit > "$out/retry.json"
build/agentos inspect "$out/repair.jsonl" integrate | jq -er '.result.patch' > "$out/repair.patch"
git apply --check "$out/repair.patch"
build/agentos context "$out/repair.jsonl" > "$out/repair-context.json"
rc=0
build/agentos run examples/failure_isolation.json --events "$out/isolation.jsonl" > "$out/isolation-summary.json" || rc=$?
[[ $rc == 1 ]]
jq -e '.counts == {"FAILED":3,"SKIPPED":1,"SUCCEEDED":4}' "$out/isolation-summary.json" >/dev/null
build/agentos ps "$out/isolation.jsonl" | tee "$out/isolation-states.txt"
build/agentbench context | tee "$out/context-storage.json"
build/agentbench peer --workers 1 --memory-mib 96 | tee "$out/peer.json"
echo "AgentOS C acceptance passed"
