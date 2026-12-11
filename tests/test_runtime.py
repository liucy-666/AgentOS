import asyncio
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from agentos.context import ContextStore
from agentos.runtime import Journal, Runtime, load_workflow


PROJECT = Path(__file__).resolve().parents[1]


def run(tasks, context=(), **options):
    stream = io.StringIO()
    runtime = Runtime(Journal(stream), **{
        "workers": 3, "model_slots": 1, "memory_mib": 288,
        "compress": True, "policy": "fifo", **options,
    })
    summary = asyncio.run(runtime.run(tasks, context))
    return summary, [json.loads(line) for line in stream.getvalue().splitlines()]


class RuntimeAcceptance(unittest.TestCase):
    def test_repair_dag_with_retry_and_verified_result(self):
        tasks, context = load_workflow(PROJECT / "examples/unicode_repair.json")
        summary, events = run(tasks, context, policy="aware")
        states = summary["states"]
        self.assertEqual(summary["counts"], {"SUCCEEDED": 9})
        self.assertFalse(states["verify"]["result"]["passed"])
        self.assertEqual(states["verify-repair"]["result"]["cases"], 4)
        self.assertIn("+    return value.strip().casefold()", states["integrate"]["result"]["patch"])
        self.assertEqual(states["audit"]["attempts"], 2)
        exits = [e for e in events if e["event"] == "worker_exit" and e["id"] == "audit"]
        self.assertEqual([e["returncode"] for e in exits], [42, 0])
        for e in events:
            if e["event"] == "spawn" and e["parent"]:
                ready = next(row["seq"] for row in events if row["event"] == "state"
                             and row["id"] == e["id"] and row["state"] == "READY")
                for dep in e["deps"]:
                    end = next(row["seq"] for row in events if row["event"] == "state"
                               and row["id"] == dep and row["state"] == "SUCCEEDED")
                    self.assertLess(end, ready, e["id"])

    def test_failure_isolation_timeout_and_kernel_limits(self):
        tasks, context = load_workflow(PROJECT / "examples/failure_isolation.json")
        summary, events = run(tasks, context)
        states = summary["states"]
        self.assertEqual(summary["counts"], {"SUCCEEDED": 4, "FAILED": 3, "SKIPPED": 1})
        self.assertEqual(states["recoverable"]["attempts"], 2)
        self.assertIn("timed out", states["deadline"]["error"])
        self.assertIn("code -9", states["cpu-probe"]["error"])
        self.assertTrue(states["memory-probe"]["result"]["allocation_denied"])
        limits = {e["id"]: e["limits"] for e in events if e["event"] == "worker_limits"}
        self.assertEqual(limits["cpu-probe"]["cpu_seconds"], 1)
        self.assertEqual(limits["memory-probe"]["address_space_bytes"], 64 * 1024**2)
        starts = {e["id"] for e in events if e["event"] == "worker_start"}
        self.assertIn("independent", starts)
        self.assertNotIn("dependent-on-failure", starts)
        self.assertEqual(len([e for e in events if e["event"] == "worker_exit"]),
                         len([e for e in events if e["event"] == "worker_start"]))

    def test_context_sharing_compression_and_isolated_replacement(self):
        text = "shared repository context\n" * 4000
        tasks = [
            {"id": "original", "op": "read_context"},
            {"id": "fork", "op": "read_context", "append": ["private"]},
            {"id": "replace", "op": "read_context", "replace": {"0": "replacement"}},
        ]
        summary, _ = run(tasks, [text])
        uncompressed, _ = run(tasks, [text], compress=False)
        stats = summary["peak_context"]
        self.assertEqual(stats["block_references"], 4)
        self.assertEqual(stats["unique_blocks"], 3)
        self.assertEqual(stats["logical_bytes_with_independent_copies"],
                         2 * len(text) + len("private") + len("replacement"))
        self.assertEqual(stats["unique_logical_bytes"], len(text) + len("private") + len("replacement"))
        self.assertEqual(uncompressed["peak_context"]["stored_payload_bytes"], stats["unique_logical_bytes"])
        self.assertLess(stats["stored_payload_bytes"], stats["unique_logical_bytes"])
        states = summary["states"]
        self.assertEqual(states["original"]["result"]["sha256"][0], hashlib.sha256(text.encode()).hexdigest())
        self.assertEqual(states["original"]["result"]["sha256"][0], states["fork"]["result"]["sha256"][0])
        self.assertNotEqual(states["fork"]["result"]["sha256"][0], states["replace"]["result"]["sha256"][0])
        with ContextStore() as store:
            block = store.block(b"shared")
            with self.assertRaises(OSError) as failure:
                os.pwrite(block.fd, b"x", 0)
            self.assertEqual(failure.exception.errno, errno.EPERM)

    def test_admission_and_policy(self):
        tasks = [
            {"id": str(i), "op": "sleep", "resource": resource, "priority": i}
            for i, resource in enumerate(["model", "model", "tool"])
        ]
        for policy, expected in [("fifo", ["0", "2", "1"]), ("aware", ["2", "1", "0"])]:
            with patch("agentos.runtime.pressure", return_value={"memory": 0.0}):
                _, events = run(tasks, policy=policy, memory_mib=192)
            dispatch = [e for e in events if e["event"] == "dispatch"]
            self.assertEqual([e["id"] for e in dispatch], expected)
            self.assertTrue(all(e["model_slots_used"] == 1 or e["id"] == "2" for e in dispatch))
            self.assertTrue(all(e["reserved_mib"] <= 192 for e in dispatch))
        with patch("agentos.runtime.pressure", return_value={"memory": 30.0}):
            _, events = run(tasks, policy="aware", memory_mib=192)
        dispatch = [e for e in events if e["event"] == "dispatch"]
        self.assertTrue(all(e["active"] == 0 and e["pressure_avg10"]["memory"] == 30 for e in dispatch))

    def test_cycle_rejection_does_not_publish_partial_dynamic_batch(self):
        invalid = [{"id": "a", "op": "read_context", "deps": ["b"]},
                   {"id": "b", "op": "read_context", "deps": ["a"]}]
        with self.assertRaisesRegex(ValueError, "dependency cycle"):
            run(invalid)
        summary, _ = run([{"id": "parent", "op": "spawn", "args": {"children": invalid}}])
        self.assertEqual(summary["counts"], {"FAILED": 1})
        self.assertEqual(set(summary["states"]), {"parent"})
        self.assertIn("dependency cycle", summary["states"]["parent"]["error"])

    def test_large_boot_and_worker_reply_with_context_descriptors(self):
        text = "AgentOS 大载荷\n" * 10_000
        encoded = text.encode("utf-8")
        self.assertGreater(len(encoded), 64 * 1024)
        summary, events = run([{
            "id": "parent", "op": "spawn", "args": {"children": [
                {"id": "child", "op": "read_context", "append": [text]},
            ]},
        }], ["shared"])
        self.assertEqual(summary["counts"], {"SUCCEEDED": 2})
        self.assertEqual(summary["states"]["child"]["result"], {
            "sha256": [hashlib.sha256(chunk).hexdigest() for chunk in (b"shared", encoded)],
            "lengths": [len(b"shared"), len(encoded)],
        })
        self.assertEqual([event["id"] for event in events if event["event"] == "worker_limits"],
                         ["parent", "child"])

    def test_context_windows_share_storage_and_nest(self):
        value = "0123456789" * 100
        child = {"id": "nested", "op": "read_context", "context_windows": {"0": [1, 3]}}
        tasks = [{"id": "parent", "op": "spawn", "context_windows": {"0": [2, 7]},
                  "args": {"children": [child]}}]
        for compressed in (False, True):
            summary, _ = run(tasks, [value], compress=compressed)
            self.assertEqual(summary["counts"], {"SUCCEEDED": 2})
            self.assertEqual(summary["states"]["nested"]["result"]["sha256"], [hashlib.sha256(b"34").hexdigest()])
            self.assertEqual(summary["peak_context"]["unique_blocks"], 1)

    @unittest.skipUnless(os.getenv("AGENTOS_TEST_CGROUP"), "requires an already delegated cgroup v2 subtree")
    def test_real_cgroup_limits_and_cleanup(self):
        root = Path(os.environ["AGENTOS_TEST_CGROUP"])
        existing = {path.name for path in root.glob("agentos-*")}
        summary, events = run([{"id": "quota", "op": "cpu_bound", "cpu_percent": 25,
                               "cpu_seconds": 1, "memory_mib": 64, "timeout": 15}],
                              cgroup_root=root)
        self.assertEqual(summary["counts"], {"FAILED": 1})
        self.assertIn("code -9", summary["states"]["quota"]["error"])
        live = next(e for e in events if e["event"] == "worker_limits")
        self.assertIn(str(live["pid"]), live["cgroup"]["cgroup.procs"].split())
        evidence = next(e["cgroup"] for e in events if e["event"] == "worker_exit")
        self.assertEqual(evidence["cpu.max"], "25000 100000")
        self.assertEqual(evidence["memory.max"], str(64 * 1024**2))
        cpu_stats = dict(line.split() for line in evidence["cpu.stat"].splitlines())
        self.assertGreater(int(cpu_stats["nr_throttled"]), 0)
        self.assertEqual({path.name for path in root.glob("agentos-*")}, existing)


if __name__ == "__main__":
    unittest.main()
