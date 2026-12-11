"""Dependency scheduler, Agent control blocks, and worker lifecycle."""

import asyncio
from collections import Counter, deque
from dataclasses import dataclass, field, replace
import json
import os
from pathlib import Path
import signal
import socket
import sys
import time

from .context import ContextStore, receive_packet, send_packet
from .model import MODEL_OPERATIONS, task_goal
from .resources import Cgroups, pressure
from .workload import OPERATIONS


TERMINAL = {"SUCCEEDED", "FAILED", "SKIPPED"}
TRANSITIONS = {
    "WAITING": {"READY", "SKIPPED"},
    "READY": {"RUNNING"},
    "RUNNING": {"READY", "SUCCEEDED", "FAILED"},
}


@dataclass(frozen=True)
class Task:
    id: str
    op: str
    deps: list = field(default_factory=list)
    args: dict = field(default_factory=dict)
    append: list = field(default_factory=list)
    replace: dict = field(default_factory=dict)
    resource: str = "tool"
    cpu_seconds: int = 2
    cpu_percent: int = 100
    memory_mib: int = 96
    timeout: float = 5.0
    retries: int = 0
    priority: int = 0
    context_indices: list | None = None


def task(raw):
    if not isinstance(raw, dict):
        raise ValueError("each task must be an object")
    try:
        spec = Task(**raw)
    except TypeError as error:
        raise ValueError(str(error)) from error
    if not isinstance(spec.id, str) or not spec.id or len(spec.id) > 100:
        raise ValueError("task id must have 1 to 100 characters")
    if not isinstance(spec.op, str) or spec.op not in OPERATIONS:
        raise ValueError(f"{spec.id}: unknown operation {spec.op!r}")
    if spec.resource not in ("tool", "model"):
        raise ValueError(f"{spec.id}: invalid resource class")
    bounds = {
        "cpu_seconds": (1, 600),
        "cpu_percent": (1, 100),
        "memory_mib": (32, 4096),
        "retries": (0, 5),
        "priority": (-10, 10),
    }
    for name, (low, high) in bounds.items():
        value = getattr(spec, name)
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{spec.id}: {name} must be an integer in [{low}, {high}]")
    if type(spec.timeout) not in (int, float) or not 0.05 <= spec.timeout <= 600:
        raise ValueError(f"{spec.id}: timeout must be in [0.05, 600]")
    for name in ("deps", "append"):
        value = getattr(spec, name)
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            raise ValueError(f"{spec.id}: {name} must be a list of strings")
    if len(set(spec.deps)) != len(spec.deps):
        raise ValueError(f"{spec.id}: duplicate dependencies")
    if not isinstance(spec.args, dict) or not isinstance(spec.replace, dict):
        raise ValueError(f"{spec.id}: args and replace must be objects")
    if any(not isinstance(value, str) for value in spec.replace.values()):
        raise ValueError(f"{spec.id}: replacement blocks must be strings")
    indices = spec.context_indices
    if indices is not None and (
        not isinstance(indices, list) or any(type(index) is not int or index < 0 for index in indices)
        or len(set(indices)) != len(indices)
    ):
        raise ValueError(f"{spec.id}: context_indices must contain unique nonnegative integers")
    if spec.op in MODEL_OPERATIONS:
        task_goal(spec.args)
        if spec.op == "delegate" and len(spec.id) > 100 - len(".summary"):
            raise ValueError(f"{spec.id}: delegate id is too long for child task names")
        spec = replace(spec, resource="model")
    return spec


@dataclass
class Agent:
    task: Task
    parent: str | None
    context: tuple
    state: str = "WAITING"
    pid: int | None = None
    attempts: int = 0
    ready_at: float = 0.0
    result: object = None
    error: str | None = None


class WorkerFailure(Exception):
    pass


