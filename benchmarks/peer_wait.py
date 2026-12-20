"""Compare peer wait policies on a sandboxed more-itertools patch review."""

import argparse
from collections import defaultdict
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import re
from statistics import median
import subprocess
import sys
import time

from agentos.runtime import PEER_WAIT_POLICIES
from .repository_perf import nearest_rank


MEMORY_MIB = 192
SOURCE = "more_itertools/recipes.py"
OLD = "return list(islice(iterable, n + 1))"
NEW = "return list(islice(iterable, n))"
CHANNEL = "review"


def workflow(workspace):
    def task(task_id, op, args, deps=()):
        return {"id": task_id, "op": op, "args": args, "deps": list(deps),
                "memory_mib": MEMORY_MIB, "cpu_seconds": 12, "timeout": 25}

    def send(to, **payload):
        return {"action": "send", "channel": CHANNEL, "to": to, **payload}

    def receive():
        return {"action": "recv", "channel": CHANNEL, "timeout": 3}

    baseline = task("baseline", "sandbox", {
        "workspace": str(workspace),
        "argv": ["python3", "-B", "-m", "unittest", "tests.test_recipes.TakeTests"],
    })
    author = task("author", "peer_exchange", {"steps": [
        {"action": "sandbox", "args": {"workspace": str(workspace), "action": "read",
                                       "path": SOURCE, "symbol": "take"}},
        send("reviewer", value={"old": OLD, "new": NEW}),
        receive(),
        send("reviewer", value={"accepted": True}),
    ]}, ["baseline"])
    reviewer = task("reviewer", "peer_exchange", {"steps": [
        receive(),
        {"action": "sandbox", "patch_from_peer": True, "expect_returncode": 0,
         "args": {"workspace": str(workspace), "action": "replace_and_exec", "path": SOURCE,
                  "argv": ["python3", "-B", "-m", "unittest", "tests.test_recipes"]}},
        send("author", from_tool=["returncode", "patch", "output"]),
        {**receive(), "expect": {"sender": "author", "value": {"accepted": True}}},
    ]}, ["baseline"])
    return {"channels": [{"name": CHANNEL, "members": ["author", "reviewer"]}],
            "tasks": [baseline, author, reviewer]}


def trace_metrics(events):
    live = set()
    park_started = {}
    resume_started = {}
    park_ms, resume_ms = [], []
    launches = messages = peak = 0
    for event in events:
        kind, task_id, now = event["event"], event.get("id"), event["elapsed_ms"]
        if kind == "worker_start":
            live.add(event["pid"])
            launches += 1
            peak = max(peak, len(live))
        elif kind == "worker_exit":
            live.remove(event["pid"])
        elif kind == "worker_limits" and event["cgroup"]["memory.max"] != str(MEMORY_MIB * 1024**2):
            raise RuntimeError("unexpected Worker memory limit")
        elif kind == "peer_yield":
            park_started[task_id] = now
        elif kind == "state" and event["state"] == "WAITING_MESSAGE":
            park_ms.append(now - park_started.pop(task_id))
        elif kind == "dispatch" and event["resuming"]:
            resume_started[task_id] = now
        elif kind == "peer_recv":
            messages += 1
            if event.get("inline"):
                resume_ms.append(event["resume_ms"])
            elif task_id in resume_started:
                resume_ms.append(now - resume_started.pop(task_id))
    if live:
        raise RuntimeError("Worker did not exit")
    return {"peak_workers": peak, "worker_launches": launches, "messages_delivered": messages,
            "park_ms": park_ms, "resume_ms": resume_ms}


