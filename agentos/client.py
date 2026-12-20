"""Small synchronous Python client. Each call owns one local connection."""
import json
from pathlib import Path
import socket

from .daemon import MAX_LINE, dumps, socket_path


def query(path, request, *, timeout=None):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(timeout)
        try:
            peer.connect(str(path))
        except (FileNotFoundError, ConnectionRefusedError) as error:
            raise ConnectionError(f"no AgentOS service at {path}. Start agentosd or check --socket") from error
        packet = (dumps(request) + "\n").encode("utf-8")
        if len(packet) > MAX_LINE:
            raise ValueError("daemon request is too large")
        peer.sendall(packet)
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


class Client:
    def __init__(self, path=None):
        self.path = Path(path) if path else socket_path()

    def request(self, op, *, timeout=15, **fields):
        return next(query(self.path, {**fields, "op": op}, timeout=timeout))

    def status(self):
        return self.request("status")

    def validate(self, workflow, **options):
        return self.request("validate", workflow=workflow, **options)

    def submit(self, workflow, **options):
        return self.request("submit", workflow=workflow, **options)["id"]

    def events(self, workflow_id, after=0):
        return query(self.path, {"op": "watch", "workflow_id": workflow_id, "after": after})

    def wait(self, workflow_id, timeout=None):
        """Wait for a terminal outcome. A client timeout leaves the job running."""
        return self.request("wait", workflow_id=workflow_id, timeout=timeout)

    def result(self, workflow_id):
        return self.request("result", workflow_id=workflow_id)

    def cancel(self, workflow_id):
        return self.request("cancel", workflow_id=workflow_id)

    def run(self, workflow, **options):
        return self.wait(self.submit(workflow, **options))
