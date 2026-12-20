"""Measure the wait policy on a bidirectional replay/audit exchange."""
import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import platform
import statistics
import tempfile
import time

from agentos.runtime import Runtime, Journal, PEER_WAIT_POLICIES
from .peer_wait import trace_metrics, MEMORY_MIB
from .retail import counters, dump, limit_scope, percentile
from .retail_data import cases, ensure_sources, workspace
from .retail_engines import arguments


class Recorder(Journal):
    def __init__(self):
        super().__init__()
        self.rows = []

    def emit(self, *args, **kwargs):
        row = super().emit(*args, **kwargs)
        self.rows.append(row)
        return row


def workflow(root, case):
    recv = {"action": "recv", "channel": "work", "timeout": 1}
    replay = [
        {"action": "tool", "args": arguments(root, case, "replay")},
        {"action": "send", "channel": "work", "to": "audit", "from_tool": ["db", "observations"]}, recv,
    ]
    audit = [
        recv, {"action": "tool", "args": arguments(root, case, "audit"), "from_peer": True},
        {"action": "send", "channel": "work", "to": "replay",
         "from_tool": ["task_id", "db", "reference_db", "state_match", "calls", "observations", "observation_matches"]},
    ]
    return {"tasks": [{"id": name, "op": "peer_exchange", "args": {"steps": steps},
                       "memory_mib": MEMORY_MIB, "cpu_seconds": 8, "timeout": 12}
                      for name, steps in (("replay", replay), ("audit", audit))],
            "channels": [{"name": "work", "members": ["replay", "audit"]}]}


async def compare(args):
    scope, limits = limit_scope(768)
    ensure_sources(args.cache)
    args.out.mkdir(parents=True)
    reference = json.loads(args.reference.read_bytes())
    if (reference["engine"] != "linux" or reference["trial"] != 0 or reference["delivered"] != 115
            or reference["limits"] != limits):
        raise ValueError("a completed trial-0 Linux reference with matching limits is required")
    digests = {row["id"]: row["digest"] for row in reference["rows"]}
    results = []
    with tempfile.TemporaryDirectory() as tmp, (args.out / "rows.jsonl").open("x") as log:
        root = Path(tmp)
        workspace(args.cache, root)
        for index, case in enumerate(cases(args.cache, 0)):
            plan = workflow(root, case)
            for workers in ((1, 2) if index % 2 == 0 else (2, 1)):
                for offset in range(3):
                    mode = PEER_WAIT_POLICIES[(index + offset) % 3]
                    journal = Recorder()
                    runtime = Runtime(journal, workers=workers, memory_mib=MEMORY_MIB * workers, model_slots=1,
                                      policy="fifo", compress=True, cgroup_root=scope, peer_wait=mode)
                    start = time.perf_counter()
                    result = await asyncio.wait_for(runtime.run(plan["tasks"], channels=plan["channels"]), 30)
                    duration = (time.perf_counter() - start) * 1000
                    trace = trace_metrics(journal.rows)
                    if trace["peak_workers"] > workers:
                        raise ValueError("Worker limit violated")
                    row = {"id": index, "workers": workers, "mode": mode, "ms": duration, **trace,
                           "errors": {k: v["error"] for k, v in result["states"].items() if v["error"]}}
                    if result["counts"] == {"SUCCEEDED": 2}:
                        value = result["states"]["replay"]["result"]["received"][0]["value"]
                        row["digest"] = hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
                    row["correct"] = row.get("digest") == digests[index] and trace["messages_delivered"] == 2
                    print(json.dumps(row), file=log, flush=True)
                    results.append(row)
            print(f"{index+1}/115", flush=True)
    summary = []
    for workers in (1, 2):
        for mode in PEER_WAIT_POLICIES:
            cell = [r for r in results if (r["workers"], r["mode"]) == (workers, mode)]
            ok = [r for r in cell if r["correct"]]
            summary.append({"workers": workers, "policy": mode, "offered": len(cell), "delivered": len(ok),
                            "p95_ms": percentile([r["ms"] for r in ok], .95),
                            "failed_p95_ms": percentile([r["ms"] for r in cell if not r["correct"]], .95),
                            "median_starts": statistics.median(r["worker_launches"] for r in cell),
                            "median_switch_ms": statistics.median(sum(r["park_ms"] + r["resume_ms"]) for r in cell)})
    dump(args.out / "comparison.json", {"kernel": platform.release(), "limits": limits, "summary": summary,
                                       "memory_events": counters(scope / "memory.events")})
    print(json.dumps(summary))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("cache", "out", "reference"):
        parser.add_argument("--" + flag, type=Path, required=True)
    asyncio.run(compare(parser.parse_args()))
