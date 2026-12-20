import json
from pathlib import Path
import tempfile
import unittest

from benchmarks.telecom_data import make_case
from benchmarks.telecom_report import summarize
from benchmarks.adaptive_report import ADAPTIVE, scheduling_stats, validate_pair


class TelecomChecks(unittest.TestCase):
    def test_reference_order_and_both_diagnostic_reads(self):
        for roles in ("u", "a", "uuaau", "auau"):
            with self.subTest(roles=roles):
                actions = [{"name": f"tool_{i}", "arguments": {"i": i},
                            "requestor": "user" if ch == "u" else "assistant"}
                           for i, ch in enumerate(roles)]
                task = {
                    "id": "case",
                    "initial_state": {"initialization_actions": [
                        {"func_name": "set_user_info", "arguments": {"phone_number": "123"}}]},
                    "evaluation_criteria": {"actions": actions, "env_assertions": [{"assert_value": True}]},
                }
                segments = make_case(4, task)["segments"]
                self.assertEqual(segments[0]["calls"][0][0], "check_status_bar")
                self.assertEqual(segments[1]["calls"][0], ["get_customer_by_phone", {"phone_number": "123"}])
                self.assertEqual([s["role"] for s in segments],
                                 [("user", "assistant")[i % 2] for i in range(len(segments))])
                self.assertEqual([(s["role"], name, args) for s in segments for name, args in s["calls"]
                                  if name.startswith("tool_")],
                                 [(a["requestor"], a["name"], a["arguments"]) for a in actions])
                self.assertEqual([i for i, s in enumerate(segments) if "checks" in s], [len(segments)-1])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.manifest = {"concurrency": 4, "ids": [1, 0], "tasks": [
            {"id": i, "expected": {"step": 1, "index": i, "checks": [True], "digest": str(i)}}
            for i in range(2)]}
        self.write("ids.json", self.manifest["ids"])
        self.resources = {
            "engine": "linux", "slots": 1, "memory": 128, "concurrency": 4,
            "limits": {"memory.max": str(128 * 2**20), "memory.swap.max": "0",
                       "cpu.max": "200000 100000", "memory.oom.group": "1", "pids.max": "256"},
            "timeout": False, "exit": 0, "events": {"oom_kill": 0, "max": 0},
            "wall_s": 6, "cpu": {"usage_usec": 7200000},
            "memory_pressure": "full avg10=0.00 total=0\n", "peak_mib": 75.0,
        }

    def write(self, file, data):
        (self.root / file).write_text(json.dumps(data))

    def record(self):
        self.write("ready.json", {"init_s": 1})
        self.write("done.json", {"elapsed_s": 5})
        rows = [{"id": i, "ms": ms, "start_s": start, "end_s": start+ms/1000, "turns": 2,
                 "correct": True, "result": self.manifest["tasks"][i]["expected"]}
                for i, ms, start in [(1, 3000, 0), (0, 3100, 0.04)]]
        (self.root / "rows.jsonl").write_text("\n".join(map(json.dumps, reversed(rows))))

    def summary(self):
        self.write("resources.json", self.resources)
        return summarize(self.root, self.manifest, "1x128", "linux")[0]

    def test_reordered_completions_and_inclusive_deadline(self):
        self.record()
        result = self.summary()
        self.assertEqual((result["within_3s"], result["correct"], result["p95_ms"]), (1, 2, 3100))
        self.assertEqual(result["throughput"], .4)
        self.assertEqual(result["mean_cores"], 1.2)

    def test_oom_is_not_a_missing_sample_or_a_success(self):
        self.resources["events"]["oom_kill"] = 2
        self.resources["exit"] = -9
        result = self.summary()
        self.assertEqual((result["status"], result["offered"], result["missing"]), ("init_oom", 2, 2))
        self.assertEqual(result["correct"], 0)
        self.assertIsNone(result["p95_ms"])
        self.assertIsNone(result["throughput"])

    def test_reject_mismatched_result_budget_and_incomplete_record(self):
        with self.assertRaisesRegex(ValueError, "missing results"):
            self.summary()
        self.record()
        self.manifest["tasks"][1]["expected"]["digest"] = "modified"
        with self.assertRaisesRegex(ValueError, "inconsistent outcome"):
            self.summary()
        self.resources["limits"]["memory.max"] = "max"
        with self.assertRaisesRegex(ValueError, "resource mismatch"):
            self.summary()

    def test_adaptive_reports_reject_unpaired_inputs_and_excess_admissions(self):
        old = dict(self.manifest, ids=list(range(50)), engines=["agentos", "linux"])
        new = dict(old, engines=[ADAPTIVE])
        validate_pair(old, new)
        for change in ({"ids": list(reversed(old["ids"]))}, {"concurrency": 5}, {"tasks": []}):
            with self.assertRaises(ValueError):
                validate_pair(old, {**new, **change})
        row = {"correct": True, "id": 1, "worker_launches": 1, "resume_ms": [.04],
               "inline_receives": 1, "admissions": [{"active": 1, "local_active": 0,
               "limit": 2, "waited_ms": 1500, "aged": True, "continuation": True, "contenders": 2}]}
        self.write("rows.jsonl", row)
        path = self.root / "rows.jsonl"
        self.assertEqual(scheduling_stats(path, 2)["aged_grants"], 1)
        with self.assertRaisesRegex(ValueError, "admission"):
            scheduling_stats(path, 1)
        row["admissions"][0]["limit"] = 1
        self.write("rows.jsonl", row)
        with self.assertRaisesRegex(ValueError, "admission"):
            scheduling_stats(path, 2)
