#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
output=${1:?usage: bash scripts/compare-adaptive.sh NEW_DIR [DATA_DIR]}
cache=${2:-build/data}
mkdir "$output"
make -s all
bash scripts/fetch-traces.sh "$cache"
for suite in telecom retail; do
  for slots in 1 2; do
    for policy in fifo aware adaptive; do
      build/agentbench "$suite" --data "$cache" --policy "$policy" --peer-wait on-demand \
        --workers "$slots" --memory-mib "$((256*slots))" --concurrency 4 >> "$output/results.jsonl"
    done
  done
done
build/agentreport csv "$output/results.jsonl" > "$output/report.csv"
build/agentreport html "$output/results.jsonl" > "$output/report.html"
