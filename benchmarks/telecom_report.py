"""Validate every offered Telecom task and export an offline comparison and CSV."""
import argparse
import csv
import json
import math
from pathlib import Path
import statistics

from .retail_data import percentile
from .telecom_fetch import COMMIT


def read(path):
    return json.loads(path.read_bytes())


def summarize(path, manifest, config, name):
    slots, memory = map(int, config.split("x"))
    resources = read(path / "resources.json")
    limits = {"memory.max": str(memory * 2**20), "memory.swap.max": "0", "memory.oom.group": "1",
              "cpu.max": "200000 100000", "pids.max": "256"}
    if (resources["limits"] != limits or resources["engine"] != name or resources["slots"] != slots
            or resources["memory"] != memory or resources["concurrency"] != manifest["concurrency"]):
        raise ValueError(f"resource mismatch: {path}")
    ids = read(path / "ids.json")
    if ids != manifest["ids"] or not ids or len(set(ids)) != len(ids):
        raise ValueError(f"input mismatch: {path}")
    expected = {task["id"]: task["expected"] for task in manifest["tasks"]}
    ready = read(path / "ready.json") if (path / "ready.json").exists() else None
    done = read(path / "done.json") if (path / "done.json").exists() else None
    log = path / "rows.jsonl"
    rows = [json.loads(line) for line in log.read_bytes().splitlines()] if log.exists() else []
    result_ids = [r["id"] for r in rows]
    if len(set(result_ids)) != len(result_ids) or not set(result_ids).issubset(ids):
        raise ValueError(f"invalid task IDs: {path}")
    kills = resources["events"]["oom_kill"]
    if kills:
        status = "run_oom" if ready else "init_oom"
    elif resources["timeout"]:
        status = "timeout"
    elif resources["exit"] != 0 or not ready or not done or len(rows) != len(ids):
        raise ValueError(f"unexplained process failure or missing results: {path}")
    else:
        status = "ok"
    for row in rows:
        ref = expected[row["id"]]
        if (row["correct"] != (row.get("result") == ref) or not ref["checks"] or not all(ref["checks"])
                or row["turns"] != ref["step"] + 1 or row["ms"] < 0
                or not math.isclose(row["ms"], (row["end_s"]-row["start_s"])*1000, abs_tol=1e-5)):
            raise ValueError(f"inconsistent outcome: {path}, {row['id']}")
        if name.startswith("agentos") and row["correct"] and (
                row["messages_delivered"] != row["turns"] or row["peak_workers"] > slots
                or len(row["park_ms"]) != len(row["resume_ms"])):
            raise ValueError(f"missing handoff or invalid worker count: {path}")
    ordered = sorted(rows, key=lambda r: r["start_s"])
    if [r["id"] for r in ordered] != [i for i in ids if i in result_ids]:
        raise ValueError(f"unexpected case order: {path}")
    if any(sum(r["start_s"] <= t["start_s"] < r["end_s"] for r in rows) > manifest["concurrency"]
           for t in rows):
        raise ValueError(f"excess concurrency: {path}")
    valid = [r for r in rows if r["correct"]]
    times = [r["ms"] for r in valid]
    # Keep the same summation algorithm across Python 3.11 and 3.12+.
    switches = [math.fsum(r["park_ms"] + r["resume_ms"]) for r in valid if "park_ms" in r]
    full_stalls = next(line for line in resources["memory_pressure"].splitlines() if line.startswith("full "))
    summary = {
        "engine": name, "slots": slots, "mib": memory, "status": status, "offered": len(ids),
        "correct": len(times), "failed": len(rows)-len(times), "missing": len(ids)-len(rows),
        **{f"within_{seconds}s": sum(t <= seconds * 1000 for t in times) for seconds in (1, 2, 3, 5)},
        "p50_ms": percentile(times, .5), "p95_ms": percentile(times, .95), "p99_ms": percentile(times, .99),
        "throughput": len(times)/done["elapsed_s"] if done else None,
        "elapsed_s": done["elapsed_s"] if done else None, "init_s": ready["init_s"] if ready else None,
        "wall_s": resources["wall_s"], "cpu_s": resources["cpu"]["usage_usec"]/1e6,
        "mean_cores": resources["cpu"]["usage_usec"]/1e6/resources["wall_s"],
        "peak_mib": resources["peak_mib"], "oom_kills": kills,
        "oom_groups": resources["events"].get("oom_group_kill"),
        "memory_max_events": resources["events"]["max"],
        "full_stall_ms": int(full_stalls.split("total=")[1])/1000,
        "switches": sum(len(r["park_ms"]) for r in valid) if switches else None,
        "median_switch_ms_per_case": statistics.median(switches) if switches else None,
        "total_switch_ms": math.fsum(switches) if switches else None,
        "launches": sum(r["worker_launches"] for r in valid) if switches else None,
    }
    return summary, {r["id"]: round(r["ms"], 3) for r in valid}


def report(root):
    manifest = read(root / "manifest.json")
    if manifest["commit"] != COMMIT or len(manifest["tasks"]) != 50:
        raise ValueError("unexpected task revision")
    metrics, times = [], {}
    for setting in manifest["settings"]:
        times[setting] = {}
        for name in manifest["engines"]:
            row, times[setting][name] = summarize(root / setting / name, manifest, setting, name)
            metrics.append(row)
    return {"metrics": metrics, "times": times, "ids": manifest["ids"], "kernel": manifest["kernel"],
            "concurrency": manifest["concurrency"], "engines": manifest["engines"],
            "tasks": {t["id"]: t["task"] for t in manifest["tasks"]}}


def combine(roots):
    first = read(roots[0] / "manifest.json")
    combined = report(roots[0])
    for root in roots[1:]:
        manifest = read(root / "manifest.json")
        if any(manifest[key] != first[key] for key in first if key != "settings"):
            raise ValueError("only combine identical workloads, frameworks and machines")
        other = report(root)
        if combined["times"].keys() & other["times"].keys():
            raise ValueError("duplicate configuration")
        combined["metrics"].extend(other["metrics"])
        combined["times"].update(other["times"])
    return combined


def export(data, out):
    with out.with_suffix(".csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(data["metrics"][0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(data["metrics"])
    template = Path(__file__).with_name("telecom_template.html").read_text(encoding="utf-8")
    payload = json.dumps(data, allow_nan=False, separators=(",", ":")).replace("<", "\\u003c")
    out.with_suffix(".html").write_text(template.replace("/*DATA*/", payload), encoding="utf-8", newline="\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument("output", type=Path, help="base name for .csv and .html")
    parser.add_argument("--additional", nargs="+", type=Path, default=[])
    args = parser.parse_args()
    export(combine([args.results, *args.additional]), args.output)
