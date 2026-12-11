"""Compare scheduling, isolation overhead, and recovery on reproducible workloads."""

import argparse
import asyncio
import json
from math import ceil
import os
from pathlib import Path
import platform
from statistics import median
import subprocess
import sys
import tempfile
import time


PROJECT = Path(__file__).resolve().parents[1]
JOBS = {
    "background-a": ("tests.test_more", ()),
    "background-b": ("tests.test_more", ()),
    "gate": ("tests.test_recipes", ()),
    "critical": ("tests.test_more", ("gate",)),
    "join": ("tests.test_recipes", ("critical",)),
}


async def asyncio_baseline(workspace, workers):
    slots = asyncio.Semaphore(workers)
    completed = {key: asyncio.Event() for key in JOBS}
    start = time.monotonic()

    async def run(key, module, dependencies):
        for dependency in dependencies:
            await completed[dependency].wait()
        queued = time.monotonic()
        async with slots:
            queue_ms = (time.monotonic() - queued) * 1000
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-B", "-m", "unittest", module, cwd=workspace,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
            )
            _, output = await process.communicate()
            if process.returncode:
                raise RuntimeError(output.decode(errors="replace"))
        completed[key].set()
        return key, {"queue_ms": queue_ms, "complete_ms": (time.monotonic() - start) * 1000}

    return dict(await asyncio.gather(*(run(key, *job) for key, job in JOBS.items())))


def process_memory(pid):
    pending = [pid]
    rss = pss = sampled = missing = 0
    while pending:
        child = pending.pop()
        root = Path("/proc") / str(child)
        try:
            pending.extend(int(value) for value in (root / "task" / str(child) / "children").read_text().split())
        except OSError:
            pass
        try:
            fields = dict(line.split(":", 1) for line in (root / "smaps_rollup").read_text().splitlines() if ":" in line)
            rss += int(fields["Rss"].split()[0])
            pss += int(fields["Pss"].split()[0])
            sampled += 1
        except (OSError, KeyError, ValueError):
            missing += 1
    return rss, pss, sampled, missing


def measure(command):
    started = time.monotonic()
    rss = pss = observed = missing = 0
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        with subprocess.Popen(command, cwd=PROJECT, stdout=out, stderr=err) as process:
            while process.poll() is None:
                rss_now, pss_now, sampled, unavailable = process_memory(process.pid)
                rss = max(rss, rss_now)
                pss = max(pss, pss_now)
                observed = max(observed, sampled)
                missing += unavailable
                time.sleep(0.04)
        out.seek(0)
        err.seek(0)
        return process.returncode, out.read(), err.read(), {
            "wall_ms": (time.monotonic() - started) * 1000, "peak_rss_kib": rss, "peak_pss_kib": pss,
            "max_sampled_processes": observed, "unavailable_process_samples": missing,
        }


def rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def run_matrix(directory, workspace, repetitions, cgroup):
    workflow = directory / "repository-perf-workflow.json"
    workflow.write_text(json.dumps({"tasks": [
        {"id": key, "op": "sandbox", "deps": list(dependencies), "cpu_seconds": 20,
         "memory_mib": 192, "timeout": 30, "args": {"workspace": str(workspace),
                                                       "argv": ["python3", "-B", "-m", "unittest", module]}}
        for key, (module, dependencies) in JOBS.items()
    ]}), encoding="utf-8")
    runs = []
    modes = [(policy, workers) for workers in (2, 4) for policy in ("fifo", "aware", "asyncio")]
    for repeat in range(repetitions):
        for policy, workers in modes[repeat:] + modes[:repeat]:
            if policy == "asyncio":
                code, stdout, stderr, timing = measure([sys.executable, "-B", "-m", "benchmarks.repository_perf",
                                                       "--baseline", str(workspace), str(workers)])
                if code:
                    raise RuntimeError(stderr.decode(errors="replace"))
                tasks = json.loads(stdout)
                queue = [item["queue_ms"] for item in tasks.values()]
                critical = tasks["join"]["complete_ms"]
                sandbox_ms = []
            else:
                with tempfile.TemporaryDirectory() as scratch:
                    events = Path(scratch) / "events.jsonl"
                    code, stdout, stderr, timing = measure([
                        sys.executable, "-B", "-m", "agentos", "run", str(workflow), "--workers", str(workers),
                        "--policy", policy, "--memory-mib", "768", "--events", str(events), "--cgroup-root", cgroup,
                    ])
                    if code:
                        raise RuntimeError((stdout + stderr).decode(errors="replace"))
                    result = json.loads(stdout)
                    trace = rows(events)
                if any(node["result"]["returncode"] for node in result["states"].values()):
                    raise RuntimeError("repository tests failed")
                queue = [event["queue_ms"] for event in trace if event["event"] == "dispatch"]
                critical = next(event["elapsed_ms"] for event in trace if event.get("id") == "join"
                                and event.get("state") == "SUCCEEDED")
                sandbox_ms = [node["result"]["sandbox_ms"] for node in result["states"].values()]
            runs.append({"policy": policy, "workers": workers, "repeat": repeat + 1, **timing,
                         "critical_ms": critical, "queue_ms": queue, "sandbox_ms": sandbox_ms})
    return runs


