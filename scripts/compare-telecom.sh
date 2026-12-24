#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
output=${1:?usage: bash scripts/compare-telecom.sh NEW_DIR [DATA_DIR]}
cache=${2:-build/data}
mkdir "$output"
make -s all
bash scripts/fetch-traces.sh "$cache"
for mode in on-demand always; do
  for slots in 1 2; do
    build/agentbench telecom --data "$cache" --workers "$slots" --memory-mib 512 \
      --concurrency 4 --peer-wait "$mode" > "$output/$mode-$slots.json"
  done
done
cat "$output"/*.json > "$output/results.jsonl"
build/agentreport csv "$output/results.jsonl" > "$output/results.csv"
build/agentreport html "$output/results.jsonl" > "$output/results.html"
