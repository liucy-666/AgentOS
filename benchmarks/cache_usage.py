"""Compare cache telemetry on identical and altered prefixes at a real model endpoint."""

import argparse
import asyncio
import io
import json
from pathlib import Path
import uuid

from agentos.runtime import Journal, Runtime


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--source", type=Path, default=Path("agentos/context.py"))
    args = parser.parse_args()
    source = args.source.read_text(encoding="utf-8")
    marker = uuid.uuid4().hex
    common = [f"prefix experiment {marker} A\n{source}", f"prefix experiment {marker} B\n{source}"]
    goal = {"goal": "Return only a one-sentence description of the purpose of this code."}
    tasks = [
        {"id": "initial", "op": "model", "context_indices": [0], "args": goal, "timeout": 45},
        {"id": "allow_cache_to_persist", "op": "sleep", "deps": ["initial"], "args": {"seconds": 6}, "timeout": 10},
        {"id": "same_prefix", "op": "model", "context_indices": [0], "args": goal,
         "deps": ["allow_cache_to_persist"], "timeout": 45},
        {"id": "altered_prefix", "op": "model", "context_indices": [1], "args": goal,
         "deps": ["same_prefix"], "timeout": 45},
    ]
    stream = io.StringIO()
    runtime = Runtime(Journal(stream), workers=1, memory_mib=256, model_slots=1, policy="fifo", compress=True)
    summary = asyncio.run(runtime.run(tasks, common))
    rows = [json.loads(line) for line in stream.getvalue().splitlines()]
    record = {"source": str(args.source), "states": summary["states"],
              "usage": [row for row in rows if row["event"] == "model_usage"]}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(record["usage"], ensure_ascii=False))
    return int(summary["counts"] != {"SUCCEEDED": len(tasks)})


if __name__ == "__main__":
    raise SystemExit(main())