class Journal:
    def __init__(self, stream=None, *, live=False):
        self.stream = stream
        self.live = live
        self.start = time.monotonic()
        self.seq = 0

    def emit(self, event, **values):
        self.seq += 1
        row = {"seq": self.seq, "elapsed_ms": round((time.monotonic() - self.start) * 1000, 3),
               "event": event, **values}
        if self.stream:
            print(json.dumps(row, ensure_ascii=False), file=self.stream, flush=True)
        if self.live and event in {"spawn", "state", "worker_limits", "worker_exit"}:
            label = " ".join(f"{key}={row[key]}" for key in
                             ("id", "state", "pid", "attempt", "returncode", "error") if key in row)
            print(f"[{row['elapsed_ms']:8.1f} ms] {event:14} {label}", file=sys.stderr, flush=True)


class Runtime:
    def __init__(self, journal, *, workers, memory_mib, model_slots, policy, compress,
                 cgroup_root=None, pressure_threshold=10.0):
        self.journal = journal
        self.workers = workers
        self.memory_mib = memory_mib
        self.model_slots = model_slots
        self.policy = policy
        self.pressure_threshold = pressure_threshold
        self.cgroups = Cgroups(cgroup_root)
        self.store = ContextStore(compress=compress)
        self.agents = {}
        self.ready = deque()
        self.active = {}
        self.last_context = set()
        self.peak_context = self.store.stats([])

    def register(self, batch, parent=None, common=()):
        specs = [task(raw) for raw in batch]
        ids = {spec.id for spec in specs}
        if len(ids) != len(specs) or ids & self.agents.keys():
            raise ValueError("duplicate task id")
        if len(self.agents) + len(specs) > 1024:
            raise ValueError("workflow exceeds 1024 tasks")
        graph = {}
        for index, spec in enumerate(specs):
            deps = list(spec.deps)
            if parent and parent.task.id not in deps:
                deps.append(parent.task.id)
            unknown = set(deps) - ids - self.agents.keys()
            if unknown:
                raise ValueError(f"{spec.id}: unknown dependencies {sorted(unknown)}")
            if spec.memory_mib > self.memory_mib:
                raise ValueError(f"{spec.id}: task exceeds the runtime memory admission budget")
            graph[spec.id] = set(deps) & ids
            specs[index] = replace(spec, deps=deps)
        remaining = set(ids)
        while remaining:
            satisfied = {key for key in remaining if not graph[key] & remaining}
            if not satisfied:
                raise ValueError(f"dependency cycle involving {sorted(remaining)}")
            remaining -= satisfied
        inherited = parent.context if parent else common
        agents = []
        for spec in specs:
            selected = inherited
            if spec.context_indices is not None:
                if any(index >= len(inherited) for index in spec.context_indices):
                    raise ValueError(f"{spec.id}: context index out of range")
                selected = tuple(inherited[index] for index in spec.context_indices)
            context = self.store.fork(selected, append=spec.append, replace=spec.replace)
            agents.append(Agent(spec, parent.task.id if parent else None, context))
        for agent in agents:
            spec = agent.task
            self.agents[spec.id] = agent
            self.journal.emit("spawn", id=spec.id, parent=agent.parent, deps=spec.deps,
                              op=spec.op, resource=spec.resource, state=agent.state,
                              context_blocks=len(agent.context), context_indices=spec.context_indices,
                              budget={name: getattr(spec, name) for name in
                                      ("cpu_seconds", "cpu_percent", "memory_mib", "timeout", "retries")})
        self.track_context()

    def track_context(self):
        stats = self.store.stats(agent.context for agent in self.agents.values()
                                 if agent.state not in TERMINAL)
        if stats["logical_bytes_with_independent_copies"] > self.peak_context["logical_bytes_with_independent_copies"]:
            self.peak_context = stats
            self.journal.emit("context", **stats)

    def transition(self, agent, state, **details):
        previous = agent.state
        if state not in TRANSITIONS.get(previous, ()):
            raise RuntimeError(f"illegal transition {previous} -> {state}")
        agent.state = state
        if state == "READY":
            agent.ready_at = time.monotonic()
            self.ready.append(agent.task.id)
        if state in TERMINAL:
            agent.context = ()
        self.journal.emit("state", id=agent.task.id, previous=previous, state=state,
                          attempt=agent.attempts, **details)

    def wake(self):
        changed = True
        while changed:
            changed = False
            for agent in self.agents.values():
                if agent.state != "WAITING":
                    continue
                deps = [self.agents[dep] for dep in agent.task.deps]
                failures = [dep.task.id for dep in deps if dep.state in {"FAILED", "SKIPPED"}]
                if failures:
                    agent.error = f"dependency failed: {', '.join(failures)}"
                    self.transition(agent, "SKIPPED", error=agent.error)
                    changed = True
                elif all(dep.state == "SUCCEEDED" for dep in deps):
                    self.transition(agent, "READY")

    def choose(self):
        if not self.ready or len(self.active) >= self.workers:
            return None
        psi = pressure() if self.policy == "aware" else {}
        if self.active and psi.get("memory", 0.0) >= self.pressure_threshold:
            return None
        active = [self.agents[key].task for key in self.active]
        reserved = sum(spec.memory_mib for spec in active)
        model_count = sum(spec.resource == "model" for spec in active)
        candidates = [self.agents[key] for key in self.ready
                      if self.agents[key].task.memory_mib + reserved <= self.memory_mib
                      and (self.agents[key].task.resource != "model" or model_count < self.model_slots)]
        if not candidates:
            return None
        now = time.monotonic()

        def rank(agent):
            waiting = now - agent.ready_at
            if waiting >= 1:
                return (1, waiting)
            shared_bytes = sum(block.stored_bytes for block in agent.context
                               if block.fd in self.last_context)
            dependents = sum(agent.task.id in other.task.deps for other in self.agents.values()
                             if other.state == "WAITING")
            return (0, 4 * agent.task.priority + 2 * dependents
                    + min(shared_bytes / 4096, 4) + waiting)

        chosen = candidates[0] if self.policy == "fifo" else max(candidates, key=rank)
        self.ready.remove(chosen.task.id)
        self.last_context = set(block.fd for block in chosen.context)
        self.journal.emit("dispatch", id=chosen.task.id, policy=self.policy,
                          queue_ms=round((now - chosen.ready_at) * 1000, 3),
                          active=len(active), reserved_mib=reserved + chosen.task.memory_mib,
                          model_slots_used=model_count + (chosen.task.resource == "model"),
                          pressure_avg10=psi)
        return chosen

    async def run(self, raw, context=()):
        with self.store:
            self.register(raw, common=self.store.fork(append=context))
            try:
                while True:
                    self.wake()
                    alive = [a.context for a in self.agents.values() if a.state not in TERMINAL]
                    self.store.collect(alive)
                    self.last_context.intersection_update(block.fd for ctx in alive for block in ctx)
                    while (agent := self.choose()) is not None:
                        agent.attempts += 1
                        self.transition(agent, "RUNNING")
                        self.active[agent.task.id] = asyncio.create_task(self.execute(agent))
                    if not self.active:
                        if any(a.state not in TERMINAL for a in self.agents.values()):
                            raise RuntimeError("no progress with unfinished tasks")
                        break
                    await asyncio.wait(self.active.values(), return_when=asyncio.FIRST_COMPLETED)
                    for key, future in list(self.active.items()):
                        if future.done():
                            del self.active[key]
                            self.finish(self.agents[key], future)
            finally:
                for future in self.active.values():
                    future.cancel()
                await asyncio.gather(*self.active.values(), return_exceptions=True)
        states = {key: {"state": a.state, "attempts": a.attempts, "error": a.error, "result": a.result}
                  for key, a in self.agents.items()}
        return {"policy": self.policy, "states": states,
                "counts": dict(Counter(a.state for a in self.agents.values())),
                "peak_context": self.peak_context}

    def finish(self, agent, future):
        try:
            reply = future.result()
            if reply.get("spawn"):
                self.register(reply["spawn"], parent=agent)
            agent.result = reply.get("result")
        except (WorkerFailure, OSError, asyncio.TimeoutError, ValueError) as error:
            agent.error = str(error) or type(error).__name__
            state = "READY" if agent.attempts <= agent.task.retries else "FAILED"
            self.transition(agent, state, error=agent.error)
        else:
            agent.error = None
            self.transition(agent, "SUCCEEDED", result=agent.result)

    async def execute(self, agent):
        spec = agent.task
        receive, worker = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        process = None
        cgroup = None
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "agentos.worker", str(worker.fileno()),
                pass_fds=(worker.fileno(),), start_new_session=True,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            )
            worker.close()
            agent.pid = process.pid
            self.journal.emit("worker_start", id=spec.id, pid=agent.pid, attempt=agent.attempts)
            cgroup = self.cgroups.attach(process.pid, spec)
            receive.settimeout(0.5)
            send_packet(receive, {
                "id": spec.id, "op": spec.op, "attempt": agent.attempts,
                "cpu_seconds": spec.cpu_seconds, "cpu_percent": spec.cpu_percent,
                "memory_mib": spec.memory_mib, "timeout": spec.timeout, "retries": spec.retries,
            }, {
                "args": spec.args,
                "dependencies": {dep: self.agents[dep].result for dep in spec.deps},
            }, blocks=agent.context)
            receive.setblocking(False)
            reply = await asyncio.wait_for(self.read_worker(agent, receive, cgroup), spec.timeout)
            code = await asyncio.wait_for(process.wait(), 1)
            if code != 0:
                raise WorkerFailure(f"worker exited with code {code}")
            if not reply.get("ok"):
                raise WorkerFailure(reply.get("error", "worker failed"))
            return reply
        except asyncio.TimeoutError as error:
            raise WorkerFailure(f"worker timed out after {spec.timeout}s") from error
        except WorkerFailure as error:
            if process and str(error) == "worker closed IPC":
                code = await asyncio.wait_for(process.wait(), 1)
                raise WorkerFailure(f"worker exited with code {code} before replying") from error
            raise
        finally:
            receive.close()
            worker.close()
            try:
                if process:
                    if process.returncode is None:
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    await process.wait()
                    self.journal.emit("worker_exit", id=spec.id, pid=process.pid,
                                      attempt=agent.attempts, returncode=process.returncode,
                                      cgroup=self.cgroups.snapshot(cgroup))
            finally:
                agent.pid = None
                self.cgroups.release(cgroup)

    async def read_worker(self, agent, channel, cgroup):
        loop = asyncio.get_running_loop()
        fd = channel.fileno()
        while True:
            try:
                message, payload, _ = receive_packet(channel)
            except BlockingIOError:
                ready = loop.create_future()

                def notify_ready():
                    if not ready.done():
                        ready.set_result(None)

                loop.add_reader(fd, notify_ready)
                try:
                    await ready
                finally:
                    loop.remove_reader(fd)
                continue
            except EOFError as error:
                raise WorkerFailure("worker closed IPC") from error
            if message.get("type") == "limits":
                self.journal.emit("worker_limits", id=agent.task.id, pid=agent.pid,
                                  attempt=agent.attempts, limits=message["limits"],
                                  cgroup=self.cgroups.snapshot(cgroup))
            elif message.get("type") == "result":
                return {**(payload or {}), **message}
            else:
                raise WorkerFailure("unexpected worker message")


def load_workflow(path):
    workflow = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(workflow, dict) or not isinstance(workflow.get("tasks"), list) or not workflow["tasks"]:
        raise ValueError("workflow must contain a nonempty tasks list")
    context = workflow.get("context", [])
    if not isinstance(context, list) or any(not isinstance(block, str) for block in context):
        raise ValueError("workflow context must be a list of strings")
    return workflow["tasks"], context