def run_trial(out, fixture, scope, workers, policy, repeat):
    base = out / f"{workers}-{repeat:02d}-{policy}"
    trace = base.with_suffix(".events.jsonl")
    command = [
        sys.executable, "-B", "-m", "agentos", "run", str(fixture), "--policy", "fifo",
        "--workers", str(workers), "--memory-mib", str(workers * MEMORY_MIB),
        "--cgroup-root", str(scope), "--peer-wait", policy, "--events", str(trace),
    ]
    started = time.monotonic()
    process = subprocess.run(command, text=True, encoding="utf-8", capture_output=True, timeout=35)
    elapsed = (time.monotonic() - started) * 1000
    base.with_suffix(".json").write_text(process.stdout, encoding="utf-8")
    base.with_suffix(".stderr.txt").write_text(process.stderr, encoding="utf-8")
    if process.returncode not in (0, 1):
        raise RuntimeError(process.stderr)
    states = json.loads(process.stdout)["states"]
    if states["baseline"]["result"]["returncode"] != 1:
        raise RuntimeError("the unpatched repository must fail the regression tests")
    events = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    metrics = trace_metrics(events)
    if metrics["peak_workers"] > workers:
        raise RuntimeError(f"unexpected peak Worker count: {metrics}")
    tests_run = None
    if not process.returncode:
        review = states["author"]["result"]["received"][0]["value"]
        if review["returncode"] != 0 or NEW not in review["patch"] or metrics["messages_delivered"] != 3:
            raise RuntimeError("the workflow did not produce and verify the expected patch")
        tests_run = int(re.search(r"Ran (\d+) tests", review["output"])[1])
    return {"workers": workers, "mode": policy, "repeat": repeat, "success": process.returncode == 0,
            "wall_ms": elapsed, "verified_tests": tests_run,
            "errors": {key: row["error"] for key, row in states.items() if row["error"]}, **metrics}


def summarize(runs):
    groups = defaultdict(list)
    for run in runs:
        groups[run["workers"], run["mode"]].append(run)
    summary = {}
    for (workers, mode), group in groups.items():
        successful = [run for run in group if run["success"]]
        durations = [run["wall_ms"] for run in successful]
        summary[f"{workers}-{mode}"] = {
            "completed": len(successful), "runs": len(group),
            "completion_p95_ms": nearest_rank(durations, 0.95) if durations else None,
            "termination_p95_ms": nearest_rank([run["wall_ms"] for run in group], 0.95),
            "median_yields": median(len(run["park_ms"]) for run in group),
            "median_worker_launches": median(run["worker_launches"] for run in group),
            "median_switch_ms": median(sum(run["park_ms"] + run["resume_ms"]) for run in group),
        }
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--repetitions", type=int, default=20)
    args = parser.parse_args()
    root = os.environ.get("AGENTOS_CGROUP_ROOT")
    if not root or args.repetitions < 1:
        parser.error("run under scripts/with-cgroup.sh and set a positive repetition count")
    scope = Path(root)
    workspace = args.workspace.resolve(strict=True)
    source = (workspace / SOURCE).read_bytes()
    if source.count(OLD.encode()) != 1:
        parser.error("workspace must contain the prepared take() regression")
    args.out.mkdir(parents=True)
    fixture = args.out / "workflow.json"
    fixture.write_text(json.dumps(workflow(workspace), indent=2), encoding="utf-8")
    runs = []
    memory_events = {}
    for workers in (1, 2):
        whole_scope_mib = workers * MEMORY_MIB + 128
        (scope / "memory.max").write_text(str(whole_scope_mib * 1024**2))
        counters = scope / "memory.events"
        before = dict((name, int(value)) for name, value in map(str.split, counters.read_text().splitlines()))
        for repeat in range(1, args.repetitions + 1):
            offset = (repeat - 1) % len(PEER_WAIT_POLICIES)
            order = PEER_WAIT_POLICIES[offset:] + PEER_WAIT_POLICIES[:offset]
            for policy in order:
                runs.append(run_trial(args.out, fixture, scope, workers, policy, repeat))
            print(f"{workers} Worker, repeat {repeat}/{args.repetitions}", flush=True)
        memory_events[workers] = {name: int(value) - before[name]
                                  for name, value in map(str.split, counters.read_text().splitlines())}
    result = {
        "kernel": platform.release(), "python": platform.python_version(),
        "per_worker_mib": MEMORY_MIB, "scope_memory_mib": {"1": 320, "2": 512},
        "fixture_sha256": sha256(source).hexdigest(), "memory_events": memory_events,
        "runs": runs, "summary": summarize(runs),
    }
    (args.out / "comparison.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result["summary"], indent=2))


if __name__ == "__main__":
    main()
