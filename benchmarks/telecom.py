"""Matched Telecom experiments. OOM accounting stays outside each limited group."""
import argparse
import asyncio
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import random
import subprocess
import sys
import time

from .retail import counters, dump
from .retail_data import ENGINES, SOURCES
from .telecom_fetch import COMMIT


PROJECT = Path(__file__).resolve().parents[1]
SETTINGS = ("2x512", "1x512", "2x256", "1x256", "2x128", "1x128")


async def execute(args):
    from .telecom_engines import engine

    scope = Path(os.environ["AGENTOS_CGROUP_ROOT"])
    jobs = json.loads((args.prepared / "cases.json").read_bytes())
    ids = json.loads((args.out / "ids.json").read_bytes())
    gate = asyncio.Semaphore(args.concurrency)
    started = time.perf_counter()
    async with engine(args.cell, args.prepared / "workspace", args.cache, scope, args.slots) as submit:
        ready = time.perf_counter()
        dump(args.out / "ready.json", {"init_s": ready-started, "initial_bytes": int(
            (scope / "memory.current").read_text())})
        with (args.out / "rows.jsonl").open("x") as stream:
            async def run(index):
                async with gate:
                    case = jobs[index]
                    begin = time.perf_counter()
                    row = {"id": index, "turns": len(case["segments"]), "start_s": begin-ready}
                    try:
                        result, stats = await asyncio.wait_for(submit(case), 30)
                        row.update(result=result, correct=result == case["expected"], **stats)
                    except Exception as error:
                        row.update(error=f"{type(error).__name__}: {str(error)[:500]}", correct=False)
                    end = time.perf_counter()
                    row.update(ms=(end-begin)*1000, end_s=end-ready)
                    print(json.dumps(row), file=stream, flush=True)

            await asyncio.gather(*(run(index) for index in ids))
        dump(args.out / "done.json", {"elapsed_s": time.perf_counter()-ready})


def observe(args):
    root = Path(os.environ["AGENTOS_CGROUP_ROOT"])
    here = Path("/sys/fs/cgroup" + Path("/proc/self/cgroup").read_text().strip().split("::")[1])
    if not root.name.endswith(".scope") or not (root / "launcher").samefile(here):
        raise ValueError("use scripts/with-cgroup.sh for a private scope")
    scope = root / "experiment"
    scope.mkdir()
    (scope / "cgroup.subtree_control").write_text("+cpu +memory +pids")
    launcher = scope / "launcher"
    launcher.mkdir()
    limits = {"memory.max": str(args.memory * 1024 ** 2), "memory.swap.max": "0",
              "memory.oom.group": "1", "cpu.max": "200000 100000", "pids.max": "256"}
    for name, value in limits.items():
        (scope / name).write_text(value)
        if (scope / name).read_text().strip() != value:
            raise RuntimeError(f"{name} mismatch")

    def join():
        (launcher / "cgroup.procs").write_text(str(os.getpid()))

    command = [sys.executable, "-B", "-m", "benchmarks.telecom", *sys.argv[1:], "--inside"]
    env = dict(os.environ, AGENTOS_CGROUP_ROOT=str(scope))
    start = time.monotonic()
    proc = subprocess.Popen(command, preexec_fn=join, env=env)
    timed_out = False
    try:
        proc.wait(timeout=180)
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        (scope / "cgroup.kill").write_text("1")
        proc.wait()
    report = {"engine": args.cell, "slots": args.slots, "memory": args.memory, "limits": limits,
              "concurrency": args.concurrency, "wall_s": time.monotonic()-start, "exit": proc.returncode,
              "timeout": timed_out, "events": counters(scope / "memory.events"),
              "cpu": counters(scope / "cpu.stat"), "peak_mib": int((scope / "memory.peak").read_text())/2**20,
              "memory_pressure": (scope / "memory.pressure").read_text()}
    dump(args.out / "resources.json", report)


