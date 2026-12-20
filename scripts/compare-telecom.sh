#!/usr/bin/env bash
# Run from a Linux filesystem with the pinned Python 3.11 benchmark venv active.
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONDONTWRITEBYTECODE=1
output=${1:?usage: bash scripts/compare-telecom.sh NEW_OUTPUT_DIR [CACHE_DIR]}
cache=${2:-"$output/cache"}
mkdir -p "$(dirname "$output")"
mkdir "$output"
mkdir -p "$cache"
python -c 'import sys; assert sys.version_info[:2] == (3, 11)'
/usr/bin/python3 -c 'import sys; assert sys.version_info[:2] == (3, 10)'
python -B -m benchmarks.telecom_fetch "$cache/upstream"
python -B -c 'from pathlib import Path; import sys; from benchmarks.retail_data import ensure_sources; ensure_sources(Path(sys.argv[1]), only=["AIOS"])' "$cache"
if [[ ! -d "$cache/wheels" ]]; then
  python -m pip download --only-binary=:all: --platform manylinux_2_17_x86_64 \
    --python-version 3.10 --implementation cp --abi cp310 --require-hashes \
    --dest "$cache/wheels" -r benchmarks/telecom-wheels.txt
fi
python -B -m benchmarks.telecom_data "$cache" "$output/prepared"
if [[ ${3:-} == --prepare-only ]]; then
  exit 0
fi
run_cell_matrix() {
  python -B -m benchmarks.telecom --prepared "$output/prepared" --cache "$cache" \
    --out "$output/$1" --seed "${TELECOM_SEED:-2026}" --concurrency 4 "${@:2}" | tee "$output/$1.log"
}
run_cell_matrix main --settings 2x512 1x128 2x256 1x512 2x128 1x256
run_cell_matrix memory --settings 2x96 1x96
python -B -m benchmarks.telecom_report "$output/main" "$output/telecom" --additional "$output/memory"
run_cell_matrix diagnostic --settings 2x512 1x128 --engines agentos agentos-pair agentos-single
python -B -m benchmarks.telecom_report "$output/diagnostic" "$output/diagnostic-report"
TELECOM_SEED=2027 run_cell_matrix repeat --settings 2x96 \
  --engines agentos aios-rr aios-fifo crewai autogen langgraph linux agentos-single
python -B -m benchmarks.telecom_report "$output/repeat" "$output/repeat-report"
