"""Run matched, offline τ-bench historical tool traces under a shared resource policy."""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import time

from .retail_data import ENGINES, SOURCES, cases, ensure_sources, percentile, workspace
from .retail_engines import engine


def dump(path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf8")


def counters(path):
    return {key: int(value) for key, value in (line.split() for line in path.read_text().splitlines())}


def limit_scope(memory):
    scope = Path(os.environ["AGENTOS_CGROUP_ROOT"])
    if not scope.name.endswith(".scope") or not (scope / "launcher").samefile(
            "/sys/fs/cgroup" + Path("/proc/self/cgroup").read_text().strip().split("::")[1]):
        raise ValueError("a private scope from scripts/with-cgroup.sh is required")
    limits = {"memory.max": str(memory * 1024 ** 2), "memory.swap.max": "0",
              "cpu.max": "200000 100000", "pids.max": "256"}
    for name, value in limits.items():
        (scope / name).write_text(value)
        if (scope / name).read_text().strip() != value:
            raise RuntimeError(f"{name} limit mismatch")
    return scope, limits


async def run_cell(args):
    scope, limits = limit_scope(args.memory)
    work = list(cases(args.cache, args.trial))[:args.limit]
    slot = asyncio.Semaphore(args.slots)
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        workspace(args.cache, root)
        init = time.perf_counter()
        async with engine(args.cell, root, args.cache, scope, args.slots) as submit:
            ready = time.perf_counter()
            cpu_before = counters(scope / "cpu.stat")

            async def run(case):
                async with slot:
                    start = time.perf_counter()
                    row = {"id": case["audit"]["task_id"], "calls": len(case["replay"]["actions"])}
                    try:
                        value = await asyncio.wait_for(submit(case), timeout=30)
                        if (value["task_id"] != row["id"] or value["calls"] != row["calls"]
                                or len(value["observations"]) != row["calls"]):
                            raise ValueError("incorrect or incomplete result")
                        row.update(digest=hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest(),
                                   state_match=value["state_match"], observation_matches=value["observation_matches"])
                    except Exception as error:
                        row["error"] = f"{type(error).__name__}: {str(error)[:400]}"
                    end = time.perf_counter()
                    row.update(start_ms=(start-ready)*1000, end_ms=(end-ready)*1000, latency_ms=(end-start)*1000)
                    rows.append(row)
                    with args.out.with_suffix(".jsonl").open("a") as log:
                        print(json.dumps(row), file=log)

            await asyncio.gather(*(run(case) for case in work))
            elapsed = time.perf_counter() - ready
            cpu_after = counters(scope / "cpu.stat")
    valid = [row for row in rows if "digest" in row]
    latencies = [row["latency_ms"] for row in valid]
    dump(args.out, {
        "engine": args.cell, "slots": args.slots, "trial": args.trial, "offered": len(work),
        "delivered": len(valid), "init_ms": (ready-init)*1000, "elapsed_s": elapsed,
        "throughput": len(valid)/elapsed, "p50_ms": percentile(latencies, .5), "p95_ms": percentile(latencies, .95),
        "p99_ms": percentile(latencies, .99), "calls": sum(row["calls"] for row in valid),
        "observation_matches": sum(row["observation_matches"] for row in valid),
        "state_matches": sum(row["state_match"] for row in valid),
        "memory_peak_mib": (int((scope / "memory.peak").read_text()) / 1024 ** 2
                            if (scope / "memory.peak").exists() else None),
        "memory_events": counters(scope / "memory.events"), "limits": limits,
        "cpu_delta": {key: value-cpu_before[key] for key, value in cpu_after.items()},
        "sched_other": os.sched_getscheduler(0) == os.SCHED_OTHER,
        "kernel": platform.release(), "python": platform.python_version(),
        "rows": sorted(rows, key=lambda item: item["id"]),
    })
    return int(len(work) != len(valid))


def summarize(out):
    manifest = json.loads((out / "manifest.json").read_bytes())
    entries, reference = [], {}
    failed = False
    for key in sorted(manifest["cells"], key=lambda name: name != "linux"):
        path = out / (key + ".json")
        if not path.exists():
            failed = True
            entries.append({"cell": key, "error": "missing cell"})
            continue
        result = json.loads(path.read_bytes())
        rows = result.pop("rows")
        mismatches = []
        for row in rows:
            ref = (result["trial"], row["id"])
            if result["engine"] == "linux" and row.get("digest"):
                reference[ref] = row["digest"]
            if not row.get("digest") or row["digest"] != reference.get(ref):
                mismatches.append(row["id"])
        failed |= bool(mismatches) or len(rows) != manifest["limit"] or result["offered"] != manifest["limit"]
        result["mismatch_or_missing"] = mismatches
        entries.append(result)
    dump(out / "summary.json", entries)
    for item in entries:
        print({k: v for k, v in item.items() if k in (
            "engine", "slots", "trial", "delivered", "throughput", "p95_ms", "memory_peak_mib", "error")})
    return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--memory", type=int, default=768)
    parser.add_argument("--slots", type=int, default=2, choices=(1, 2, 4))
    parser.add_argument("--limit", type=int, default=115)
    parser.add_argument("--trial", type=int, default=0, choices=range(4))
    parser.add_argument("--cell", choices=ENGINES, help=argparse.SUPPRESS)
    parser.add_argument("--engines", nargs="+", choices=ENGINES, default=list(ENGINES))
    args = parser.parse_args()
    args.cache, args.out = args.cache.resolve(), args.out.resolve()
    if not 1 <= args.limit <= 115 or args.memory < 192:
        parser.error("limit must be in 1..115, memory >= 192 MiB")
    if args.cell:
        return asyncio.run(run_cell(args))
    if "linux" not in args.engines or len(set(args.engines)) != len(args.engines):
        parser.error("include linux for paired validation and run each engine once")
    ensure_sources(args.cache)
    args.out.mkdir(parents=True)
    dump(args.out / "manifest.json", {"sources": SOURCES, "cells": args.engines, "limit": args.limit,
                                     "slots": args.slots, "memory": args.memory, "trial": args.trial})
    env = dict(os.environ, CREWAI_DISABLE_TELEMETRY="true", OTEL_SDK_DISABLED="true", DO_NOT_TRACK="1",
               CREWAI_TRACING_ENABLED="false", LANGSMITH_TRACING="false", OPENBLAS_NUM_THREADS="1",
               PYTHONDONTWRITEBYTECODE="1", PYTHONHASHSEED="0")
    project = Path(__file__).resolve().parents[1]
    env["PYTHONPATH"] = str(project)
    # Keep framework configuration and any local caches away from the user's profile.
    env["HOME"] = str(args.out)
    for name in list(env):
        if name.startswith(("AGENTOS_", "XDG_", "OPENAI_", "ANTHROPIC_")) or name.endswith(("_TOKEN", "_API_KEY")):
            env.pop(name)
    failed = False
    for name in args.engines:
        print(f"Running {name}", flush=True)
        with (args.out / (name + ".log")).open("x") as stream:
            command = ["bash", str(project / "scripts/with-cgroup.sh"), "timeout", "-k", "5", "420",
                       sys.executable, "-B", "-m", "benchmarks.retail", "--cell", name, "--cache", str(args.cache),
                       "--out", str(args.out / (name + ".json")), "--slots", str(args.slots),
                       "--limit", str(args.limit), "--trial", str(args.trial), "--memory", str(args.memory)]
            cell = subprocess.run(command, env=env, cwd=args.out, stdout=stream, stderr=subprocess.STDOUT)
            failed |= cell.returncode != 0
    return summarize(args.out) or int(failed)


if __name__ == "__main__":
    sys.exit(main())