def nearest_rank(values, fraction):
    return sorted(values)[ceil(len(values) * fraction) - 1]


def summarize(runs):
    variants = sorted({(run["policy"], run["workers"]) for run in runs})
    summary = []
    for policy, workers in variants:
        items = [run for run in runs if (run["policy"], run["workers"]) == (policy, workers)]
        queue = [value for item in items for value in item["queue_ms"]]
        summary.append({"policy": policy, "workers": workers, "runs": len(items),
                        "wall_ms": median(item["wall_ms"] for item in items),
                        "critical_ms": median(item["critical_ms"] for item in items),
                        "queue_p50_ms": median(queue), "queue_p99_ms": nearest_rank(queue, 0.99),
                        "peak_pss_kib": median(item["peak_pss_kib"] for item in items),
                        "peak_rss_kib": median(item["peak_rss_kib"] for item in items)})
    return summary


def measure_faults(directory, cgroup):
    events = directory / "faults.jsonl"
    code, out, stderr, timing = measure([
        sys.executable, "-B", "-m", "agentos", "run", "examples/failure_isolation.json", "--events", str(events),
        "--workers", "4", "--memory-mib", "384", "--cgroup-root", cgroup,
    ])
    if code != 1:
        raise RuntimeError((out + stderr).decode(errors="replace"))
    result = json.loads(out)
    if result["counts"] != {"SUCCEEDED": 4, "FAILED": 3, "SKIPPED": 1}:
        raise RuntimeError("fault replay produced unexpected task states")
    times = rows(events)
    first_exit = next(item["elapsed_ms"] for item in times if item.get("id") == "recoverable"
                      and item["event"] == "worker_exit" and item["attempt"] == 1)
    recovered = next(item["elapsed_ms"] for item in times if item.get("id") == "recoverable"
                     and item.get("state") == "SUCCEEDED")
    return {**timing, "counts": result["counts"], "recovery_ms": recovered - first_exit}


def measure_context(directory, workspace, repetitions):
    source = (workspace / "tests" / "test_more.py").read_text(encoding="utf-8")
    text = ((source + "\n") * ceil((1024 * 1024) / len(source)))[:1024 * 1024]
    cases = [("independent", False, False), ("shared", True, False), ("compressed", True, True)]
    samples = []
    workflow = directory / "context-workflow.json"
    for repeat in range(repetitions):
        offset = repeat % len(cases)
        for name, shared, compress in cases[offset:] + cases[:offset]:
            tasks = [{"id": f"reader-{index}", "op": "sleep", "args": {"seconds": 0.45},
                      "append": [] if shared else [text]} for index in range(4)]
            workflow.write_text(json.dumps({"tasks": tasks, "context": [text] if shared else []}), encoding="utf-8")
            command = [sys.executable, "-B", "-m", "agentos", "run", str(workflow),
                       "--workers", "4", "--memory-mib", "384"]
            if not compress:
                command.append("--no-compression")
            code, out, err, timing = measure(command)
            if code:
                raise RuntimeError((out + err).decode(errors="replace"))
            stats = json.loads(out)["peak_context"]
            samples.append({"layout": name, "repeat": repeat + 1, **timing, **stats})
    return samples


