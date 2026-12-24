"""AgentOS command line."""

import argparse
import asyncio
from contextlib import nullcontext
import json
import os
from pathlib import Path
import sys

from .context import MAX_BLOCKS
from .model import model_settings, task_goal
from .resources import doctor
from .runtime import Journal, PEER_WAIT_POLICIES, POLICIES, Runtime, read_workflow, validate_workflow


def positive(value):
    value = int(value)
    if value < 1:
        raise argparse.ArgumentTypeError("must be positive")
    return value


def bounded_percent(value):
    value = float(value)
    if not 0 <= value <= 100:
        raise argparse.ArgumentTypeError("must be between 0 and 100")
    return value


def options():
    parser = argparse.ArgumentParser(prog="agentos", description="AgentOS Linux runtime")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="run a JSON workflow")
    run.add_argument("workflow", type=Path)
    peer_wait = run.add_mutually_exclusive_group()
    peer_wait.add_argument("--peer-wait", choices=PEER_WAIT_POLICIES,
                           help="choose how Workers wait for a peer message")
    peer_wait.add_argument("--yield-on-receive", dest="peer_wait", action="store_const", const="always",
                           default=argparse.SUPPRESS, help="alias for --peer-wait always")
    goal = sub.add_parser("goal", help="plan and execute a natural-language goal with a model")
    goal.add_argument("goal")
    goal.add_argument("--context-file", type=Path, action="append", default=[], help="attach a UTF-8 text file")
    goal.add_argument("--tools", type=Path, help="JSON file listing tools the planner may invoke")
    goal.add_argument("--timeout", type=positive, default=90, help="wall-clock seconds per Agent (default: 90)")
    for launch in (run, goal):
        launch.add_argument("--policy", choices=POLICIES, default="fifo")
        launch.add_argument("--workers", type=positive, default=3)
        launch.add_argument("--model-slots", type=positive, default=1)
        launch.add_argument("--memory-mib", type=positive, default=288)
        launch.add_argument("--memory-pressure", type=bounded_percent, default=10.0)
        launch.add_argument("--cgroup-root", type=Path, default=os.environ.get("AGENTOS_CGROUP_ROOT"))
        launch.add_argument("--no-compression", action="store_true")
        launch.add_argument("--events", type=Path, help="write a new JSONL event log")
        launch.add_argument("--live", action="store_true", help="stream lifecycle events to stderr")
    sub.add_parser("doctor", help="show Linux and cgroup v2 capabilities")
    for name in ("ps", "pstree", "inspect", "context"):
        query = sub.add_parser(name, help="query a JSONL event log")
        query.add_argument("events", type=Path)
        if name == "inspect":
            query.add_argument("id")
    return parser


def goal_workflow(args, *, check_model=True):
    if check_model:
        model_settings()
    goal = task_goal({"goal": args.goal})
    if len(args.context_file) > MAX_BLOCKS:
        raise ValueError(f"goal accepts at most {MAX_BLOCKS} context files")
    context = []
    remaining = 64 * 1024
    for path in args.context_file:
        label = f"File: {path.name}\n".encode("utf-8")
        remaining -= len(label)
        if remaining < 0:
            raise ValueError("goal context exceeds 64 KiB")
        with path.open("rb") as stream:
            data = stream.read(remaining + 1)
        if len(data) > remaining:
            raise ValueError("goal context exceeds 64 KiB")
        remaining -= len(data)
        context.append((label + data).decode("utf-8"))
    planner = {"goal": goal}
    if args.tools is not None:
        tools = json.loads(args.tools.read_text(encoding="utf-8"))
        if not isinstance(tools, dict) or not tools:
            raise ValueError("--tools requires a nonempty JSON object")
        for name, definition in tools.items():
            workspace = definition.get("workspace") if isinstance(definition, dict) else None
            if not isinstance(workspace, str) or not workspace.strip():
                raise ValueError(f"{name}: missing tool workspace")
            definition["workspace"] = str((args.tools.parent / workspace).resolve(strict=True))
        planner["tools"] = tools
    return [{"id": "planner", "op": "delegate", "args": planner, "timeout": args.timeout}], context


