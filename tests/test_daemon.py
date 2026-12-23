import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

from agentos.control import query
from agentos.client import Client


PROJECT = Path(__file__).resolve().parents[1]


class DaemonAcceptance(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.socket = root / "control.sock"
        self.database = root / "state.sqlite3"
        self.log = (root / "server.log").open("w+", encoding="utf-8")
        self.addCleanup(self.log.close)
        self.start()

    def start(self):
        args = [sys.executable, "-B", "-m", "agentos.daemon", "--socket", self.socket,
                "--database", self.database, "--workers", "2", "--per-workflow-workers", "1",
                "--memory-pressure", "77", "--no-compression"]
        if os.environ.get("AGENTOS_TEST_CGROUP"):
            args += ["--cgroup-root", os.environ["AGENTOS_TEST_CGROUP"]]
        process = subprocess.Popen(args, cwd=PROJECT, stdout=self.log, stderr=subprocess.STDOUT)
        self.process = process
        self.addCleanup(self.stop, process)
        self.wait(lambda: self.request("ps"), allow_empty=True)

    @staticmethod
    def stop(process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def request(self, action, **fields):
        return next(query(self.socket, {"op": action, **fields}))

    def wait(self, predicate, *, allow_empty=False):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                self.log.seek(0)
                self.fail(self.log.read())
            try:
                result = predicate()
                if result or allow_empty:
                    return result
            except (OSError, ValueError):
                pass
            time.sleep(0.03)
        self.fail("daemon condition timed out")

    def submit(self, tasks):
        return self.request("submit", workflow={"tasks": tasks}, policy="fifo")["id"]

    def inspect(self, key, task_id):
        return self.request("inspect", workflow_id=key, task_id=task_id)

    def events(self, key):
        return list(query(self.socket, {"op": "watch", "workflow_id": key}))

    def test_live_pause_resume_kill_priority_and_concurrent_workflows(self):
        key = self.submit([
            {"id": "hold", "op": "sleep", "args": {"seconds": 5}, "timeout": 4},
            {"id": "ordinary", "op": "sleep"},
            {"id": "urgent", "op": "sleep"},
        ])
        self.wait(lambda: self.inspect(key, "hold")["pid"])
        self.assertEqual(self.request("pause", workflow_id=key, task_id="hold")["state"], "SUSPENDED")
        second = self.submit([{"id": "parallel", "op": "sleep", "args": {"seconds": 0.2}}])
        self.wait(lambda: self.inspect(second, "parallel")["state"] == "SUCCEEDED")
        self.assertEqual(self.inspect(key, "hold")["state"], "SUSPENDED")
        self.assertEqual(self.request("resume", workflow_id=key, task_id="hold")["state"], "RUNNING")
        self.request("reprioritize", workflow_id=key, task_id="urgent", priority=9)
        self.request("kill", workflow_id=key, task_id="hold")
        events = self.events(key)
        self.assertEqual([row["id"] for row in events if row["event"] == "dispatch"],
                         ["hold", "urgent", "ordinary"])
        self.assertEqual(self.inspect(key, "hold")["state"], "CANCELLED")

    def test_adaptive_policy_default_and_single_slot_exchange(self):
        client = Client(self.socket)
        workflow = json.loads((PROJECT / "examples/peer_review.json").read_bytes())
        self.assertEqual(client.validate(workflow, policy="adaptive")["options"]["peer_wait"], "on-demand")
        key = client.submit(workflow, policy="adaptive")
        result = client.wait(key, timeout=8)
        self.assertEqual(result["result"]["counts"], {"SUCCEEDED": 2})
        events = self.events(key)
        self.assertTrue(any(r["event"] == "admission" for r in events))
        self.assertTrue(any(r.get("inline") for r in events))
        self.assertEqual(client.status()["busy_workers"], 0)
        self.assertIn("limit", client.request("top")["status"]["adaptive"])

    def test_interrupted_daemon_restores_dynamic_dag_without_replaying_parent(self):
        key = self.submit([{"id": "parent", "op": "spawn", "args": {"children": [
            {"id": "leaf", "op": "sleep", "args": {"seconds": 1.2}},
        ]}}])
        self.wait(lambda: self.inspect(key, "leaf")["pid"])
        self.process.send_signal(signal.SIGKILL)
        self.process.wait(timeout=5)
        self.start()
        events = self.events(key)
        self.assertEqual(self.inspect(key, "parent")["attempts"], 1)
        self.assertEqual(self.inspect(key, "leaf")["attempts"], 2)
        self.assertEqual(self.inspect(key, "leaf")["state"], "SUCCEEDED")
        self.assertEqual(sum(row.get("id") == "leaf" and row["event"] == "spawn" for row in events), 1)
        self.assertIn("recovered", [row["event"] for row in events])

    def test_wall_budget_drains_and_cancels_unfinished_agents(self):
        workflow = {"tasks": [{"id": "long", "op": "sleep", "args": {"seconds": 8}},
                              {"id": "after", "op": "sleep", "deps": ["long"]}]}
        key = self.request("submit", workflow=workflow, wall_seconds=1)["id"]
        events = self.events(key)
        self.assertTrue(any(row["event"] == "worker_exit" for row in events))
        self.assertEqual(self.inspect(key, "long")["state"], "CANCELLED")
        self.assertEqual(self.inspect(key, "after")["state"], "CANCELLED")

    def test_workflow_cancel_and_client_disconnect(self):
        client = Client(self.socket)
        tasks = [{"id": "long", "op": "sleep", "args": {"seconds": 6}, "timeout": 10},
                 {"id": "queued", "op": "sleep", "deps": ["long"]}]
        self.assertTrue(client.validate({"tasks": tasks})["valid"])
        self.assertEqual(client.request("ps"), [])
        key = client.submit({"tasks": tasks})
        self.wait(lambda: self.inspect(key, "long")["pid"])
        with self.assertRaises(TimeoutError):
            client.wait(key, timeout=.05)
        self.assertEqual(client.result(key)["status"], "RUNNING")
        self.assertEqual(client.status()["busy_workers"], 1)
        self.assertEqual(client.request("top")["workflows"][0]["id"], key)
        self.assertEqual(client.cancel(key)["status"], "CANCELLING")
        self.assertEqual(client.wait(key, timeout=5)["status"], "CANCELLED")
        self.assertEqual(client.cancel(key)["status"], "CANCELLED")
        self.assertEqual(client.status()["reserved_mib"], 0)
        self.assertEqual([a["state"] for a in client.request("ps", workflow_id=key)], ["CANCELLED"] * 2)

    def test_retrying_submit_does_not_execute_twice_across_restart(self):
        client = Client(self.socket)
        flow = {"tasks": [{"id": "first", "op": "read_context"}]}
        first = client.submit(flow, request_id="release-1")
        self.assertEqual(client.wait(first)["status"], "SUCCEEDED")
        self.stop(self.process)
        self.start()
        self.assertEqual(client.submit(flow, request_id="release-1"), first)
        with self.assertRaisesRegex(ValueError, "already used"):
            client.submit(flow, request_id="release-1", workers=2)
        self.assertEqual(len(client.request("ps")), 1)

    def test_cli_validation_submit_wait_and_result_codes(self):
        def command(*args, workflow=None, code=0):
            result = subprocess.run([sys.executable, "-B", "-m", "agentos.control", "--socket", self.socket,
                                     *args], cwd=PROJECT, capture_output=True, timeout=10, text=True,
                                    input=json.dumps(workflow) if workflow else None)
            self.assertEqual(result.returncode, code, result.stderr + result.stdout)
            return result.stdout.strip()

        basic = {"tasks": [{"id": "a", "op": "read_context"}], "context": ["abc"]}
        self.assertTrue(json.loads(command("validate", "-", workflow=basic))["valid"])
        key = command("submit", "-", "--id-only", workflow=basic)
        self.assertEqual(json.loads(command("wait", key))["status"], "SUCCEEDED")
        states = json.loads(command("result", key))["result"]["states"]
        self.assertEqual(states["a"]["result"]["lengths"], [3])
        result = command("run", "-", workflow={"tasks": [{"id": "a", "op": "crash"}]}, code=1)
        self.assertEqual(json.loads(result)["status"], "FAILED")

    def test_adaptive_restart_while_waiting_for_sender_dependency(self):
        workflow = json.loads((PROJECT / "examples/peer_review.json").read_bytes())
        workflow["tasks"][0]["priority"] = 10
        workflow["tasks"][1]["deps"] = ["prepare"]
        workflow["tasks"].append({"id": "prepare", "op": "sleep", "args": {"seconds": .7}, "retries": 1})
        for task in workflow["tasks"][:2]:
            task["timeout"] = 12
            for step in task["args"]["steps"]:
                if step["action"] == "recv":
                    step["timeout"] = 8
        key = Client(self.socket).submit(workflow, policy="adaptive", workers=1)
        self.wait(lambda: self.inspect(key, "prepare")["pid"])
        self.assertEqual(self.inspect(key, "coder")["state"], "WAITING_MESSAGE")
        self.process.kill()
        self.process.wait(timeout=5)
        self.start()
        events = self.events(key)
        self.assertEqual(self.request("result", workflow_id=key)["status"], "SUCCEEDED")
        self.assertEqual([e["sender"] for e in events if e["event"] == "peer_send"],
                         ["coder", "reviewer", "coder"])
        self.assertEqual(sum(e["event"] == "peer_recv" for e in events), 3)
        self.assertEqual(sum(bool(e.get("inline")) for e in events), 1)
        self.assertEqual(self.inspect(key, "coder")["attempts"], 1)

    def test_restart_preserves_cursor_and_unread_messages(self):
        workflow = json.loads((PROJECT / "examples/peer_review.json").read_text())
        workflow["tasks"].insert(1, {"id": "delay", "op": "sleep", "args": {"seconds": 0.9}})
        for item in workflow["tasks"]:
            item["timeout"] = 10
            for step in item.get("args", {}).get("steps", []):
                if step["action"] == "recv":
                    step["timeout"] = 5
        key = self.request("submit", workflow=workflow, workers=1, policy="fifo", peer_wait="always")["id"]
        self.wait(lambda: self.inspect(key, "delay")["pid"])
        self.assertEqual(self.inspect(key, "coder")["state"], "WAITING_MESSAGE")
        self.process.kill()
        self.process.wait(timeout=5)
        self.start()
        trace = self.events(key)
        self.assertEqual(self.request("result", workflow_id=key)["status"], "SUCCEEDED")
        self.assertEqual([e["sender"] for e in trace if e["event"] == "peer_send"],
                         ["coder", "reviewer", "coder"])
        self.assertEqual(sum(e["event"] == "peer_recv" for e in trace), 3)
        self.assertEqual(self.inspect(key, "coder")["attempts"], 1)

    def test_restart_after_ack_before_worker_exit(self):
        flow = json.loads((PROJECT / "examples/peer_review.json").read_text())
        flow["tasks"][1]["deps"] = ["hold"]
        flow["tasks"].append({"id": "hold", "op": "sleep", "args": {"seconds": 0.7}})
        for task in flow["tasks"][:2]:
            task["timeout"] = 10
            for step in task["args"]["steps"]:
                if step["action"] == "recv":
                    step["timeout"] = 5
        key = self.request("submit", workflow=flow, workers=2, policy="fifo", peer_wait="on-demand")["id"]
        with sqlite3.connect(self.database) as db:
            self.wait(lambda: db.execute("SELECT seq FROM events WHERE workflow_id=? AND "
                                         "json_extract(data, '$.event')='peer_wait_start'", (key,)).fetchone())
        self.process.kill()
        self.process.wait(timeout=5)
        self.start()
        trace = self.events(key)
        self.assertEqual(self.request("result", workflow_id=key)["status"], "SUCCEEDED")
        self.assertEqual(sum(e["event"] == "peer_send" for e in trace), 3)
        self.assertTrue(any(e["event"] == "peer_restored" and e["step"] == 1 for e in trace))

    @unittest.skipUnless(os.environ.get("AGENTOS_TEST_CGROUP") and shutil.which("bwrap"),
                         "requires a delegated cgroup and bubblewrap")
    def test_user_json_tool_dependency_and_failure(self):
        root = Path(self.directory.name) / "app"
        root.mkdir()
        (root / "app.py").write_text(
            'import sys, json\nr = json.load(sys.stdin)\n'
            'if sys.argv[1] == "count": print(json.dumps({"n": len(r["context"][0])}))\n'
            'elif sys.argv[1] == "sum": print(json.dumps({"n": r["dependencies"]["first"]["n"] + r["input"]}))\n'
            'else: sys.exit(7)\n')
        def step(key, action, deps):
            return {"id": key, "op": "tool", "deps": deps,
                    "args": {"workspace": str(root), "input": 2, "argv": ["python3", "app.py", action]}}
        client = Client(self.socket)
        response = client.run({"context": ["你好"], "tasks": [step("first", "count", []),
                               step("second", "sum", ["first"]), step("bad", "fail", [])]})
        self.assertEqual(response["status"], "FAILED")
        states = response["result"]["states"]
        self.assertEqual(states["second"]["result"], {"n": 4}, states)
        self.assertIn("code 7", states["bad"]["error"])

    def test_submit_rejects_invalid_workflows_before_sqlite_insert(self):
        cases = [
            ([{"id": "a", "op": "unknown"}], "unknown operation"),
            ([{"id": "a", "op": "sleep", "deps": ["missing"]}], "unknown dependencies"),
            ([{"id": "a", "op": "sleep", "deps": ["b"]},
              {"id": "b", "op": "sleep", "deps": ["a"]}], "dependency cycle"),
            ([{"id": "a", "op": "sleep", "context_windows": {"0": [0, 50]}}], "outside the source block"),
        ]
        for tasks, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                self.request("submit", workflow={"tasks": tasks, "context": ["short"]})
        with sqlite3.connect(self.database) as database:
            self.assertEqual(database.execute("SELECT COUNT(*) FROM workflows").fetchone()[0], 0)

    def test_peer_review_online_with_large_message_and_membership_check(self):
        workflow = json.loads((PROJECT / "examples/peer_review.json").read_text(encoding="utf-8"))
        workflow["context"] = ["x" * 65536]
        proposal = {"proposal": "x" * 20000}
        workflow["tasks"][0]["args"]["steps"][0]["value"] = proposal
        workflow["tasks"][1]["args"]["steps"][0]["expect"]["value"] = proposal
        key = self.request("submit", workflow=workflow, policy="fifo", workers=2)["id"]
        events = self.events(key)
        self.assertEqual(self.inspect(key, "coder")["state"], "SUCCEEDED")
        self.assertEqual(self.inspect(key, "reviewer")["result"]["received"][0]["value"], proposal)
        sent = [row for row in events if row["event"] == "peer_send"]
        self.assertEqual([(row["sender"], row["recipient"]) for row in sent],
                         [("coder", "reviewer"), ("reviewer", "coder"), ("coder", "reviewer")])
        self.assertGreater(sent[0]["bytes"], 16 * 1024)
        self.assertNotIn("value", sent[0])
        self.assertEqual(max(row["stored_payload_bytes"] for row in events if row["event"] == "context"), 65536)

        with self.assertRaisesRegex(ValueError, "not a member"):
            self.submit([{"id": "intruder", "op": "peer_exchange", "args": {"steps": [
                {"action": "send", "channel": "review", "to": "coder", "value": "outside"},
            ]}}])

    def test_peer_receive_yields_single_worker_without_replaying_steps(self):
        workflow = json.loads((PROJECT / "examples/peer_review.json").read_text(encoding="utf-8"))
        key = self.request("submit", workflow=workflow, policy="fifo", workers=1,
                           yield_on_receive=True, wall_seconds=8)["id"]
        trace = self.events(key)
        for task_id in ("coder", "reviewer"):
            result = self.inspect(key, task_id)
            self.assertEqual((result["state"], result["attempts"]), ("SUCCEEDED", 1))
        reviewer = self.inspect(key, "reviewer")
        self.assertEqual([row["value"] for row in reviewer["result"]["received"]],
                         [{"proposal": "Use Unicode case folding"}, {"example": "Straße -> strasse"}])
        workers = [(row["event"], row["id"]) for row in trace if row["event"] in ("worker_start", "worker_exit")]
        self.assertEqual(workers, [(event, task_id) for task_id in ("coder", "reviewer", "coder", "reviewer")
                                   for event in ("worker_start", "worker_exit")])
        self.assertEqual([row["resuming"] for row in trace if row["event"] == "dispatch"],
                         [False, False, True, True])
        messages = [row["event"] for row in trace if row["event"] in ("peer_send", "peer_recv")]
        self.assertEqual(messages, ["peer_send", "peer_recv"] * 3)

    def test_peer_receive_yield_still_times_out_without_a_sender(self):
        workflow = {
            "channels": [{"name": "review", "members": ["a", "b"]}],
            "tasks": [{"id": task_id, "op": "peer_exchange", "args": {"steps": [
                {"action": "recv", "channel": "review", "timeout": 0.5},
            ]}} for task_id in ("a", "b")],
        }
        key = self.request("submit", workflow=workflow, workers=1, yield_on_receive=True, wall_seconds=6)["id"]
        trace = self.events(key)
        self.assertEqual(sum(row["event"] == "worker_start" for row in trace), 2)
        for task_id in ("a", "b"):
            result = self.inspect(key, task_id)
            self.assertEqual((result["state"], result["error"]), ("FAILED", "peer receive timed out"))

    def test_on_demand_yields_only_to_a_resource_blocked_sender(self):
        workflow = json.loads((PROJECT / "examples/peer_review.json").read_text(encoding="utf-8"))
        for workers, expected in ((1, ["reviewer", "coder"]), (2, [])):
            with self.subTest(workers=workers):
                key = self.request("submit", workflow=workflow, workers=workers, policy="fifo",
                                   peer_wait="on-demand", wall_seconds=8)["id"]
                trace = self.events(key)
                self.assertEqual([row["sender"] for row in trace if row["event"] == "peer_yield"], expected)
                self.assertEqual(sum(row["event"] == "worker_start" for row in trace), 2 + len(expected))
                for task_id in ("coder", "reviewer"):
                    status = self.inspect(key, task_id)
                    self.assertEqual((status["state"], status["attempts"]), ("SUCCEEDED", 1))

    def test_on_demand_rechecks_when_the_sender_becomes_ready(self):
        receive = {"action": "recv", "channel": "review"}
        send = {"action": "send", "channel": "review", "to": "receiver", "value": "finished"}
        workflow = {
            "channels": [{"name": "review", "members": ["receiver", "sender"]}],
            "tasks": [
                {"id": "receiver", "op": "peer_exchange", "args": {"steps": [receive]}},
                {"id": "dependency", "op": "sleep", "args": {"seconds": 0.2}},
                {"id": "independent", "op": "sleep", "args": {"seconds": 0.7}},
                {"id": "sender", "op": "peer_exchange", "deps": ["dependency"], "args": {"steps": [send]}},
            ],
        }
        key = self.request("submit", workflow=workflow, workers=2, policy="fifo",
                           peer_wait="on-demand", wall_seconds=8)["id"]
        trace = self.events(key)
        ready = next(row["seq"] for row in trace if row.get("id") == "sender" and row.get("state") == "READY")
        parking = next(row for row in trace if row["event"] == "peer_yield")
        self.assertGreater(parking["seq"], ready)
        self.assertEqual(parking["sender"], "sender")
        self.assertEqual(self.inspect(key, "receiver")["state"], "SUCCEEDED")

    def test_selective_receive_keeps_early_message_and_yields_to_named_sender(self):
        flow = json.loads((PROJECT / "examples/team_review.json").read_text())
        client = Client(self.socket)
        key = client.submit(flow, workers=1, policy="fifo", peer_wait="on-demand")
        result = client.wait(key)
        self.assertEqual(result["status"], "SUCCEEDED", result)
        received = result["result"]["states"]["lead"]["result"]["received"]
        self.assertEqual([m["sender"] for m in received], ["reviewer", "tester"])
        self.assertEqual([e["sender"] for e in client.events(key) if e["event"] == "peer_yield"], ["reviewer"])
        flow["tasks"][1]["args"]["steps"][0]["from"] = "unregistered"
        with self.assertRaisesRegex(ValueError, "another channel member"):
            client.submit(flow)

    @unittest.skipUnless(os.environ.get("AGENTOS_TEST_CGROUP") and shutil.which("bwrap"),
                         "requires a delegated cgroup and bubblewrap")
    def test_sandbox_workspace_network_and_pids_controller(self):
        base = Path(self.directory.name)
        workspace = base / "workspace"
        workspace.mkdir()
        (base / "outside").write_text("host-only", encoding="utf-8")
        (workspace / ".env").write_text("private config", encoding="utf-8")
        (workspace / "outside-link").symlink_to(base / "outside")
        probe = ("import os,socket; from pathlib import Path; "
                 f"assert not Path({str(base / 'outside')!r}).exists(); "
                 "assert not Path('/input/.env').exists() and not Path('/input/outside-link').is_symlink(); "
                 "assert os.statvfs('/input').f_flag & os.ST_RDONLY; "
                 "assert {name for _, name in socket.if_nameindex()} == {'lo'}; "
                 "Path('scratch').write_text('sandbox only'); print('isolated')")
        key = self.submit([{"id": "sandbox", "op": "sandbox", "pids_max": 16,
                            "args": {"workspace": str(workspace), "argv": ["python3", "-c", probe]}}])
        events = self.events(key)
        task = self.inspect(key, "sandbox")
        self.assertEqual(task["state"], "SUCCEEDED", json.dumps(task))
        self.assertEqual(task["result"]["returncode"], 0, task["result"])
        self.assertIn("isolated", task["result"]["output"])
        self.assertFalse((workspace / "scratch").exists())
        limits = next(row["cgroup"] for row in events if row["event"] == "worker_limits")
        self.assertEqual(limits["pids.max"], "16")

    @unittest.skipUnless(os.environ.get("AGENTOS_TEST_CGROUP") and shutil.which("bwrap"),
                         "requires a delegated cgroup and bubblewrap")
    def test_sandbox_large_source_returns_only_a_small_patch(self):
        workspace = Path(self.directory.name) / "large-source"
        workspace.mkdir()
        path = workspace / "large.py"
        source = "# unaffected source line\n" * 30000 + "value = 'old'"
        path.write_text(source, encoding="utf-8")
        key = self.submit([{"id": "patch", "op": "sandbox", "args": {
            "workspace": str(workspace), "action": "replace_and_exec", "path": "large.py",
            "old": "'old'", "new": "'new'",
            "argv": ["python3", "-c", "from large import value; assert value == 'new'"],
        }}])
        self.events(key)
        result = self.inspect(key, "patch")["result"]
        self.assertEqual(result["returncode"], 0)
        self.assertIn("+value = 'new'\n\\ No newline at end of file", result["patch"])
        self.assertLess(len(result["patch"]), 1024)
        self.assertEqual(path.read_text(encoding="utf-8"), source)

    @unittest.skipUnless(os.environ.get("AGENTOS_TEST_CGROUP") and shutil.which("bwrap"),
                         "requires a delegated cgroup and bubblewrap")
    def test_sandbox_response_overflow_terminates_worker_and_releases_cgroup(self):
        workspace = Path(self.directory.name) / "large-line"
        workspace.mkdir()
        (workspace / "large.txt").write_text("before" + "x" * 600000, encoding="utf-8")
        key = self.submit([{"id": "patch", "op": "sandbox", "args": {
            "workspace": str(workspace), "action": "replace_and_exec", "path": "large.txt",
            "old": "before", "new": "after", "argv": ["python3", "-c", "pass"],
        }}])
        events = self.events(key)
        self.assertIn("sandbox response exceeds 1 MiB", self.inspect(key, "patch")["error"])
        path = next(row["cgroup_path"] for row in events if row["event"] == "worker_start")
        self.assertFalse(Path(path).exists())

    def test_validate_rejects_invalid_peer_exchange_channels_and_recipients(self):
        client = Client(self.socket)
        base = json.loads((PROJECT / "examples/peer_review.json").read_text(encoding="utf-8"))

        bad_channel = json.loads(json.dumps(base))
        bad_channel["tasks"][0]["args"]["steps"][0]["channel"] = "nonexistent"
        with self.assertRaisesRegex(ValueError, "not a member"):
            client.validate(bad_channel)

        bad_recipient = json.loads(json.dumps(base))
        bad_recipient["tasks"][0]["args"]["steps"][0]["to"] = "ghost"
        with self.assertRaisesRegex(ValueError, "another channel member"):
            client.validate(bad_recipient)

        missing_payload = json.loads(json.dumps(base))
        missing_payload["tasks"][0]["args"]["steps"][0].pop("value")
        with self.assertRaisesRegex(ValueError, "value or from_tool"):
            client.validate(missing_payload)

        bad_from_tool = json.loads(json.dumps(base))
        bad_from_tool["tasks"][0]["args"]["steps"][0].pop("value")
        bad_from_tool["tasks"][0]["args"]["steps"][0]["from_tool"] = ["output"]
        with self.assertRaisesRegex(ValueError, "preceding tool or sandbox"):
            client.validate(bad_from_tool)

        bad_recv = json.loads(json.dumps(base))
        bad_recv["tasks"][0]["args"]["steps"][1]["channel"] = "wrong_channel"
        with self.assertRaisesRegex(ValueError, "not a member"):
            client.validate(bad_recv)

    def test_cli_and_sdk_idempotent_submission_share_normalized_peer_wait(self):
        client = Client(self.socket)
        workflow = {"tasks": [{"id": "a", "op": "sleep", "args": {"seconds": 0.05}}]}

        for policy, flags, options in (
            ("aware", [], {"peer_wait": "block"}),
            ("fifo", ["--yield-on-receive"], {"yield_on_receive": True}),
            ("adaptive", [], {"peer_wait": "on-demand"}),
        ):
            with self.subTest(policy=policy):
                first = client.submit(workflow, policy=policy, request_id=policy, **options)
                output = subprocess.check_output(
                    [sys.executable, "-B", "-m", "agentos.control", "--socket", self.socket,
                     "submit", "-", "--request-id", policy, "--policy", policy, *flags],
                    cwd=PROJECT, input=json.dumps(workflow), text=True, timeout=10)
                second = json.loads(output)
                self.assertEqual(first, second["id"])
                self.assertTrue(second["reused"])


class SubmissionChecks(unittest.TestCase):
    def test_incomplete_cgroup_root_rejected_at_startup_and_submit_rolls_back_on_start_failure(self):
        from types import SimpleNamespace
        from agentos.daemon import Database, Service

        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        bad_cgroup = Path(self.directory.name) / "bad-cgroup"
        bad_cgroup.mkdir()
        (bad_cgroup / "cgroup.subtree_control").write_text("pids\n", encoding="utf-8")

        startup = subprocess.run(
            [sys.executable, "-B", "-m", "agentos.daemon",
             "--socket", str(Path(self.directory.name) / "bad.sock"),
             "--database", str(Path(self.directory.name) / "bad.sqlite3"),
             "--cgroup-root", str(bad_cgroup)],
            cwd=PROJECT, capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(startup.returncode, 2)
        self.assertIn("cpu and memory", startup.stderr)

        db = Database(":memory:")
        self.addCleanup(db.db.close)
        opts = SimpleNamespace(workers=2, per_workflow_workers=1, model_slots=1, memory_mib=256,
                               memory_pressure=10.0, no_compression=True, cgroup_root=bad_cgroup)
        service = Service(db, opts)
        self.assertFalse(service.status()["sandbox_configured"])
        with self.assertRaisesRegex(ValueError, "cpu and memory"):
            service.submit({"workflow": {"tasks": [{"id": "a", "op": "sleep"}]}, "request_id": "rollback-1"})
        self.assertEqual(db.db.execute("SELECT COUNT(*) FROM workflows").fetchone()[0], 0)
        self.assertEqual(db.db.execute("SELECT COUNT(*) FROM submission_keys").fetchone()[0], 0)

        opts.cgroup_root = Path(self.directory.name) / "missing-cgroup"
        self.assertFalse(service.status()["sandbox_configured"])

    def test_legacy_wait_options_and_conflicting_retries(self):
        from agentos.daemon import Database, normalize_wait_options

        db = Database(":memory:")
        self.addCleanup(db.db.close)
        workflow = {"tasks": [{"id": "a", "op": "read_context"}]}
        for mode, peer, legacy in (("block", None, False), ("always", "always", False),
                                   ("always", None, True)):
            old = dict(policy="aware", peer_wait=peer, yield_on_receive=legacy)
            request_id = str(old)
            with db.submission(workflow, old, request_id) as key:
                pass
            options = normalize_wait_options(dict(policy="aware", peer_wait=mode))
            self.assertEqual(db.prior_submission(request_id, workflow, options)["id"], key)
            with self.assertRaisesRegex(ValueError, "different workflow or budget"):
                db.prior_submission(request_id, workflow, dict(options, workers=2))


if __name__ == "__main__":
    unittest.main()