def matrix(args):
    args.out.mkdir(parents=True)
    jobs = json.loads((args.prepared / "cases.json").read_bytes())
    ids = list(range(len(jobs)))
    random.Random(args.seed).shuffle(ids)
    ids = ids[:args.limit]
    tasks = [{k: j[k] for k in ("id", "task", "expected")} for j in jobs]
    dump(args.out / "manifest.json", {"commit": COMMIT, "aios": SOURCES["AIOS"], "seed": args.seed,
         "ids": ids, "tasks": tasks, "concurrency": args.concurrency, "settings": args.settings,
         "engines": args.engines, "kernel": platform.release(), "python": platform.python_version(),
         "versions": {n: importlib.metadata.version(n) for n in ("crewai", "autogen-core", "langgraph")}})
    env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL", "SYSTEMD_LOG_LEVEL") if key in os.environ}
    env.update(PYTHONPATH=str(PROJECT), CREWAI_DISABLE_TELEMETRY="true", OTEL_SDK_DISABLED="true",
               DO_NOT_TRACK="1", CREWAI_TRACING_ENABLED="false", LANGSMITH_TRACING="false",
               OPENBLAS_NUM_THREADS="1", PYTHONDONTWRITEBYTECODE="1", PYTHONHASHSEED="0")
    for i, config in enumerate(args.settings):
        slots, memory = config.split("x")
        offset = (i * 3) % len(args.engines)
        order = args.engines[offset:] + args.engines[:offset]
        for name in order:
            path = args.out / config / name
            path.mkdir(parents=True)
            dump(path / "ids.json", ids)
            print(f"{config} {name}", flush=True)
            command = ["bash", str(PROJECT / "scripts/with-cgroup.sh"), sys.executable, "-B", "-m",
                       "benchmarks.telecom", "--prepared", str(args.prepared), "--cache", str(args.cache),
                       "--out", str(path), "--cell", name, "--slots", slots, "--memory", memory,
                       "--concurrency", str(args.concurrency)]
            with (path / "engine.log").open("x") as log:
                subprocess.run(command, env=dict(env, HOME=str(path)), cwd=path,
                               stdout=log, stderr=subprocess.STDOUT, check=True)
            res = json.loads((path / "resources.json").read_bytes())
            log = path / "rows.jsonl"
            rows = [json.loads(r) for r in log.read_text().splitlines()] if log.exists() else []
            success = sum(row["correct"] for row in rows)
            print(f"  {success}/{len(ids)} correct, {res['wall_s']:.2f}s, {res['peak_mib']:.1f} MiB,"
                  f" OOM kills {res['events']['oom_kill']}", flush=True)
            if not res["events"]["oom_kill"] and (res["exit"] != 0 or success < len(ids)):
                print(f"Review {path}/engine.log and rows.jsonl", flush=True)


def main():
    from .telecom_engines import EXPERIMENTS

    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("prepared", "out", "cache"):
        parser.add_argument("--" + name, type=lambda s: Path(s).resolve(), required=True)
    parser.add_argument("--limit", type=int, default=50, choices=range(1, 51))
    parser.add_argument("--concurrency", type=int, default=4, choices=(1, 2, 4, 8, 16, 32))
    parser.add_argument("--seed", type=int, default=2026)
    parser.add_argument("--engines", nargs="+", choices=(*ENGINES, *EXPERIMENTS), default=list(ENGINES))
    parser.add_argument("--settings", nargs="+", default=list(SETTINGS))
    parser.add_argument("--cell", choices=(*ENGINES, *EXPERIMENTS), help=argparse.SUPPRESS)
    parser.add_argument("--slots", type=int, choices=(1, 2, 4, 8), help=argparse.SUPPRESS)
    parser.add_argument("--memory", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--inside", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.inside:
        asyncio.run(execute(args))
    elif args.cell:
        observe(args)
    else:
        for config in args.settings:
            if config not in {f"{s}x{m}" for s in (1, 2, 4, 8) for m in (96, 128, 192, 256, 512, 1024)}:
                parser.error("use a slot count x memory MiB such as 2x512")
        matrix(args)


if __name__ == "__main__":
    main()
