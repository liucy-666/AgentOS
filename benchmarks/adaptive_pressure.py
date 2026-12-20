"""Change a private cgroup's memory.high during a single adaptive workflow."""
import asyncio
import json

from agentos.adaptive import MIB
from agentos.runtime import Runtime
from .retail import counters, limit_scope
from .retail_peer import Recorder


async def exercise():
    root, limits = limit_scope(512)
    high = root / "memory.high"
    changes = {0: 512, 4: 72, 10: 512}

    class Steps(Recorder):
        finished = 0

        def change(self):
            value = changes[self.finished]
            high.write_text(str(value * MIB))
            if int(high.read_text()) != value * MIB:
                raise RuntimeError("memory.high readback failed")
            self.emit("high", mib=value, finished=self.finished)

        def emit(self, event, **fields):
            row = super().emit(event, **fields)
            if event == "state" and fields["state"] == "SUCCEEDED":
                self.finished += 1
                if self.finished in changes:
                    self.change()
            return row

    log = Steps()
    runtime = Runtime(log, workers=2, memory_mib=384, model_slots=1,
                      cgroup_root=root, policy="adaptive", compress=True)
    tasks = [{"id": str(i), "op": "sleep", "args": {"seconds": .14}, "memory_mib": 192}
             for i in range(18)]
    log.change()
    result = await runtime.run(tasks)
    events = [r for r in log.rows if r["event"] in ("high", "admission")]
    phases = []
    for row in events:
        if row["event"] == "high":
            phases.append({"high_mib": row["mib"], "peak": 0, "admitted": 0})
        else:
            phase = phases[-1]
            phase["peak"] = max(phase["peak"], row["active"] + 1)
            phase["admitted"] += 1
    print(json.dumps({"limits": limits, "counts": result["counts"], "phases": phases,
                      "memory_events": counters(root / "memory.events"), "events": events}, indent=2))
    if result["counts"] != {"SUCCEEDED": len(tasks)} or [p["peak"] for p in phases] != [2, 1, 2]:
        raise SystemExit("did not observe the expected downshift and recovery")


if __name__ == "__main__":
    asyncio.run(exercise())
