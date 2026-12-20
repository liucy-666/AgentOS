import asyncio
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from agentos.adaptive import MIB, memory_window
from agentos.runtime import Capacity, Journal, Runtime, Task


class Log(Journal):
    def __init__(self):
        super().__init__()
        self.events = []

    def emit(self, *args, **kwargs):
        event = super().emit(*args, **kwargs)
        self.events.append(event)
        return event


def runtime(capacity):
    return Runtime(Log(), workers=capacity.workers, memory_mib=capacity.memory_mib,
                   model_slots=capacity.model_slots, policy="adaptive", compress=True, capacity=capacity)


def peer(name, steps, **kwargs):
    return {"id": name, "op": "peer_exchange", "args": {"steps": steps}, **kwargs}


CHANNEL = [{"name": "review", "members": ["reader", "writer"]}]
READ = {"action": "recv", "channel": "review", "from": "writer", "timeout": 2,
        "expect": {"sender": "writer", "value": "hello"}}
WRITE = {"action": "send", "channel": "review", "to": "reader", "value": "hello"}


class AdaptiveChecks(unittest.TestCase):
    def test_parent_memory_high_pressure_hysteresis_and_peak_learning(self):
        cap = Capacity(4, 768, 1)
        flow = runtime(cap)
        scheduler = flow.scheduler
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            child = parent / "delegated"
            child.mkdir()
            for path in (child, parent):
                (path / "memory.current").write_text(str(20*MIB))
                (path / "memory.max").write_text(str(512*MIB))
                (path / "memory.high").write_text("max")
                (path / "memory.events").write_text("high 0\nmax 0\noom 0\n")
            flow.cgroups.root = child
            spec = Task("t", "sandbox", memory_mib=192)
            self.assertEqual(scheduler.budget(flow, spec, {}, 1), 4)
            (parent / "memory.high").write_text(str(100*MIB))
            self.assertEqual(memory_window(child)[:2], (80*MIB, 100*MIB))
            self.assertEqual(scheduler.budget(flow, spec, {}, 2), 1)
            (parent / "memory.high").write_text("max")
            self.assertEqual(scheduler.budget(flow, spec, {}, 2.1), 1)
            self.assertEqual(scheduler.budget(flow, spec, {}, 2.3), 2)
            self.assertEqual(scheduler.budget(flow, spec, {}, 2.6), 3)
            self.assertEqual(scheduler.budget(flow, spec, {"memory": 20}, 3), 1)
            self.assertEqual(scheduler.budget(flow, spec, {}, 3.4), 2)
            (child / "memory.events").write_text("high 1\n")
            self.assertEqual(scheduler.budget(flow, spec, {}, 4), 1)
            self.assertEqual(scheduler.budget(flow, spec, {}, 4.4), 2)
            (child / "memory.peak").write_text(str(80*MIB))
            scheduler.record(spec, child)
            self.assertEqual(scheduler.estimate(spec), 100*MIB)
            self.assertEqual(scheduler.estimate(Task("x", "sleep")), 32*MIB)

    def test_aged_flow_beats_new_handoff_then_handoff_beats_new_work(self):
        cap = Capacity(1, 192, 1)
        old, peer_flow = runtime(cap), runtime(cap)
        sched = cap.adaptive
        for flow in (old, peer_flow):
            flow.register([{"id": "a", "op": "sleep"}])
            flow.wake()
            sched.join(flow)
        peer_flow.agents["a"].peer_progress = {"step": 0}
        self.assertFalse(sched.grant(old, old.agents["a"], {}))
        self.assertTrue(old in sched.clients and peer_flow.changed.is_set())
        old.agents["a"].ready_at = time.monotonic()-3
        self.assertTrue(sched.grant(old, old.agents["a"], {}))
        self.assertTrue(old.journal.events[-1]["aged"])

    def test_final_receive_validates_expect_and_can_skip_launch(self):
        for value, status in (("hello", "SUCCEEDED"), ("wrong", "FAILED")):
            flow = runtime(Capacity(1, 192, 1))
            result = asyncio.run(flow.run([peer("reader", [READ]), peer("writer", [dict(WRITE, value=value)])],
                                          channels=CHANNEL))
            reader = result["states"]["reader"]
            self.assertEqual(reader["state"], status)
            self.assertEqual(flow.mailboxes.pending, 0)
            self.assertEqual(sum(e["event"] == "worker_start" for e in flow.journal.events), 2)
            if status == "SUCCEEDED":
                self.assertEqual(reader["result"]["received"], [READ["expect"]])
                self.assertTrue(any(e.get("inline") for e in flow.journal.events))
            else:
                self.assertIn("unexpected message", reader["error"])

    def test_waiter_yields_to_dependency_of_pending_sender(self):
        flow = runtime(Capacity(1, 192, 1))
        tasks = [peer("reader", [READ], priority=10),
                 {"id": "unrelated", "op": "read_context", "priority": 5},
                 peer("writer", [WRITE], deps=["prepare"]),
                 {"id": "prepare", "op": "read_context"}]
        result = asyncio.run(flow.run(tasks, channels=CHANNEL))
        self.assertEqual(result["counts"], {"SUCCEEDED": 4})
        self.assertEqual([e["id"] for e in flow.journal.events if e["event"] == "dispatch"],
                         ["reader", "prepare", "writer", "unrelated"])

    def test_multi_party_receive_under_one_slot_and_durable_cursor(self):
        flow = runtime(Capacity(1, 192, 1))
        channel = [{"name": "review", "members": ["reader", "writer", "other"]}]
        task = [peer("reader", [{**READ, "from": None}, {**READ, "from": "other",
                                "expect": {"sender": "other", "value": "world"}}]),
                peer("writer", [WRITE]), peer("other", [dict(WRITE, value="world")], retries=1)]
        snapshots = []
        flow.checkpoint = lambda rows: snapshots.append(json.loads(json.dumps(rows)))
        result = asyncio.run(flow.run(task, channels=channel))
        self.assertEqual(result["counts"], {"SUCCEEDED": 3})
        parked = next(snapshot for snapshot in snapshots if snapshot[0]["state"] == "WAITING_MESSAGE"
                      and len(snapshot[0]["ipc"]["cursor"]["received"]) == 1)
        restored = runtime(Capacity(1, 192, 1))
        restored.checkpoint = lambda rows: None
        result = asyncio.run(restored.run(task, snapshot=parked, channels=channel))
        self.assertEqual(result["counts"], {"SUCCEEDED": 3})
        self.assertEqual([m["value"] for m in result["states"]["reader"]["result"]["received"]],
                         ["hello", "world"])

    def test_shared_waiters_wake_on_cancel_and_release_all_capacity(self):
        async def check():
            cap = Capacity(1, 192, 1)
            slow, next_flow = runtime(cap), runtime(cap)
            busy = asyncio.create_task(slow.run([{"id": "hold", "op": "sleep", "args": {"seconds": 4}}]))
            while not cap.active:
                await asyncio.sleep(.002)
            queued = asyncio.create_task(next_flow.run([{"id": "good", "op": "read_context"}]))
            await asyncio.sleep(.04)
            busy.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await busy
            result = await asyncio.wait_for(queued, 3)
            self.assertEqual(result["counts"], {"SUCCEEDED": 1})
            self.assertFalse(cap.active)
            self.assertFalse(cap.adaptive.clients)

        asyncio.run(asyncio.wait_for(check(), 5))

    def test_live_pressure_downshift_preserves_budgets_and_makes_progress(self):
        flow = runtime(Capacity(2, 192, 1))
        with patch("agentos.runtime.pressure", return_value={"memory": 90.0}):
            result = asyncio.run(flow.run([{"id": str(i), "op": "sleep"} for i in range(4)]))
        self.assertEqual(result["counts"], {"SUCCEEDED": 4})
        events = [r for r in flow.journal.events if r["event"] == "admission"]
        self.assertEqual(len(events), 4)
        self.assertTrue(all(r["limit"] == 1 and r["active"] == 0 for r in events))
