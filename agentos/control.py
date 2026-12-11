"""Agentctl client for the local AgentOS control socket."""

import argparse
import json
from pathlib import Path
import socket

from .daemon import MAX_LINE, dumps, socket_path


def query(path, request):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.connect(str(path))
        peer.sendall((dumps(request) + "\n").encode("utf-8"))
        with peer.makefile("rb") as reply:
            while line := reply.readline(MAX_LINE + 1):
                if len(line) > MAX_LINE:
                    raise ValueError("daemon response is too large")
                row = json.loads(line)
                if "event" in row:
                    yield row["event"]
                elif row.get("ok"):
                    if "result" in row:
                        yield row["result"]
                    return
                else:
                    raise ValueError(row.get("error", "daemon rejected the request"))
            raise ValueError("daemon disconnected before completing the request")


def tree(agents, parent=None, depth=0):
    for agent in agents:
        if agent["parent"] == parent:
            print(f"{'  ' * depth}{agent['id']} [{agent['state']}]")
            tree(agents, agent["id"], depth + 1)


def main():
    parser = argparse.ArgumentParser(prog="agentctl")
    parser.add_argument("--socket", type=Path, default=socket_path())
    sub = parser.add_subparsers(dest="op", required=True)
    submit = sub.add_parser("submit")
    submit.add_argument("file", type=Path)
    submit.add_argument("--workers", type=int)
    submit.add_argument("--model-slots", type=int)
    submit.add_argument("--policy", choices=("fifo", "aware"), default="aware")
    submit.add_argument("--token-budget", type=int)
    submit.add_argument("--wall-seconds", type=int)
    for op in ("ps", "pstree", "watch", "inspect", "pause", "resume", "kill", "reprioritize"):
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
    args = parser.parse_args()
    request = vars(args).copy()
    request.pop("socket")
    try:
        if args.op == "submit":
            request["workflow"] = json.loads(request.pop("file").read_text(encoding="utf-8"))
        for item in query(args.socket, request):
            if args.op == "pstree":
                tree(item)
            else:
                print(json.dumps(item, ensure_ascii=False, indent=None if args.op == "watch" else 2), flush=True)
    except (OSError, ValueError) as error:
        parser.exit(2, f"agentctl: {error}\n")
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
