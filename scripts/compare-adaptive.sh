#!/usr/bin/env bash
# Use a Linux filesystem and the pinned Telecom environment. No model credentials.
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONDONTWRITEBYTECODE=1
output=$(realpath -m "${1:?usage: bash scripts/compare-adaptive.sh NEW_OUTPUT_DIR [CACHE_DIR]}")
cache=$(realpath -m "${2:-$output/cache}")
frozen=0e318a0b4519f17d42175a2d3220566e7be98f3b
git cat-file -e "$frozen^{commit}"
bash scripts/compare-telecom.sh "$output" "$cache" --prepare-only
mkdir "$output/frozen"
git archive "$frozen" | tar -x -C "$output/frozen"
settings=(2x96 2x512 1x128 2x128 1x96 2x256 1x256 1x512)
repeat=(2x512 2x96 2x128 1x96)
matrix() (
  cd "$1"
  local label=$2 seed=$3
  shift 3
  python -B -m benchmarks.telecom --prepared "$output/prepared" --cache "$cache" \
    --out "$output/$label" --seed "$seed" --concurrency 4 "$@" | tee "$output/$label.log"
)
matrix "$output/frozen" baseline 2027 --settings "${settings[@]}" \
  --engines agentos aios-rr aios-fifo crewai autogen langgraph linux
matrix "$PWD" adaptive 2027 --settings "${settings[@]}" --engines agentos-adaptive
python -B -m benchmarks.adaptive_report "$output/baseline" "$output/adaptive" "$output/comparison"
matrix "$PWD" reverse 2026 --settings "${repeat[@]}" --engines agentos-adaptive
matrix "$output/frozen" original 2026 --settings "${repeat[@]}" --engines agentos
python -B -m benchmarks.adaptive_report "$output/original" "$output/reverse" "$output/repeat"
bash scripts/with-cgroup.sh "$(command -v python)" -B -m benchmarks.adaptive_pressure > "$output/pressure.json"
matrix "$PWD" restart 2027 --settings 2x96 2x512 1x96 --engines agentos-adaptive-restart
python -B -m benchmarks.adaptive_report "$output/baseline" "$output/adaptive" "$output/ablation" \
  --restart "$output/restart"
