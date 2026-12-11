"""Compare identical AgentOS runs with and without PSI admission in a private cgroup."""

import argparse
import asyncio
from contextlib import contextmanager
import io
import json
import os
from pathlib import Path
import platform
from statistics import median
import subprocess
import sys
import time
import uuid

from agentos.resources import pressure
from agentos.runtime import Journal, Runtime
from .repository_perf import nearest_rank


PRESSURE_LOAD = """
from pathlib import Path
import os
import sys

mode, path = sys.argv[1:]
Path(path, "cgroup.procs").write_text(str(os.getpid()))
if mode == "cpu":
    while True:
        pass
else:
    while True:
        allocation = bytearray(112 * 1024 * 1024)
        del allocation
"""


def memory_events(data):
    return {key: int(value) for key, value in map(str.split, data.splitlines())}


@contextmanager
def stress(root, mode):
    group = root / f"psi-load-{uuid.uuid4().hex[:8]}"
    group.mkdir()
    processes = []
    try:
        if mode == "memory":
            (group / "memory.high").write_text(str(64 * 1024 * 1024))
            (group / "memory.max").write_text(str(256 * 1024 * 1024))
        parallel = 2 * len(os.sched_getaffinity(0)) if mode == "cpu" else 1
        for _ in range(parallel):
            processes.append(subprocess.Popen([sys.executable, "-c", PRESSURE_LOAD, mode, str(group)]))
        yield group
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
        for process in processes:
            process.wait(timeout=5)
        group.rmdir()


def samples(root, group):
    return {"system": pressure(), "scope": pressure(root), "load": pressure(group)}


async def trial(args, root, group, mode, repeat, enabled):
    tasks = [
        {"id": f"test-{index}", "op": "sandbox", "cpu_seconds": 20, "timeout": 45,
         "memory_mib": 192, "args": {"workspace": str(args.workspace),
                                   "argv": ["python3", "-B", "-m", "unittest", module]}}
        for index, module in enumerate(("tests.test_more", "tests.test_recipes") * 4)
    ]
    stream = io.StringIO()
    runtime = Runtime(Journal(stream), workers=4, memory_mib=768, model_slots=2, policy="aware",
                      compress=True, cgroup_root=root, pressure_threshold=args.threshold if enabled else None)
    before = samples(root, group)
    counters = memory_events((root / "memory.events").read_text())
    started = time.monotonic()
    job = asyncio.create_task(runtime.run(tasks))
    readings = []
    while not job.done():
        readings.append(samples(root, group))
        await asyncio.wait([job], timeout=0.5)
    result = job.result()
    wall_ms = (time.monotonic() - started) * 1000
    trace = [json.loads(line) for line in stream.getvalue().splitlines()]
    states = {(row["id"], row["state"]): row["elapsed_ms"] for row in trace if row["event"] == "state"}
    passing = [key for key, value in result["states"].items()
               if value["state"] == "SUCCEEDED" and value["result"]["returncode"] == 0]
    totals = memory_events((root / "memory.events").read_text())
    return {"mode": mode, "repeat": repeat, "psi_enabled": enabled, "wall_ms": wall_ms,
            "passing": len(passing), "tasks": len(tasks),
            "scope_memory_delta": {key: value - counters[key] for key, value in totals.items()},
            "task_memory_events": {row["id"]: memory_events(row["cgroup"]["memory.events"])
                                   for row in trace if row["event"] == "worker_exit"},
            "ready_to_complete_ms": [states[key, "SUCCEEDED"] - states[key, "READY"] for key in passing],
            "max_active_tools": max((row["active"] + 1 for row in trace if row["event"] == "dispatch"),
                                    default=0),
            "pressure_at_start": before, "pressure_samples": readings,
            "pressure_at_end": samples(root, group), "states": result["states"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--repetitions", type=int, default=3, choices=range(1, 7))
    parser.add_argument("--threshold", type=float, default=10)
    args = parser.parse_args()
    root = os.environ.get("AGENTOS_CGROUP_ROOT")
    if not root or not 0 < args.threshold < 100:
        parser.error("requires scripts/with-cgroup.sh and a PSI threshold between 0 and 100")
    root = Path(root)
    args.workspace = args.workspace.resolve(strict=True)
    runs = []
    for mode in ("memory", "cpu"):
        with stress(root, mode) as group:
            start = time.monotonic()
            warm = max(args.threshold, 25)
            other = "cpu" if mode == "memory" else "memory"
            while True:
                readings = samples(root, group)
                background = max(readings[scope].get(other, 0) for scope in ("scope", "system"))
                if time.monotonic() - start >= 10 and readings["scope"].get(mode, 0) >= warm \
                        and background < args.threshold:
                    break
                if time.monotonic() - start > 45:
                    raise RuntimeError(f"{mode} PSI did not stabilize under isolated load: {readings}")
                time.sleep(0.5)
            for repeat in range(1, args.repetitions + 1):
                for enabled in (False, True) if repeat % 2 else (True, False):
                    runs.append(asyncio.run(trial(args, root, group, mode, repeat, enabled)))
    comparison = {}
    for mode in ("cpu", "memory"):
        for enabled in (False, True):
            subset = [run for run in runs if run["mode"] == mode and run["psi_enabled"] == enabled]
            durations = [sample for run in subset for sample in run["ready_to_complete_ms"]]
            comparison[f"{mode}-{'on' if enabled else 'off'}"] = {
                "wall_median_ms": median(run["wall_ms"] for run in subset),
                "ready_to_complete_p99_ms": nearest_rank(durations, 0.99) if durations else None,
                "passing": sum(run["passing"] for run in subset),
                "tasks": sum(run["tasks"] for run in subset),
                "worker_oom_kills": sum(event["oom_kill"] for run in subset
                                        for event in run["task_memory_events"].values()),
                "scope_oom_kills": sum(run["scope_memory_delta"]["oom_kill"] for run in subset),
                "max_active_tools": max(run["max_active_tools"] for run in subset),
            }
    result = {"kernel": platform.release(), "python": platform.python_version(),
              "vcpus": len(os.sched_getaffinity(0)), "threshold": args.threshold,
              "summary": comparison, "runs": runs}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(comparison, indent=2))


if __name__ == "__main__":
    main()
