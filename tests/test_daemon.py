import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from agentos.control import query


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
                "--database", self.database, "--workers", "2", "--per-workflow-workers", "1"]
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


if __name__ == "__main__":
    unittest.main()
