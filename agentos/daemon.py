"""User-local AgentOS scheduler service with SQLite WAL checkpoints."""

import argparse
import asyncio
from contextlib import ExitStack, contextmanager
import fcntl
import json
import os
from pathlib import Path
import signal
import sqlite3
import stat
import time
import uuid

from .resources import Cgroups, delegated_service_root, doctor
from .runtime import (Capacity, Journal, PEER_WAIT_POLICIES, POLICIES, Runtime, TERMINAL,
                      resolve_peer_wait, validate_workflow)


MAX_LINE = 64 * 1024 * 1024
DONE = {"SUCCEEDED", "FAILED", "CANCELLED"}


def state_dir():
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "agentos"


def socket_path():
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    return (Path(runtime) / "agentos" if runtime else state_dir()) / "control.sock"


def dumps(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


@contextmanager
def exclusive(path):
    try:
        with path.open("a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
    except BlockingIOError as error:
        raise ValueError(f"another AgentOS instance owns {path}") from error


def normalize_wait_options(options):
    # Old databases can store implicit defaults or the legacy boolean alias.
    mode = resolve_peer_wait(options["policy"], options.get("peer_wait"), options.get("yield_on_receive"))
    return {**options, "peer_wait": mode, "yield_on_receive": mode == "always"}


class Database:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS workflows (
                id TEXT PRIMARY KEY, created REAL NOT NULL, status TEXT NOT NULL,
                workflow TEXT NOT NULL, options TEXT NOT NULL, snapshot TEXT,
                result TEXT, error TEXT
            );
            CREATE TABLE IF NOT EXISTS events (
                workflow_id TEXT NOT NULL, seq INTEGER NOT NULL, data TEXT NOT NULL,
                PRIMARY KEY (workflow_id, seq)
            );
            CREATE TABLE IF NOT EXISTS submission_keys (
                request_id TEXT PRIMARY KEY,
                workflow_id TEXT NOT NULL REFERENCES workflows(id)
            );
        """)

    def prior_submission(self, request_id, workflow, options):
        row = self.db.execute("SELECT workflow_id FROM submission_keys WHERE request_id=?", (request_id,)).fetchone()
        if not row:
            return None
        previous = self.fetch(row["workflow_id"])
        previous_options = normalize_wait_options(json.loads(previous["options"]))
        if json.loads(previous["workflow"]) != workflow or previous_options != options:
            raise ValueError("request ID was already used for a different workflow or budget")
        return {"id": previous["id"], "status": previous["status"], "reused": True}

    @contextmanager
    def submission(self, workflow, options, request_id=None):
        key = uuid.uuid4().hex[:16]
        with self.db:
            self.db.execute("INSERT INTO workflows VALUES (?, ?, 'QUEUED', ?, ?, NULL, NULL, NULL)",
                            (key, time.time(), dumps(workflow), dumps(options)))
            if request_id is not None:
                self.db.execute("INSERT INTO submission_keys VALUES (?, ?)", (request_id, key))
            # Keep both inserts uncommitted until synchronous startup succeeds.
            yield key

    def fetch(self, key):
        row = self.db.execute("SELECT * FROM workflows WHERE id=?", (key,)).fetchone()
        if row is None:
            raise ValueError(f"unknown workflow {key!r}")
        return row

    def pending(self):
        return self.db.execute("SELECT id FROM workflows WHERE status IN ('QUEUED','RUNNING','CANCELLING') ORDER BY created")

    def outcome(self, key):
        row = self.fetch(key)
        return {"id": key, "status": row["status"], "error": row["error"],
                "result": json.loads(row["result"]) if row["result"] else None}

    def events(self, key, after, limit=128):
        return [json.loads(row[0]) for row in self.db.execute(
            "SELECT data FROM events WHERE workflow_id=? AND seq>? ORDER BY seq LIMIT ?", (key, after, limit)
        )]

    def save(self, key, snapshot, events, *, status, result=None, error=None):
        with self.db:
            self.db.executemany("INSERT INTO events VALUES (?, ?, ?)",
                                [(key, event["seq"], dumps(event)) for event in events])
            self.db.execute("""UPDATE workflows SET
                status=CASE WHEN status='CANCELLING' AND ?='RUNNING' THEN status ELSE ? END,
                snapshot=?,result=?,error=? WHERE id=?""", (
                status, status, dumps(snapshot), dumps(result) if result is not None else None, error, key,
            ))


class DurableJournal(Journal):
    def __init__(self, database, key):
        super().__init__()
        self.database = database
        self.key = key
        self.pending = []
        row = database.db.execute("SELECT seq,data FROM events WHERE workflow_id=? ORDER BY seq DESC LIMIT 1",
                                  (key,)).fetchone()
        if row:
            self.seq = row["seq"]
            self.start -= json.loads(row["data"])["elapsed_ms"] / 1000
        self.started = False

    def emit(self, event, **values):
        row = super().emit(event, **values)
        self.pending.append(row)
        return row

    def checkpoint(self, snapshot, status="RUNNING", result=None, error=None):
        if self.pending or not self.started or status != "RUNNING":
            self.database.save(self.key, snapshot, self.pending, status=status, result=result, error=error)
            self.pending.clear()
            self.started = True


class Service:
    def __init__(self, database, options, backends=None):
        self.db = database
        self.options = options
        self.backends = backends
        self.active = {}
        self.jobs = {}
        self.capacity = Capacity(options.workers, options.memory_mib, options.model_slots)

    def start(self, key):
        row = self.db.fetch(key)
        workflow, options = json.loads(row["workflow"]), json.loads(row["options"])
        journal = DurableJournal(self.db, key)
        previous_usage = self.db.db.execute(
            "SELECT json_extract(data,'$.workflow_tokens') FROM events WHERE workflow_id=? "
            "AND json_extract(data,'$.event')='model_usage' ORDER BY seq DESC LIMIT 1", (key,),
        ).fetchone()
        runtime = Runtime(journal, workers=options["workers"], memory_mib=self.options.memory_mib,
                          model_slots=options["model_slots"], policy=options["policy"],
                          compress=not self.options.no_compression, pressure_threshold=self.options.memory_pressure,
                          cgroup_root=self.options.cgroup_root, capacity=self.capacity,
                          checkpoint=journal.checkpoint, backends=self.backends, token_budget=options.get("token_budget"),
                          used_tokens=(previous_usage[0] or 0) if previous_usage else 0,
                          yield_on_receive=options.get("yield_on_receive", False), peer_wait=options.get("peer_wait"))
        loop = asyncio.get_running_loop()
        job = loop.create_task(self.run(key, runtime, row, workflow, options))
        self.active[key] = runtime
        self.jobs[key] = job
        job.add_done_callback(lambda _: self.jobs.pop(key, None))

    def cancel(self, key):
        row = self.db.fetch(key)
        if row["status"] in DONE or row["status"] == "CANCELLING":
            return {"id": key, "status": row["status"]}
        with self.db.db:
            self.db.db.execute("UPDATE workflows SET status='CANCELLING' WHERE id=?", (key,))
        # A task that has not started yet must enter run() to close its record.
        if self.active[key].agents:
            self.jobs[key].cancel()
        return {"id": key, "status": "CANCELLING"}

    def status(self):
        from .model import model_settings
        try:
            model = model_settings()[1]
        except (OSError, ValueError):
            model = None
        root = self.options.cgroup_root
        system = doctor(root)
        sandbox = bool(root and system["cgroup_root"]["sandbox_ready"])
        active = self.capacity.active.values()
        return {"pid": os.getpid(), "active_workflows": len(self.active),
                "workers": self.capacity.workers, "busy_workers": len(self.capacity.active),
                "memory_mib": self.capacity.memory_mib, "reserved_mib": sum(a.memory_mib for a in active),
                "model_slots": self.capacity.model_slots, "model": model, "sandbox_configured": sandbox,
                "adaptive": self.capacity.adaptive.status if self.capacity.adaptive else None,
                "system": system}

    def top(self):
        from collections import Counter

        rows = []
        for key, runtime in self.active.items():
            rows.append({"id": key, "policy": runtime.policy, "peer_wait": runtime.peer_wait,
                         "states": dict(Counter(a.state for a in runtime.agents.values())),
                         "tokens": runtime.used_tokens, "workers": len(runtime.active),
                         "reserved_mib": sum(runtime.agents[k].task.memory_mib for k in runtime.active)})
        return {"status": self.status(), "workflows": rows}

    async def run(self, key, runtime, row, workflow, options):
        journal = runtime.journal
        try:
            if row["status"] in ("RUNNING", "CANCELLING"):
                await self.clean_interrupted_groups(key)
                journal.emit("recovered")
            if self.db.fetch(key)["status"] == "CANCELLING":
                raise asyncio.CancelledError
            remaining = options.get("wall_seconds")
            if remaining is not None:
                remaining = max(0.0, remaining - (time.time() - row["created"]))
            result = await asyncio.wait_for(runtime.run(
                workflow["tasks"], workflow.get("context", []),
                json.loads(row["snapshot"]) if row["snapshot"] else None,
                channels=workflow.get("channels", []),
            ), remaining)
            status = "SUCCEEDED" if set(result["counts"]) <= {"SUCCEEDED"} else "FAILED"
            journal.emit("complete", counts=result["counts"], status=status)
            journal.checkpoint(runtime.snapshot(), status, result)
        except asyncio.CancelledError:
            if self.db.fetch(key)["status"] != "CANCELLING":
                raise
            detail = "workflow cancelled by operator"
            runtime.cancel_unfinished(detail)
            snapshot = runtime.snapshot() or json.loads(row["snapshot"] or "[]")
            for item in snapshot:
                item.pop("ipc", None)
                if item["state"] not in TERMINAL:
                    item.update(state="CANCELLED", error=detail)
            journal.emit("complete", status="CANCELLED", error=detail)
            journal.checkpoint(snapshot, "CANCELLED", error=detail)
        except Exception as error:
            detail = "workflow wall-time budget exhausted" if isinstance(error, asyncio.TimeoutError) else str(error)
            if isinstance(error, asyncio.TimeoutError):
                runtime.cancel_unfinished(detail)
            journal.emit("workflow_error", error=detail)
            journal.checkpoint(runtime.snapshot(), "FAILED", error=detail)
        finally:
            self.active.pop(key, None)

    async def clean_interrupted_groups(self, key):
        if not self.options.cgroup_root:
            return
        root = self.options.cgroup_root.resolve()
        groups = {}
        for row in self.db.db.execute("SELECT data FROM events WHERE workflow_id=? ORDER BY seq", (key,)):
            event = json.loads(row["data"])
            if event["event"] == "worker_start" and event.get("cgroup_path"):
                groups[event["id"]] = Path(event["cgroup_path"]).resolve()
            elif event["event"] == "worker_exit":
                groups.pop(event["id"], None)
        for group in groups.values():
            if group.parent == root and group.name.startswith("agentos-") and group.is_dir():
                Cgroups.kill(group)
                for _ in range(20):
                    try:
                        Cgroups.release(group)
                        break
                    except OSError:
                        await asyncio.sleep(0.05)
                if group.exists():
                    raise RuntimeError(f"interrupted cgroup did not drain: {group}")

    def submit(self, request, *, validate_only=False):
        workflow = request.get("workflow")
        validate_workflow(workflow, self.options.memory_mib)
        options = {"workers": request.get("workers"), "model_slots": request.get("model_slots"),
                   "policy": request.get("policy", "aware"), "token_budget": request.get("token_budget"),
                   "wall_seconds": request.get("wall_seconds"),
                   "yield_on_receive": request.get("yield_on_receive", False), "peer_wait": request.get("peer_wait")}
        if options["workers"] is None:
            options["workers"] = self.options.per_workflow_workers
        if options["model_slots"] is None:
            options["model_slots"] = self.options.model_slots
        for name in ("workers", "model_slots"):
            if type(options[name]) is not int or not 1 <= options[name] <= getattr(self.options, name):
                raise ValueError(f"{name} is outside the daemon capacity")
        if options["policy"] not in POLICIES:
            raise ValueError("unknown scheduling policy")
        if type(options["yield_on_receive"]) is not bool:
            raise ValueError("yield_on_receive must be a boolean")
        if options["peer_wait"] is not None and options["peer_wait"] not in PEER_WAIT_POLICIES:
            raise ValueError("unknown peer wait policy")
        options = normalize_wait_options(options)
        for name in ("token_budget", "wall_seconds"):
            if options[name] is not None and (type(options[name]) is not int or options[name] < 1):
                raise ValueError(f"{name} must be a positive integer")
        request_id = request.get("request_id")
        if request_id is not None:
            if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 128:
                raise ValueError("request_id must be a nonempty string of up to 128 characters")
            previous = self.db.prior_submission(request_id, workflow, options)
            if previous and not validate_only:
                return previous
        if validate_only:
            return {"valid": True, "tasks": len(workflow["tasks"]), "options": options}
        if len(self.active) >= 128:
            raise ValueError("workflow submission queue is full")
        key = None
        try:
            with self.db.submission(workflow, options, request_id) as key:
                self.start(key)
        except Exception:
            # A failed commit must also discard the job before the loop runs it.
            if key is not None:
                self.active.pop(key, None)
                job = self.jobs.pop(key, None)
                if job is not None:
                    job.cancel()
            raise
        return {"id": key, "status": "QUEUED"}

    def agents(self, key):
        row = self.db.fetch(key)
        runtime = self.active.get(key)
        agents = runtime.snapshot() if runtime else json.loads(row["snapshot"] or "[]")
        return [{"id": item["spec"]["id"], "pid": runtime.agents[item["spec"]["id"]].pid if runtime else None,
                 **item} for item in agents]

    async def request(self, reader, writer):
        async def send(value):
            writer.write((dumps(value) + "\n").encode("utf-8"))
            await asyncio.wait_for(writer.drain(), 5)

        try:
            line = await asyncio.wait_for(reader.readline(), 10)
            if not line:
                return
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ValueError("request must be a JSON object")
            action = request.get("op")
            key = request.get("workflow_id")
            if action == "watch":
                self.db.fetch(key)
                after = request.get("after", 0)
                if type(after) is not int or after < 0:
                    raise ValueError("after must be a nonnegative event sequence number")
                while True:
                    batch = self.db.events(key, after)
                    for event in batch:
                        await send({"event": event})
                        after = event["seq"]
                    if batch:
                        continue
                    if self.db.fetch(key)["status"] in DONE:
                        await send({"ok": True})
                        break
                    if reader.at_eof():
                        break
                    await asyncio.sleep(0.1)
                return
            if action in ("submit", "validate"):
                result = self.submit(request, validate_only=action == "validate")
            elif action == "status":
                result = self.status()
            elif action == "top":
                result = self.top()
            elif action == "cancel":
                result = self.cancel(key)
            elif action in ("result", "wait"):
                self.db.fetch(key)
                job = self.jobs.get(key)
                if action == "wait" and job:
                    # A disconnected client must not cancel shared work.
                    while not job.done():
                        if reader.at_eof():
                            return
                        await asyncio.wait([job], timeout=1)
                result = self.db.outcome(key)
            elif action == "ps" and not key:
                result = [dict(row) for row in self.db.db.execute(
                    "SELECT id,status,created,error FROM workflows ORDER BY created DESC LIMIT 128"
                )]
            elif action in ("ps", "pstree", "inspect"):
                result = self.agents(key)
                if action == "inspect":
                    result = next((item for item in result if item["id"] == request.get("task_id")), None)
                    if result is None:
                        raise ValueError("Agent does not exist")
            elif action in ("pause", "resume", "kill", "reprioritize"):
                if key not in self.active:
                    raise ValueError("workflow is not running")
                state = await self.active[key].control(action, request.get("task_id"), request.get("priority"))
                result = {"state": state}
            else:
                raise ValueError("unknown control operation")
            await send({"ok": True, "result": result})
        except (ValueError, TypeError, OSError, sqlite3.Error, asyncio.TimeoutError) as error:
            try:
                await send({"ok": False, "error": str(error)})
            except (OSError, asyncio.TimeoutError):
                pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass


def private_directory(path):
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    info = path.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise ValueError(f"state/socket directory must be private and owned by this user: {path}")


async def serve(args):
    os.umask(0o077)
    private_directory(args.socket.parent)
    private_directory(args.database.parent)
    with ExitStack() as stack:
        stack.enter_context(exclusive(args.socket.with_suffix(".lock")))
        stack.enter_context(exclusive(args.database.with_suffix(".lock")))
        try:
            if not stat.S_ISSOCK(args.socket.lstat().st_mode):
                raise ValueError(f"socket path is already occupied: {args.socket}")
            args.socket.unlink()
        except FileNotFoundError:
            pass
        database = Database(args.database)
        stack.callback(database.db.close)
        from .prefix import BackendPool

        backends = BackendPool.from_environment()
        service = Service(database, args, backends)
        server = await asyncio.start_unix_server(service.request, str(args.socket), limit=MAX_LINE)
        args.socket.chmod(0o600)
        stop = asyncio.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            asyncio.get_running_loop().add_signal_handler(sig, stop.set)
        print(f"agentosd listening on {args.socket}", flush=True)
        for row in list(database.pending()):
            service.start(row["id"])
        try:
            async with server:
                await stop.wait()
        finally:
            for job in service.jobs.values():
                job.cancel()
            await asyncio.gather(*service.jobs.values(), return_exceptions=True)
            args.socket.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(prog="agentosd")
    parser.add_argument("--socket", type=Path, default=socket_path())
    parser.add_argument("--database", type=Path, default=state_dir() / "checkpoints.sqlite3")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--per-workflow-workers", type=int)
    parser.add_argument("--model-slots", type=int)
    parser.add_argument("--memory-mib", type=int, default=768)
    parser.add_argument("--memory-pressure", type=float, default=10.0, metavar="PERCENT",
                        help="PSI some avg10 threshold for CPU, memory and I/O (default: 10)")
    parser.add_argument("--no-compression", action="store_true", help="keep context blocks uncompressed")
    parser.add_argument("--cgroup-root", type=Path, default=os.environ.get("AGENTOS_CGROUP_ROOT"))
    parser.add_argument("--systemd", action="store_true", help="use agentos.service's delegated cgroup")
    args = parser.parse_args()
    if args.per_workflow_workers is None:
        args.per_workflow_workers = min(2, args.workers)
    if args.model_slots is None:
        args.model_slots = min(2, args.workers)
    if (not 1 <= args.per_workflow_workers <= args.workers or not 1 <= args.model_slots <= args.workers
            or args.memory_mib < 32):
        parser.error("invalid daemon capacity")
    if not 0 <= args.memory_pressure <= 100:
        parser.error("--memory-pressure must be in [0, 100]")
    try:
        if args.systemd:
            args.cgroup_root = delegated_service_root()
        if args.cgroup_root is not None:
            Cgroups(args.cgroup_root)
        asyncio.run(serve(args))
    except (ValueError, OSError, sqlite3.Error) as error:
        parser.exit(2, f"agentosd: {error}\n")


if __name__ == "__main__":
    main()
