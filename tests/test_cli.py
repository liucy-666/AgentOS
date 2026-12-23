import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest


PROJECT = Path(__file__).resolve().parents[1]


class ModelEndpoint(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        payload = json.loads(body["messages"][1]["content"])
        self.server.requests.append((body.get("response_format"), payload))
        status, reply = self.server.reply(body, payload)
        if status == 200:
            reply = {"choices": [{"message": {"content": reply}, "finish_reason": "stop"}]}
        data = json.dumps(reply).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_):
        pass


class CliAcceptance(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name)
        self.events = self.directory / "events.jsonl"

    def serve(self, reply):
        server = ThreadingHTTPServer(("127.0.0.1", 0), ModelEndpoint)
        server.requests = []
        server.reply = reply
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.env = {**os.environ, "XDG_CONFIG_HOME": str(self.directory), "NO_PROXY": "127.0.0.1",
                    "AGENTOS_MODEL_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1",
                    "AGENTOS_MODEL": "fixture", "AGENTOS_MODEL_API_KEY": ""}
        return server.requests

    def cli(self, *args):
        process = subprocess.run([sys.executable, "-B", "-m", "agentos", *map(str, args)],
                                 cwd=PROJECT, env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(process.returncode, 0, process.stderr + process.stdout)
        return process.stdout

    def workflow(self, tasks, context=()):
        path = self.directory / "workflow.json"
        path.write_text(json.dumps({"tasks": tasks, "context": context}), encoding="utf-8")
        return json.loads(self.cli("run", path, "--model-slots", 2, "--events", self.events))

    def test_model_delegation_budget_context_and_cli_replay(self):
        def reply(body, payload):
            goal = payload["goal"]
            if goal == "plan" and "branches" in body["messages"][0]["content"]:
                if "response_format" in body:
                    return 400, {"error": {"message": "response_format is not supported"}}
                return 200, json.dumps({"branches": [
                    {"goal": "first", "deps": [], "context": [1]},
                    {"goal": "second", "deps": [0], "context": [0]},
                ]})
            if goal == "first":
                return 200, json.dumps({"text": "first result", "evidence": [
                    {"block": 0, "quote": "second block"}, {"block": 0, "quote": "first block"},
                ], "uncertainties": ["follow up"]})
            if goal == "second":
                return 200, json.dumps({"text": "second result", "evidence": [], "uncertainties": []})
            return 200, "synthesized"

        requests = self.serve(reply)
        budget = {"cpu_seconds": 4, "cpu_percent": 45, "memory_mib": 100, "timeout": 10, "retries": 2}
        summary = self.workflow([{"id": "planner", "op": "delegate", "args": {"goal": "plan"}, **budget}],
                                ["first block", "second block"])
        self.assertEqual(summary["counts"], {"SUCCEEDED": 4})
        self.assertEqual(requests[0][0], {"type": "json_object"})
        self.assertIsNone(requests[1][0])
        self.assertEqual(requests[2][0], {"type": "json_object"})
        self.assertEqual(requests[2][1]["context"], ["second block"])
        self.assertEqual(requests[3][1]["context"], ["first block"])
        self.assertEqual(requests[3][1]["dependencies"]["planner.1"]["text"], "first result")
        self.assertEqual(requests[-1][1]["context"], [])
        first = json.loads(self.cli("inspect", self.events, "planner.1"))
        self.assertEqual(first["result"]["evidence"], [{"block": 0, "quote": "second block"}])
        self.assertEqual(first["result"]["unmatched_evidence"], 1)
        tree = self.cli("pstree", self.events)
        self.assertIn("  planner.summary [SUCCEEDED]", tree)
        rows = [json.loads(line) for line in self.events.read_text(encoding="utf-8").splitlines()]
        spawned = [row for row in rows if row["event"] == "spawn" and row["parent"] == "planner"]
        self.assertEqual(len(spawned), 3)
        self.assertTrue(all(row["budget"] == budget for row in spawned))

    def test_large_dependency_fan_in_through_worker_and_model_endpoint(self):
        large_reply = "fixture " * 990
        branch_ids = [f"branch-{index}" for index in range(9)]
        self.assertGreater(len(large_reply.encode()) * len(branch_ids), 64 * 1024)
        requests = self.serve(lambda _body, payload: (200, "done" if payload["goal"] == "join" else large_reply))
        tasks = [{"id": name, "op": "model", "args": {"goal": name}} for name in branch_ids]
        tasks.append({"id": "join", "op": "model", "args": {"goal": "join"}, "deps": branch_ids})
        summary = self.workflow(tasks)
        self.assertEqual(summary["counts"], {"SUCCEEDED": 10})
        dependencies = requests[-1][1]["dependencies"]
        self.assertEqual(set(dependencies), set(branch_ids))
        self.assertTrue(all(item["text"] == large_reply.strip() for item in dependencies.values()))

    def test_rate_limited_model_retries_without_cancelling_independent_tool(self):
        calls = []

        def reply(_body, payload):
            calls.append(payload["goal"])
            if len(calls) == 1:
                return 429, {"error": {"message": "fixture rate limit"}}
            return 200, "recovered"

        self.serve(reply)
        summary = self.workflow([
            {"id": "model", "op": "model", "args": {"goal": "retry me"}, "retries": 1},
            {"id": "tool", "op": "sleep"},
        ])
        self.assertEqual(calls, ["retry me", "retry me"])
        self.assertEqual(summary["counts"], {"SUCCEEDED": 2})
        self.assertEqual(summary["states"]["model"]["attempts"], 2)
        self.assertEqual(summary["states"]["tool"]["attempts"], 1)

    def test_doctor_reports_bwrap_and_cgroup_root_capabilities(self):
        fake_root = self.directory / "fake-cg"
        fake_root.mkdir()
        (fake_root / "cgroup.subtree_control").write_text("cpu memory pids\n", encoding="utf-8")
        self.env = {**os.environ, "AGENTOS_CGROUP_ROOT": str(fake_root)}
        info = json.loads(self.cli("doctor"))
        self.assertIn("bwrap", info)
        self.assertEqual(info["cgroup_root"]["path"], str(fake_root))
        self.assertEqual(info["cgroup_root"]["subtree_controllers"], ["cpu", "memory", "pids"])

    def test_pstree_annotates_static_dag_dependencies(self):
        self.env = os.environ.copy()
        flow = self.directory / "dag.json"
        flow.write_text(json.dumps({"tasks": [
            {"id": "root", "op": "sleep", "args": {"seconds": 0.01}},
            {"id": "child", "op": "sleep", "deps": ["root"], "args": {"seconds": 0.01}},
        ]}), encoding="utf-8")
        self.cli("run", flow, "--events", self.events)
        tree = self.cli("pstree", self.events)
        self.assertIn("root [SUCCEEDED]", tree)
        self.assertIn("child [SUCCEEDED] (deps: root)", tree)

    def test_adaptive_goal_default_and_online_tree(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest.mock import patch
        from agentos import __main__ as cli, control
        from agentos.runtime import Runtime

        output = StringIO()
        with redirect_stdout(output):
            control.tree([{"id": "child", "state": "READY", "parent": None, "spec": {"deps": ["a", "b"]}}])
        self.assertIn("child [READY] (deps: a, b)", output.getvalue())

        async def run(runtime, *args, **kwargs):
            self.assertEqual(runtime.peer_wait, "on-demand")
            return {"counts": {"SUCCEEDED": 1}, "states": {"planner.summary": {"result": {"text": "done"}}}}

        with patch.object(sys, "argv", ["agentos", "goal", "test", "--policy", "adaptive"]), \
                patch.object(cli, "model_settings"), patch.object(Runtime, "run", run), redirect_stdout(output):
            self.assertEqual(cli.main(), 0)

    def test_sandbox_child_tool_isolates_stderr_from_json_stdout(self):
        from agentos.sandbox_child import run_command

        work = self.directory
        code = "import sys, json; print('debug warning', file=sys.stderr); print(json.dumps({'ok': True}))"
        res = run_command([sys.executable, "-c", code], strict=True, separate_stderr=True, cwd=work)
        self.assertEqual(res["returncode"], 0)
        self.assertEqual(json.loads(res["output"]), {"ok": True})
        self.assertIn("debug warning", res["stderr"])

        overflow = "import sys; sys.stderr.write('x' * 30000); sys.stdout.write('y' * 30000)"
        with self.assertRaisesRegex(ValueError, "48 KiB"):
            run_command([sys.executable, "-c", overflow], strict=True, separate_stderr=True, cwd=work)


if __name__ == "__main__":
    unittest.main()
