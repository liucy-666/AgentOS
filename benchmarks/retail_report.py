"""Validate paired inputs and build the self-contained, offline experiment page."""
import argparse
import json
from pathlib import Path
import statistics

from .retail_data import ENGINES, percentile


def read(path):
    return json.loads(path.read_bytes())


def framework_data(base):
    results = []
    reference = None
    for slots in (1, 2):
        for name in ENGINES:
            cell = read(base / f"retail-{slots}" / f"{name}.json")
            rows = cell.pop("rows")
            if (cell["trial"] != 0 or cell["slots"] != slots or cell["engine"] != name or
                    [row["id"] for row in rows] != list(range(115)) or cell["delivered"] != 115):
                raise ValueError("expected the complete retail trial 0 for every engine")
            signature = [(r["id"], r["calls"], r["digest"]) for r in rows]
            if reference is None:
                reference = (signature, cell["limits"])
            if reference != (signature, cell["limits"]):
                raise ValueError(f"unmatched result or budgets: {name}")
            data = {k: cell[k] for k in ("slots", "engine", "throughput", "p95_ms", "p99_ms", "memory_peak_mib")}
            data["latencies"] = [round(r["latency_ms"], 1) for r in rows]
            if cell["p95_ms"] != percentile([r["latency_ms"] for r in rows], .95):
                raise ValueError(f"incorrect P95: {name}")
            results.append(data)
    return {"runs": results, "calls": [x[1] for x in reference[0]],
            "matches": cell["state_matches"], "observations": cell["observation_matches"],
            "states": [r["state_match"] for r in rows]}


def peer_data(path):
    raw = [json.loads(line) for line in (path / "rows.jsonl").read_text().splitlines()]
    cells = read(path / "comparison.json")["summary"]
    reference = {row["id"]: row["digest"] for row in read(path / "linux.json")["rows"]}
    if len(cells) != 6 or len(raw) != 690 or len(reference) != 115:
        raise ValueError("expected 6 × 115 peer results and 115 reference results")
    for cell in cells:
        rows = sorted((r for r in raw if r["workers"] == cell["workers"] and r["mode"] == cell["policy"]),
                      key=lambda r: r["id"])
        if [r["id"] for r in rows] != list(range(115)):
            raise ValueError("peer task IDs do not match")
        for r in rows:
            expected = r.get("digest") == reference[r["id"]] and r["messages_delivered"] == 2
            if r["correct"] != expected or r["peak_workers"] > cell["workers"]:
                raise ValueError("invalid completion or budget")
        ok = [r["ms"] for r in rows if r["correct"]]
        cost = [sum(r["park_ms"] + r["resume_ms"]) for r in rows]
        if (len(ok) != cell["delivered"] or percentile(ok, .95) != cell["p95_ms"]
                or statistics.median(cost) != cell["median_switch_ms"]):
            raise ValueError("peer summary disagrees with raw events")
        cell["timings"] = [[round(r["ms"], 1), r["worker_launches"], bool(r["correct"])] for r in rows]
    return cells


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("data", type=Path, help="root with retail-1/, retail-2/, openeuler/ and cfs/v2/")
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    data = framework_data(args.data)
    data["peer"] = peer_data(args.data / "openeuler")
    data["cfs"] = []
    legacy = []
    for name in ("linux", "agentos"):
        cell = read(args.data / "cfs/v2" / f"{name}.json")
        if not cell["sched_other"] or cell["kernel"] != "5.15.0-208-generic" or cell["delivered"] != 115:
            raise ValueError("invalid legacy kernel control")
        data["cfs"].append([cell["throughput"], cell["p95_ms"]])
        legacy.append((cell["limits"], [(r["id"], r["digest"]) for r in cell["rows"]]))
    if legacy[0] != legacy[1]:
        raise ValueError("unmatched CFS reference")
    template = Path(__file__).with_name("retail_template.html").read_text(encoding="utf8")
    embedded = json.dumps(data, separators=(",", ":"), allow_nan=False).replace("<", "\\u003c")
    args.out.write_text(template.replace("/*RESULTS*/", embedded), encoding="utf8")


if __name__ == "__main__":
    main()