def measure_stress(directory, workspace, repetitions, cgroup):
    healthy = [{"id": f"suite-{index:02d}", "op": "sandbox", "memory_mib": 128, "cpu_seconds": 12,
                "timeout": 20, "args": {"workspace": str(workspace),
                                         "argv": ["python3", "-B", "-m", "unittest", "tests.test_recipes"]}}
               for index in range(16)]
    faults = [
        {"id": "retry", "op": "crash_once", "retries": 1},
        {"id": "timeout", "op": "sleep", "args": {"seconds": 5}, "timeout": 0.3},
        {"id": "cpu", "op": "cpu_bound", "cpu_seconds": 1, "timeout": 5},
        {"id": "memory", "op": "memory_probe", "memory_mib": 64, "args": {"mib": 96}},
    ]
    runs = []
    workflow = directory / "stress-workflow.json"
    for repeat in range(repetitions):
        for inject in (False, True) if repeat % 2 == 0 else (True, False):
            events = directory / f"stress-{repeat}-{int(inject)}.jsonl"
            tasks = faults + healthy if inject else healthy
            workflow.write_text(json.dumps({"tasks": tasks}), encoding="utf-8")
            code, out, err, timing = measure([
                sys.executable, "-B", "-m", "agentos", "run", str(workflow), "--workers", "4",
                "--policy", "fifo", "--memory-mib", "512", "--events", str(events), "--cgroup-root", cgroup,
            ])
            if code != int(inject):
                raise RuntimeError((out + err).decode(errors="replace"))
            states = json.loads(out)["states"]
            if any(states[task["id"]]["state"] != "SUCCEEDED" or states[task["id"]]["result"]["returncode"]
                   for task in healthy):
                raise RuntimeError("an independent repository test failed")
            if inject and (states["retry"]["attempts"] != 2 or not states["memory"]["result"]["allocation_denied"]
                           or any(states[key]["state"] != "FAILED" for key in ("timeout", "cpu"))):
                raise RuntimeError("stress injection did not hit the expected conditions")
            trace = rows(events)
            by_state = {(event.get("id"), event.get("state")): event["elapsed_ms"]
                        for event in trace if event["event"] == "state"}
            delays = [by_state[(task["id"], "SUCCEEDED")] - by_state[(task["id"], "READY")] for task in healthy]
            runs.append({"fault_injection": inject, "repeat": repeat + 1, **timing, "healthy_ms": delays,
                         "counts": dict(json.loads(out)["counts"])})
    return runs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=PROJECT / "ccfa-workfiles/checks/more-itertools-repair")
    parser.add_argument("--workspace-revision", help="Git revision recorded when exporting the workspace")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--repetitions", type=int, default=3)
    variant = parser.add_mutually_exclusive_group()
    variant.add_argument("--context-only", action="store_true")
    variant.add_argument("--stress-only", action="store_true")
    parser.add_argument("--baseline", nargs=2, metavar=("WORKSPACE", "WORKERS"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.baseline:
        workspace, workers = args.baseline
        print(json.dumps(asyncio.run(asyncio_baseline(workspace, int(workers)))))
        return
    cgroup = os.environ.get("AGENTOS_CGROUP_ROOT")
    if not args.out or not 1 <= args.repetitions <= 6:
        parser.error("requires --out and 1 to 6 repetitions")
    if not cgroup and not args.context_only:
        parser.error("repository and fault trials require a delegated cgroup via scripts/with-cgroup.sh")
    workspace = args.workspace.resolve(strict=True)
    upstream = args.workspace_revision
    if upstream is None:
        upstream = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=workspace, text=True).strip()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as scratch:
        if args.context_only:
            runs = measure_context(Path(scratch), workspace, args.repetitions)
        elif args.stress_only:
            runs = measure_stress(Path(scratch), workspace, args.repetitions, cgroup)
        else:
            runs = run_matrix(Path(scratch), workspace, args.repetitions, cgroup)
            faults = measure_faults(Path(scratch), cgroup)
    result = {"kernel": platform.release(), "python": platform.python_version(),
              "upstream": upstream,
              "runs": runs}
    if args.context_only:
        result["summary"] = {case: {field: median(run[field] for run in runs if run["layout"] == case)
                                    for field in ("wall_ms", "peak_pss_kib", "peak_rss_kib", "stored_payload_bytes")}
                             for case in ("independent", "shared", "compressed")}
    elif args.stress_only:
        result["summary"] = {}
        for condition, injected in (("control", False), ("faulted", True)):
            items = [run for run in runs if run["fault_injection"] == injected]
            delays = [delay for run in items for delay in run["healthy_ms"]]
            result["summary"][condition] = {"wall_ms": median(run["wall_ms"] for run in items),
                                            "healthy_p50_ms": median(delays),
                                            "healthy_p99_ms": nearest_rank(delays, 0.99)}
    else:
        result.update(summary=summarize(runs), faults=faults)
    args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result["summary"], indent=2))


if __name__ == "__main__":
    main()
