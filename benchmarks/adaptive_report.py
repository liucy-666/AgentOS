"""Pair a frozen Telecom experiment and an adaptive run with the same inputs."""
import argparse
import json
from pathlib import Path

from .telecom_report import export, read, report


ADAPTIVE = "agentos-adaptive"


def validate_pair(old, new):
    if (new["engines"] != [ADAPTIVE] or "agentos" not in old["engines"]
            or ADAPTIVE in old["engines"] or len(old["engines"]) != len(set(old["engines"]))):
        raise ValueError("expected the frozen baselines and a single adaptive engine")
    if {**old, "engines": new["engines"]} != new or sorted(new["ids"]) != list(range(50)):
        raise ValueError("task order, revision, reference results, settings or host differ")


def scheduling_stats(path, slots):
    admissions = []
    inline = 0
    if path.exists():
        for line in path.read_bytes().splitlines():
            row = json.loads(line)
            if not row["correct"]:
                continue
            events = row["admissions"]
            if (not events or len(events) != row["worker_launches"]
                    or not 0 <= row["inline_receives"] <= len(row["resume_ms"])
                    or any(not 0 <= e["local_active"] <= e["active"] < e["limit"] <= slots
                           or e["contenders"] < 1 or e["waited_ms"] < 0 for e in events)):
                raise ValueError(f"invalid adaptive admission trace: {path}, {row['id']}")
            admissions.extend(events)
            inline += row["inline_receives"]
    return {"inline_receives": inline, "aged_grants": sum(e["aged"] for e in admissions),
            "handoffs": sum(e["continuation"] for e in admissions),
            "single_grants": sum(e["limit"] == 1 for e in admissions),
            "peak_active": max((e["active"] + 1 for e in admissions), default=None)}


def compare(baseline, adaptive, restart=None):
    validate_pair(read(baseline / "manifest.json"), read(adaptive / "manifest.json"))
    old, new = report(baseline), report(adaptive)
    for row in new["metrics"]:
        setting = f"{row['slots']}x{row['mib']}"
        row.update(scheduling_stats(adaptive / setting / ADAPTIVE / "rows.jsonl", row["slots"]))
        new["times"][setting].update(old["times"][setting])
    new["metrics"].extend(old["metrics"])
    new["engines"].extend(old["engines"])
    if restart:
        # Never fill in an unmeasured ablation cell. Export this subset separately.
        manifest = read(restart / "manifest.json")
        mode = ADAPTIVE + "-restart"
        settings = manifest["settings"]
        expected = read(adaptive / "manifest.json")
        if (not settings or not set(settings) <= new["times"].keys() or
                manifest != {**expected, "engines": [mode], "settings": settings}):
            raise ValueError("ablation manifest differs")
        partial = report(restart)
        new["engines"] = [ADAPTIVE, mode, "agentos"]
        new["times"] = {k: {ADAPTIVE: new["times"][k][ADAPTIVE], **partial["times"][k],
                            "agentos": new["times"][k]["agentos"]} for k in settings}
        for row in partial["metrics"]:
            setting = f"{row['slots']}x{row['mib']}"
            row.update(scheduling_stats(restart / setting / mode / "rows.jsonl", row["slots"]))
            if row["inline_receives"]:
                raise ValueError("final receive unexpectedly bypassed the Worker")
        new["metrics"] = [row for row in new["metrics"] + partial["metrics"]
                          if row["engine"] in new["engines"] and f"{row['slots']}x{row['mib']}" in settings]
    return new


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("adaptive", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--restart", type=Path)
    args = parser.parse_args()
    export(compare(args.baseline, args.adaptive, args.restart), args.output)