def replay(path):
    agents = {}
    contexts = []
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                if not line.endswith("\n"):
                    break
                raise
            kind = event["event"]
            if kind == "context":
                contexts.append(event)
            if kind == "spawn":
                agents[event["id"]] = {
                    **event, "pid": None, "attempt": 0, "worker_exits": [], "limits": None,
                }
            if "id" not in event:
                continue
            agent = agents[event["id"]]
            if kind == "state":
                agent.update(state=event["state"], attempt=event["attempt"], error=event.get("error"))
                if "result" in event:
                    agent["result"] = event["result"]
            elif kind == "worker_start":
                agent["pid"] = event["pid"]
            elif kind == "worker_limits":
                agent["limits"] = event["limits"]
            elif kind == "worker_exit":
                agent["pid"] = None
                agent["worker_exits"].append(event)
    return agents, contexts


def show_tree(agents, parent=None, depth=0):
    for agent in agents.values():
        if agent["parent"] == parent:
            deps = agent.get("deps") or []
            suffix = f" (deps: {', '.join(deps)})" if deps else ""
            print(f"{'  ' * depth}{agent['id']} [{agent['state']}]{suffix}")
            show_tree(agents, agent["id"], depth + 1)


def show(data):
    print(json.dumps(data, indent=2, ensure_ascii=False))


def main():
    parser = options()
    args = parser.parse_args()
    try:
        if args.command == "doctor":
            show(doctor())
        elif args.command in ("run", "goal"):
            channels = []
            if args.command == "run":
                workflow = read_workflow(args.workflow)
                validate_workflow(workflow, args.memory_mib)
                tasks, context = workflow["tasks"], workflow.get("context", [])
                channels = workflow.get("channels", [])
            else:
                tasks, context = goal_workflow(args)
            with args.events.open("x", encoding="utf-8") if args.events else nullcontext() as log:
                journal = Journal(log, live=args.live)
                peer_wait = args.peer_wait if args.command == "run" else None
                runtime = Runtime(journal, workers=args.workers, memory_mib=args.memory_mib,
                                  model_slots=args.model_slots, policy=args.policy,
                                  compress=not args.no_compression, cgroup_root=args.cgroup_root,
                                  pressure_threshold=args.memory_pressure, peer_wait=peer_wait)
                workflow = str(args.workflow) if args.command == "run" else None
                journal.emit("run", workflow=workflow, system=doctor(args.cgroup_root), policy=args.policy,
                             workers=args.workers, memory_mib=args.memory_mib, model_slots=args.model_slots,
                             peer_wait=runtime.peer_wait,
                             cgroup_root=str(args.cgroup_root) if args.cgroup_root else None)
                summary = asyncio.run(runtime.run(tasks, context, channels=channels))
                journal.emit("complete", counts=summary["counts"])
            failed = any(kind != "SUCCEEDED" for kind in summary["counts"])
            if args.command == "goal" and not failed:
                print(summary["states"]["planner.summary"]["result"]["text"])
            else:
                show(summary)
            return int(failed)
        else:
            agents, contexts = replay(args.events)
            if args.command == "ps":
                print(f"{'ID':<24} {'STATE':<12} {'ATTEMPT':>7} {'PID':>8}")
                for item in agents.values():
                    print(f"{item['id']:<24} {item['state']:<12} "
                          f"{item['attempt']:>7} {str(item['pid'] or '-'):>8}")
            elif args.command == "pstree":
                show_tree(agents)
            elif args.command == "inspect":
                if args.id not in agents:
                    raise ValueError(f"unknown Agent {args.id!r}")
                show(agents[args.id])
            else:
                show(contexts[-1] if contexts else {"block_references": 0, "unique_blocks": 0,
                                                    "logical_bytes_with_independent_copies": 0,
                                                    "unique_logical_bytes": 0, "stored_payload_bytes": 0})
    except (OSError, ValueError) as error:
        parser.exit(2, f"agentos: {error}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
