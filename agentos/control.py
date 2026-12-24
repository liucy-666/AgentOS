"""Agentctl client for the local AgentOS control socket."""

import argparse
import json
from pathlib import Path
import sys
import time

from .client import Client, query
from .daemon import socket_path
from .runtime import PEER_WAIT_POLICIES, POLICIES


def launch_options(submit):
    submit.add_argument("--request-id", help="reuse the same workflow when retrying an identical submission")
    submit.add_argument("--workers", type=int)
    submit.add_argument("--model-slots", type=int)
    submit.add_argument("--policy", choices=POLICIES, default="aware")
    submit.add_argument("--token-budget", type=int)
    submit.add_argument("--wall-seconds", type=int)
    peer_wait = submit.add_mutually_exclusive_group()
    peer_wait.add_argument("--peer-wait", choices=PEER_WAIT_POLICIES)
    peer_wait.add_argument("--yield-on-receive", dest="peer_wait", action="store_const", const="always",
                           default=argparse.SUPPRESS, help="alias for --peer-wait always")


def project_checks(directory, tests):
    root = directory.resolve(strict=True)
    if not root.is_dir() or not tests or Path(tests).is_absolute() or ".." in Path(tests).parts:
        raise ValueError("specify a project and a test directory relative to the project")
    commands = {"syntax": ["python3", "-m", "compileall", "-q", "."],
                "tests": ["python3", "-m", "unittest", "discover", "-s", tests]}
    return {"tasks": [{"id": name, "op": "sandbox", "cpu_seconds": 30, "timeout": 60,
                       "memory_mib": 192, "args": {"workspace": str(root), "argv": argv, "check": True}}
                      for name, argv in commands.items()]}


def tree(agents, parent=None, depth=0):
    for agent in agents:
        if agent["parent"] == parent:
            deps = agent.get("spec", {}).get("deps") or agent.get("deps") or []
            suffix = f" (deps: {', '.join(deps)})" if deps else ""
            print(f"{'  ' * depth}{agent['id']} [{agent['state']}]{suffix}")
            tree(agents, agent["id"], depth + 1)


def top(client, once):
    live = not once and sys.stdout.isatty()
    while True:
        overview = client.request("top")
        info = overview["status"]
        if live:
            print("\033[2J\033[H", end="")
        print(f"AgentOS   workers {info['busy_workers']}/{info['workers']}   "
              f"reserved {info['reserved_mib']}/{info['memory_mib']} MiB   "
              f"workflows {info['active_workflows']}")
        if info.get("adaptive"):
            feedback = info["adaptive"]
            print(f"Adaptive  limit={feedback['limit']}  reason={feedback['reason']}  "
                  f"headroom={feedback['free_mib']} MiB  estimate={feedback['estimate_mib']} MiB")
        print("WORKFLOW          POLICY   PEER WAIT  WORKERS    MiB   TOKENS  TASK STATES")
        for row in overview["workflows"]:
            states = " ".join(f"{key}={count}" for key, count in sorted(row["states"].items()))
            print(f"{row['id']}  {row['policy']:<7}  {row['peer_wait']:<9}  {row['workers']:>6}  "
                  f"{row['reserved_mib']:>5}  {row['tokens']:>7}  {states}")
        if not live:
            return 0
        sys.stdout.flush()
        time.sleep(1)


def main():
    parser = argparse.ArgumentParser(prog="agentctl")
    parser.add_argument("--socket", type=Path, default=socket_path())
    sub = parser.add_subparsers(dest="op", required=True)
    sub.add_parser("status", help="show daemon capacity, reservations and Linux capabilities")
    sub.add_parser("top", help="monitor active workflows and reservations").add_argument("--once", action="store_true")
    for name, help_text in (("submit", "submit and return a workflow ID"), ("run", "submit and wait"),
                            ("validate", "check the workflow and capacity without submitting")):
        command = sub.add_parser(name, help=help_text)
        command.add_argument("file", type=Path, help="workflow JSON file, or - for stdin")
        launch_options(command)
        if name == "submit":
            command.add_argument("--id-only", action="store_true")
    goal = sub.add_parser("goal", help="submit a goal to the daemon's configured model and wait")
    goal.add_argument("goal")
    goal.add_argument("--context-file", type=Path, action="append", default=[])
    goal.add_argument("--tools", type=Path, help="JSON file listing tools the planner may invoke")
    goal.add_argument("--timeout", type=int, default=90)
    launch_options(goal)
    check = sub.add_parser("check", help="run syntax and unittest checks in isolated copies of a Python project")
    check.add_argument("directory", type=Path)
    check.add_argument("--tests", default="tests", help="relative unittest discovery directory")
    launch_options(check)
    for op in ("ps", "pstree", "watch", "inspect", "pause", "resume", "kill", "reprioritize",
               "result", "wait", "cancel"):
        command = sub.add_parser(op)
        if op == "ps":
            command.add_argument("workflow_id", nargs="?")
        else:
            command.add_argument("workflow_id")
        if op in ("inspect", "pause", "resume", "kill", "reprioritize"):
            command.add_argument("task_id")
        if op == "reprioritize":
            command.add_argument("priority", type=int)
        if op == "watch":
            command.add_argument("--after", type=int, default=0)
        if op == "wait":
            command.add_argument("--timeout", type=int, help="seconds to wait without cancelling the job")
    args = parser.parse_args()
    request = vars(args).copy()
    client = Client(request.pop("socket"))
    op = request.pop("op")
    key = request.get("workflow_id")
    try:
        if op == "top":
            return top(client, args.once)
        if op in ("submit", "run", "validate"):
            path = request.pop("file")
            request["workflow"] = json.loads(sys.stdin.read() if str(path) == "-" else path.read_text(encoding="utf-8"))
        if op == "check":
            if not client.status()["sandbox_configured"]:
                raise ValueError("start agentosd with a delegated cpu/memory/pids cgroup and install bubblewrap")
            request["workflow"] = project_checks(request.pop("directory"), request.pop("tests"))
            op = "run"
        if op == "goal":
            from .__main__ import goal_workflow
            if not client.status()["model"]:
                raise ValueError("configure the daemon model before submitting a goal")
            tasks, context = goal_workflow(args, check_model=False)
            for field in ("goal", "context_file", "tools", "timeout"):
                request.pop(field)
            request["workflow"] = {"tasks": tasks, "context": context}
        if op == "watch":
            for event in client.events(**request):
                print(json.dumps(event, ensure_ascii=False), flush=True)
            return 0
        if op in ("run", "goal", "submit"):
            id_only = request.pop("id_only", False)
            submitted = client.request("submit", **request)
            key = submitted["id"]
            if op == "submit":
                print(key if id_only else json.dumps(submitted))
                return 0
            print(f"workflow {key}", file=sys.stderr, flush=True)
            item = client.wait(key)
        elif op == "wait":
            item = client.wait(**request)
        else:
            item = client.request(op, **request)
        if op == "pstree":
            tree(item)
        elif op == "goal" and item["status"] == "SUCCEEDED":
            print(item["result"]["states"]["planner.summary"]["result"]["text"])
        else:
            print(json.dumps(item, ensure_ascii=False, indent=2))
        if op in ("run", "goal", "wait", "result"):
            return {"SUCCEEDED": 0, "FAILED": 1, "CANCELLED": 1}.get(item["status"], 3)
    except TimeoutError:
        parser.exit(124, f"agentctl: timed out waiting for {key or op}. No cancellation requested.\n")
    except (OSError, ValueError) as error:
        parser.exit(2, f"agentctl: {error}\n")
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
