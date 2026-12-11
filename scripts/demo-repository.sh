#!/usr/bin/env bash
set -euo pipefail

if [[ -z ${AGENTOS_CGROUP_ROOT:-} ]]; then
  exec bash scripts/with-cgroup.sh bash "$0" "$@"
fi

python3 -B scripts/prepare-repair-demo.py
out=$(mktemp -d ccfa-workfiles/checks/repair-online.XXXXXX)
control_dir=$(mktemp -d)
socket="$control_dir/control.sock"
python3 -B -m agentos.daemon --socket "$socket" --database "$control_dir/workflows.sqlite3" \
  --workers 3 --per-workflow-workers 3 --model-slots 1 --memory-mib 768 >"$out/daemon.log" 2>&1 &
daemon_pid=$!
trap 'kill "$daemon_pid" 2>/dev/null || true; wait "$daemon_pid" 2>/dev/null || true' EXIT
for _ in $(seq 1 50); do
  if [[ -S $socket ]]; then break; fi
  kill -0 "$daemon_pid" 2>/dev/null || { cat "$out/daemon.log"; exit 1; }
  sleep 0.1
done
ctl=(python3 -B -m agentos.control --socket "$socket")
"${ctl[@]}" submit examples/repository_repair.json --wall-seconds 180 >"$out/submission.json"
id=$(python3 -c 'import json, sys; print(json.load(sys.stdin)["id"])' <"$out/submission.json")
timeout 185 "${ctl[@]}" watch "$id" >"$out/events.jsonl"
"${ctl[@]}" pstree "$id" | tee "$out/tree.txt"
python3 - "$out" <<'PY'
import json
import pathlib
import sys

out = pathlib.Path(sys.argv[1])
events = [json.loads(line) for line in (out / "events.jsonl").read_text(encoding="utf-8").splitlines()]
complete = next((event for event in reversed(events) if event["event"] == "complete"), {})
patch = next((event["result"]["patch"] for event in reversed(events)
              if isinstance(event.get("result"), dict) and event["result"].get("patch")), None)
if complete.get("status") != "SUCCEEDED" or not patch:
    raise SystemExit(f"repair failed or produced no patch: {out}")
(out / "repair.patch").write_text(patch, encoding="utf-8")
print(out)
PY
