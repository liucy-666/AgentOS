#!/usr/bin/env bash
set -euo pipefail

python3 -m agentos doctor | tee /out/platform.json
python3 -m unittest discover -s tests -v 2>&1 | tee /out/tests.txt
python3 -m agentos run examples/unicode_repair.json --policy aware --live \
  --events /out/repair.jsonl > /out/repair-summary.json
python3 - <<'PY'
import json
from pathlib import Path

summary = json.loads(Path("/out/repair-summary.json").read_text())
patch = summary["states"]["integrate"]["result"]["patch"]
if not patch:
    raise SystemExit("missing integrated patch")
Path("/out/repair.patch").write_text(patch, encoding="utf-8")
PY
python3 -m agentos pstree /out/repair.jsonl | tee /out/repair-tree.txt
python3 -m agentos inspect /out/repair.jsonl audit > /out/retry.json
python3 -m agentos context /out/repair.jsonl > /out/repair-context.json
exit_code=0
python3 -m agentos run examples/failure_isolation.json --events /out/isolation.jsonl \
  > /out/isolation-summary.json || exit_code=$?
if [[ "$exit_code" != 1 ]]; then
  echo "Expected exit code 1 for workflow with deliberate worker failures, got $exit_code" >&2
  exit 1
fi
python3 -m agentos ps /out/isolation.jsonl | tee /out/isolation-states.txt
python3 -m benchmarks.context_storage | tee /out/context-storage.json
printf '\nAgentOS openEuler acceptance passed.\n'
