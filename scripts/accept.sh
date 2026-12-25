#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
out=${1:-/out}
mkdir -p "$out"
make -j2
build/relayos doctor | tee "$out/platform.json"
make test 2>&1 | tee "$out/tests.txt"
build/relayos run examples/unicode_repair.json --policy aware --events "$out/repair.jsonl" > "$out/repair-summary.json"
build/relayos pstree "$out/repair.jsonl" | tee "$out/repair-tree.txt"
build/relayos inspect "$out/repair.jsonl" audit > "$out/retry.json"
build/relayos inspect "$out/repair.jsonl" integrate | jq -er '.result.patch' > "$out/repair.patch"
git apply --check "$out/repair.patch"
build/relayos context "$out/repair.jsonl" > "$out/repair-context.json"
rc=0
build/relayos run examples/failure_isolation.json --events "$out/isolation.jsonl" > "$out/isolation-summary.json" || rc=$?
[[ $rc == 1 ]]
jq -e '.counts == {"FAILED":3,"SKIPPED":1,"SUCCEEDED":4}' "$out/isolation-summary.json" >/dev/null
build/relayos ps "$out/isolation.jsonl" | tee "$out/isolation-states.txt"
build/relaybench context | tee "$out/context-storage.json"
build/relaybench peer --workers 1 --memory-mib 96 | tee "$out/peer.json"
for mode in off on; do
  build/relaybench priority --priority-inheritance "$mode" --repeat 10
done | tee "$out/priority.jsonl"
jq -es '
  length==2 and all(.[]; .completed==10 and .failed==0 and .peak_slots==1 and
    .timed_replies==10 and (.lead_wait_p50_ms|type)=="number" and .lead_wait_p50_ms>=0 and
    .lead_wait_p95_ms>=.lead_wait_p50_ms and .targeted_yields==10 and .matched_handoffs==10 and .messages==30) and
  (.[0] | .priority_inheritance==false and .immediate_handoffs==0 and
    .intervening_dispatches==30 and .inherited_dispatches==0 and .changed_picks==0) and
  (.[1] | .priority_inheritance==true and .immediate_handoffs==10 and
    .intervening_dispatches==0 and .inherited_dispatches==30 and .changed_picks==30)
' "$out/priority.jsonl"
build/relayreport csv "$out/priority.jsonl" > "$out/priority.csv"
build/relayreport html "$out/priority.jsonl" > "$out/priority.html"
for mode in off last on; do
  build/relaybench inference --kv-routing "$mode" --repeat 10
done | tee "$out/inference.jsonl"
jq -es '
  length==3 and all(.[]; .completed==10 and .failed==0 and .routed_requests==70 and
    .cache_hit_ratio==null and .cached_tokens==null and .measured_prompt_tokens==0) and
  map(.kv_routing)==["off","last","on"] and map(.prefix_matches)==[10,30,40] and
  map(.affinity_routes)==[0,10,20]
' "$out/inference.jsonl"
build/relayreport csv "$out/inference.jsonl" > "$out/inference.csv"
build/relayreport html "$out/inference.jsonl" > "$out/inference.html"
echo "RelayOS C acceptance passed"
