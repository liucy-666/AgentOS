"""Dependency scheduler, Agent control blocks, and worker lifecycle."""

import asyncio
from collections import Counter, deque
from dataclasses import asdict, dataclass, field, replace
import json
import os
from pathlib import Path
import signal
import socket
import sys
import time

from .context import ContextStore, MAX_BLOCKS, receive_packet, send_packet
from .mailbox import Mailboxes, channel_members, receive_timeout
from .model import MODEL_OPERATIONS, task_goal
from .resources import Cgroups, pressure
from .workload import OPERATIONS


TERMINAL = {"SUCCEEDED", "FAILED", "SKIPPED", "CANCELLED"}
POLICIES = ("fifo", "aware", "adaptive")
PEER_WAIT_POLICIES = ("block", "always", "on-demand")
TRANSITIONS = {
    "WAITING": {"READY", "SKIPPED", "SUSPENDED", "CANCELLED"},
    "READY": {"READY", "RUNNING", "FAILED", "SUSPENDED", "CANCELLED"},
    "RUNNING": {"READY", "WAITING_MESSAGE", "SUCCEEDED", "FAILED", "SUSPENDED", "CANCELLED"},
    "WAITING_MESSAGE": {"READY", "SUCCEEDED", "FAILED", "SUSPENDED", "CANCELLED"},
    "SUSPENDED": {"WAITING", "WAITING_MESSAGE", "READY", "RUNNING", "FAILED", "CANCELLED"},
}


def resolve_peer_wait(policy, peer_wait, yield_on_receive=False):
    if peer_wait is not None:
        return peer_wait
    if yield_on_receive:
        return "always"
    return "on-demand" if policy == "adaptive" else "block"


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
    context_windows: dict = field(default_factory=dict)
    pids_max: int = 64
    io_max: str | None = None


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
        "pids_max": (4, 4096),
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
    if spec.io_max is not None and (not isinstance(spec.io_max, str) or "\n" in spec.io_max or "\r" in spec.io_max):
        raise ValueError(f"{spec.id}: io_max must be one cgroup v2 io.max rule")
    indices = spec.context_indices
    if indices is not None and (
        not isinstance(indices, list) or any(type(index) is not int or index < 0 for index in indices)
        or len(set(indices)) != len(indices)
    ):
        raise ValueError(f"{spec.id}: context_indices must contain unique nonnegative integers")
    if not isinstance(spec.context_windows, dict) or any(
        not isinstance(key, str) or not key.isascii() or not key.isdigit() or len(key) > 3
        or not isinstance(bounds, list) or len(bounds) != 2 or any(type(n) is not int for n in bounds)
        or not 0 <= bounds[0] <= bounds[1] for key, bounds in spec.context_windows.items()
    ):
        raise ValueError(f"{spec.id}: context_windows requires block-index keys and [start, end] byte ranges")
    if spec.op == "peer_exchange":
        steps = spec.args.get("steps")
        if not isinstance(steps, list) or not 1 <= len(steps) <= 32:
            raise ValueError(f"{spec.id}: peer_exchange expects 1 to 32 steps")
        for step in steps:
            if not isinstance(step, dict) or step.get("action") not in ("tool", "sandbox", "send", "recv"):
                raise ValueError(f"{spec.id}: unknown peer step")
            if step["action"] == "tool":
                task({"id": spec.id, "op": "tool", "args": step.get("args")})
            if step["action"] == "recv":
                receive_timeout(step.get("timeout", 2))
    if spec.op == "tool":
        argv = spec.args.get("argv")
        workspace = spec.args.get("workspace")
        if not isinstance(workspace, str) or not Path(workspace).is_absolute():
            raise ValueError(f"{spec.id}: tool requires an absolute workspace directory")
        if (not isinstance(argv, list) or not argv or not argv[0]
                or any(not isinstance(part, str) or "\0" in part for part in argv)):
            raise ValueError(f"{spec.id}: tool requires argv as a nonempty list of strings")
        spec = replace(spec, resource="tool")
    elif spec.op in MODEL_OPERATIONS:
        task_goal(spec.args)
        if spec.op == "delegate" and len(spec.id) > 100 - len(".summary"):
            raise ValueError(f"{spec.id}: delegate id is too long for child task names")
        if spec.op == "delegate" and "tools" in spec.args:
            tools = spec.args["tools"]
            if not isinstance(tools, dict) or not tools:
                raise ValueError("delegate tools must be a nonempty object")
            for name, definition in tools.items():
                if (not isinstance(name, str) or not name.strip() or not isinstance(definition, dict)
                        or definition.keys() - {"description", "workspace", "argv", "context_indices"}
                        or not isinstance(definition.get("description"), str) or not definition["description"].strip()
                        or not isinstance(definition.get("context_indices", []), list)):
                    raise ValueError(f"invalid tool definition for {name!r}")
                task({"id": spec.id, "op": "tool", "args": definition,
                      "context_indices": definition.get("context_indices", [])})
        spec = replace(spec, resource="model")
    elif spec.op == "repository_propose":
        spec = replace(spec, resource="model")
    return spec


def validate_batch(batch, memory_mib, existing=(), parent_id=None):
    if len(existing) + len(batch) > 1024:
        raise ValueError("workflow exceeds 1024 tasks")
    specs = [task(raw) for raw in batch]
    ids = {spec.id for spec in specs}
    known = set(existing)
    if len(ids) != len(specs) or ids & known:
        raise ValueError("duplicate task id")
    downstream = {key: [] for key in ids}
    waiting = {}
    for index, spec in enumerate(specs):
        deps = spec.deps
        if parent_id is not None and parent_id not in deps:
            deps = [*deps, parent_id]
            specs[index] = replace(spec, deps=deps)
        unknown = set(deps) - ids - known
        if unknown:
            raise ValueError(f"{spec.id}: unknown dependencies {sorted(unknown)}")
        if spec.memory_mib > memory_mib:
            raise ValueError(f"{spec.id}: task exceeds the runtime memory admission budget")
        batch_deps = ids.intersection(deps)
        waiting[spec.id] = len(batch_deps)
        for dep in batch_deps:
            downstream[dep].append(spec.id)
    ready = deque(key for key, count in waiting.items() if not count)
    while ready:
        for key in downstream[ready.popleft()]:
            waiting[key] -= 1
            if waiting[key] == 0:
                ready.append(key)
    if remaining := sorted(key for key, count in waiting.items() if count):
        raise ValueError(f"dependency cycle involving {remaining}")
    return specs


def context_layout(spec, inherited_lengths):
    indices = spec.context_indices if spec.context_indices is not None else range(len(inherited_lengths))
    if any(index >= len(inherited_lengths) for index in indices):
        raise ValueError(f"{spec.id}: context index out of range")
    lengths = [inherited_lengths[index] for index in indices]
    if len(lengths) + len(spec.append) > MAX_BLOCKS:
        raise ValueError("context exceeds the maximum number of blocks")
    replacements = {int(index): len(value.encode("utf-8")) for index, value in spec.replace.items()}
    if any(index < 0 or index >= len(lengths) for index in replacements):
        raise ValueError("context replacement index is out of range")
    for index, length in replacements.items():
        lengths[index] = length
    lengths.extend(len(value.encode("utf-8")) for value in spec.append)
    if spec.op == "delegate":
        for name, definition in spec.args.get("tools", {}).items():
            if any(index >= len(lengths) for index in definition.get("context_indices", [])):
                raise ValueError(f"{name}: tool context index out of range")
    windows = {int(index): bounds for index, bounds in spec.context_windows.items()}
    if len(windows) != len(spec.context_windows) or any(index >= len(lengths) for index in windows):
        raise ValueError(f"{spec.id}: invalid context window index")
    if any(end > lengths[index] for index, (_, end) in windows.items()):
        raise ValueError("context window is outside the source block")
    return indices, windows


def workflow_context(workflow):
    if not isinstance(workflow, dict) or not isinstance(workflow.get("tasks"), list) or not workflow["tasks"]:
        raise ValueError("workflow requires a nonempty tasks list")
    context = workflow.get("context", [])
    if not isinstance(context, list) or any(not isinstance(item, str) for item in context):
        raise ValueError("workflow context must be a list of strings")
    if len(context) > MAX_BLOCKS:
        raise ValueError("context exceeds the maximum number of blocks")
    return context


def validate_workflow(workflow, memory_mib):
    context = workflow_context(workflow)
    lengths = [len(block.encode("utf-8")) for block in context]
    specs = validate_batch(workflow["tasks"], memory_mib)
    for spec in specs:
        context_layout(spec, lengths)
    members = channel_members(workflow.get("channels", []), {spec.id for spec in specs})
    for spec in specs:
        if spec.op != "peer_exchange":
            continue
        has_tool_result = False
        for step in spec.args["steps"]:
            action = step["action"]
            if action in ("tool", "sandbox"):
                has_tool_result = True
                continue
            channel = step.get("channel")
            peers = members.get(channel, ()) if isinstance(channel, str) else ()
            if spec.id not in peers:
                raise ValueError(f"{spec.id}: task is not a member of the requested channel")
            if action == "send":
                target = step.get("to")
                if not isinstance(target, str) or target == spec.id or target not in peers:
                    raise ValueError(f"{spec.id}: recipient must be another channel member")
                if "from_tool" in step:
                    fields = step["from_tool"]
                    if not isinstance(fields, list) or not fields or any(not isinstance(f, str) or not f for f in fields):
                        raise ValueError(f"{spec.id}: send from_tool must be a nonempty list of field names")
                    if not has_tool_result:
                        raise ValueError(f"{spec.id}: peer send needs a preceding tool or sandbox result")
                elif "value" not in step:
                    raise ValueError(f"{spec.id}: send step requires value or from_tool")
            elif "from" in step:
                source = step["from"]
                if not isinstance(source, str) or source == spec.id or source not in peers:
                    raise ValueError(f"{spec.id}: receive source must be another channel member")


@dataclass
class Agent:
    task: Task
    parent: str | None
    context: tuple
    state: str = "WAITING"
    pid: int | None = None
    attempts: int = 0
    ready_at: float = 0.0
    started_at: float | None = None
    result: object = None
    error: str | None = None
    cgroup: Path | None = None
    suspended_from: str | None = None
    suspended_at: float | None = None
    suspended_seconds: float = 0.0
    cancel_requested: bool = False
    recoveries: int = 0
    reprioritized: bool = False
    model_backend: str | None = None
    peer_progress: dict | None = None
    peer_cursor: dict | None = None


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
        return row


@dataclass
class Capacity:
    workers: int
    memory_mib: int
    model_slots: int
    active: dict = field(default_factory=dict)
    adaptive: object = field(default=None, repr=False, compare=False)

    def admits(self, spec):
        return (len(self.active) < self.workers
                and sum(task.memory_mib for task in self.active.values()) + spec.memory_mib <= self.memory_mib
                and (spec.resource != "model"
                     or sum(task.resource == "model" for task in self.active.values()) < self.model_slots))


class Runtime:
    def __init__(self, journal, *, workers, memory_mib, model_slots, policy, compress,
                 cgroup_root=None, pressure_threshold=10.0, capacity=None, checkpoint=None, backends=None,
                 token_budget=None, used_tokens=0, yield_on_receive=False, peer_wait=None):
        self.journal = journal
        self.workers = workers
        self.memory_mib = memory_mib
        self.model_slots = model_slots
        if policy not in POLICIES:
            raise ValueError("unknown scheduling policy")
        self.policy = policy
        self.pressure_threshold = pressure_threshold
        self.cgroups = Cgroups(cgroup_root)
        self.store = ContextStore(compress=compress)
        self.mailboxes = Mailboxes([], ())
        self.peer_wait = resolve_peer_wait(policy, peer_wait, yield_on_receive)
        if self.peer_wait not in PEER_WAIT_POLICIES:
            raise ValueError("unknown peer wait policy")
        self.agents = {}
        self.ready = deque()
        self.active = {}
        self.capacity = capacity or Capacity(workers, memory_mib, model_slots)
        self.scheduler = None
        if policy == "adaptive":
            from .adaptive import AdaptiveScheduler
            if self.capacity.adaptive is None:
                self.capacity.adaptive = AdaptiveScheduler(self.capacity)
            self.scheduler = self.capacity.adaptive
        self.checkpoint = checkpoint
        self.changed = asyncio.Event()
        self.backends = backends
        self.token_budget = token_budget
        self.used_tokens = used_tokens
        self.last_context = set()
        self.peak_context = self.store.stats([])

    def register(self, batch, parent=None, common=()):
        specs = validate_batch(batch, self.memory_mib, self.agents, parent.task.id if parent else None)
        inherited = parent.context if parent else common
        agents = []
        for spec in specs:
            agents.append(Agent(spec, parent.task.id if parent else None, self.context_for(spec, inherited)))
        for agent in agents:
            spec = agent.task
            self.agents[spec.id] = agent
            self.journal.emit("spawn", id=spec.id, parent=agent.parent, deps=spec.deps,
                              op=spec.op, resource=spec.resource, state=agent.state,
                              context_blocks=len(agent.context), context_indices=spec.context_indices,
                              budget={name: getattr(spec, name) for name in
                                      ("cpu_seconds", "cpu_percent", "memory_mib", "timeout", "retries")})
        self.track_context()

    def context_for(self, spec, inherited):
        indices, windows = context_layout(spec, [block.logical_bytes for block in inherited])
        selected = tuple(inherited[index] for index in indices)
        blocks = list(self.store.fork(selected, append=spec.append, replace=spec.replace))
        for index, (start, end) in windows.items():
            blocks[index] = self.store.window(blocks[index], start, end)
        return tuple(blocks)

    def snapshot(self, *, durable=False):
        rows = [dict(spec=asdict(agent.task), parent=agent.parent, state=agent.state,
                     attempts=agent.attempts, result=agent.result, error=agent.error,
                     suspended_from=agent.suspended_from, cancel_requested=agent.cancel_requested,
                     recoveries=agent.recoveries, reprioritized=agent.reprioritized)
                for agent in self.agents.values()]
        if durable:
            for agent, row in zip(self.agents.values(), rows):
                if agent.task.op == "peer_exchange" and agent.state not in TERMINAL:
                    row["ipc"] = self.peer_checkpoint(agent)
        return rows

    def peer_checkpoint(self, agent):
        # Absolute deadlines survive a reboot. Waiting for a restart consumes
        # the remaining time, just like waiting for a free Worker.
        offset = time.time() - time.monotonic()
        record = {"cursor": agent.peer_cursor, "inbox": self.mailboxes.snapshot(agent.task.id)}
        if agent.started_at is not None:
            record["expires"] = self.attempt_deadline(agent) + offset
        progress = agent.peer_progress
        if progress and "deadline" in progress and agent.state != "RUNNING":
            record["parked"] = {key: progress[key] for key in ("channel", "sender")}
            record["parked"]["expires"] = progress["deadline"] + offset
        return record

    def restore_peer(self, agent, record):
        self.mailboxes.restore(agent.task.id, record["inbox"])
        agent.peer_cursor = record["cursor"]
        if "expires" not in record:
            return
        offset = time.monotonic() - time.time()
        agent.started_at = record["expires"] + offset - agent.task.timeout
        agent.peer_progress = dict(agent.peer_cursor or {"step": 0, "received": [], "tool_result": None})
        if parked := record.get("parked"):
            agent.peer_progress.update(channel=parked["channel"], sender=parked["sender"],
                                       deadline=parked["expires"] + offset)
        self.journal.emit("peer_restored", id=agent.task.id, step=agent.peer_progress["step"],
                          unread=len(record["inbox"]))

    def restore(self, snapshot, common):
        for row in snapshot:
            spec = task(row["spec"])
            parent = row["parent"]
            inherited = self.agents[parent].context if parent else common
            self.agents[spec.id] = Agent(spec, parent, self.context_for(spec, inherited), **{
                key: value for key, value in row.items() if key not in ("spec", "parent", "ipc")
            })
        for row, agent in zip(snapshot, self.agents.values()):
            if "ipc" in row:
                self.restore_peer(agent, row["ipc"])
            if agent.cancel_requested and agent.state not in TERMINAL:
                self.transition(agent, "CANCELLED", error="cancelled before restart")
            elif ("ipc" not in row and agent.task.op == "peer_exchange" and agent.attempts
                  and agent.state in {"RUNNING", "WAITING_MESSAGE", "READY", "SUSPENDED"}):
                agent.error = "peer exchange interrupted by daemon restart"
                self.transition(agent, "FAILED", error=agent.error)
            elif agent.state == "RUNNING":
                if agent.recoveries <= agent.task.retries:
                    agent.recoveries += 1
                    self.transition(agent, "READY", reason="daemon restarted during attempt")
                else:
                    agent.error = "restart recovery budget exhausted"
                    self.transition(agent, "FAILED", error=agent.error)
            elif agent.state == "READY":
                agent.ready_at = time.monotonic()
                self.ready.append(agent.task.id)
            elif agent.state in TERMINAL:
                agent.context = ()
        self.track_context()

    def save(self):
        if self.checkpoint is not None:
            self.checkpoint(self.snapshot(durable=True))

    def cancel_unfinished(self, reason):
        for agent in self.agents.values():
            if agent.state not in TERMINAL:
                agent.error = reason
                self.transition(agent, "CANCELLED", error=reason)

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
        if previous == "READY" and agent.task.id in self.ready:
            self.ready.remove(agent.task.id)
        agent.state = state
        if state == "READY":
            agent.ready_at = time.monotonic()
            self.ready.append(agent.task.id)
        if state in TERMINAL:
            agent.context = ()
            agent.peer_progress = None
            agent.peer_cursor = None
            self.mailboxes.discard(agent.task.id)
        self.journal.emit("state", id=agent.task.id, previous=previous, state=state,
                          attempt=agent.attempts, **details)

    def wake_peer_waiters(self):
        now = time.monotonic()
        next_message_deadline = None
        for agent in self.agents.values():
            progress = agent.peer_progress
            if not progress or agent.state not in ("WAITING_MESSAGE", "READY"):
                continue
            if self.attempt_deadline(agent) <= now:
                self.fail_attempt(agent, f"worker timed out after {agent.task.timeout}s")
            elif agent.state == "WAITING_MESSAGE":
                if progress["deadline"] <= now:
                    self.fail_attempt(agent, "peer receive timed out")
                elif self.mailboxes.matching_index(progress["channel"], agent.task.id, progress["sender"]) is not None:
                    if self.scheduler and progress["step"] == len(agent.task.args["steps"]) - 1:
                        self.complete_receive(agent, progress)
                    else:
                        self.transition(agent, "READY", channel=progress["channel"], step=progress["step"])
                else:
                    deadline = min(progress["deadline"], self.attempt_deadline(agent))
                    if next_message_deadline is None or deadline < next_message_deadline:
                        next_message_deadline = deadline
        return next_message_deadline

    def complete_receive(self, agent, progress):
        """The last operation is a trusted recv. No user code remains to run."""
        started = time.monotonic()
        step = agent.task.args["steps"][progress["step"]]
        name, key = progress["channel"], agent.task.id
        if step["action"] != "recv" or step["channel"] != name:
            raise ValueError("invalid receive cursor")
        message, size = self.mailboxes.take(name, key, progress["sender"])
        if "expect" in step and step["expect"] != message:
            self.fail_attempt(agent, "unexpected message from peer")
            return
        agent.result = {"received": [*progress["received"], message]}
        agent.error = None
        self.journal.emit("peer_recv", id=key, attempt=agent.attempts, channel=name,
                          sender=message["sender"], recipient=key, bytes=size, inline=True,
                          resume_ms=round((time.monotonic() - started) * 1000, 3))
        self.transition(agent, "SUCCEEDED", result=agent.result)
        self.save()

    def wake(self):
        changed = True
        while changed:
            changed = False
            for agent in self.agents.values():
                if (self.token_budget is not None and self.used_tokens >= self.token_budget
                        and agent.task.resource == "model" and agent.state in ("WAITING", "READY")):
                    agent.error = "workflow token budget exhausted"
                    self.transition(agent, "CANCELLED", error=agent.error)
                    changed = True
                    continue
                if agent.state != "WAITING":
                    continue
                deps = [self.agents[dep] for dep in agent.task.deps]
                failures = [dep.task.id for dep in deps if dep.state in TERMINAL - {"SUCCEEDED"}]
                if failures:
                    agent.error = f"dependency failed: {', '.join(failures)}"
                    self.transition(agent, "SKIPPED", error=agent.error)
                    changed = True
                elif all(dep.state == "SUCCEEDED" for dep in deps):
                    self.transition(agent, "READY")

    def critical_depths(self):
        pending = {key: agent for key, agent in self.agents.items() if agent.state not in TERMINAL}
        children = dict.fromkeys(pending, 0)
        depths = dict.fromkeys(pending, 0)
        for agent in pending.values():
            for parent in agent.task.deps:
                if parent in pending:
                    children[parent] += 1
        leaves = deque(key for key, count in children.items() if count == 0)
        while leaves:
            key = leaves.popleft()
            for parent in pending[key].task.deps:
                if parent in pending:
                    depths[parent] = max(depths[parent], depths[key] + 1)
                    children[parent] -= 1
                    if not children[parent]:
                        leaves.append(parent)
        return depths

    def observed_pressure(self):
        psi_enabled = self.policy in ("aware", "adaptive") and self.pressure_threshold is not None
        psi = pressure() if psi_enabled else {}
        if psi_enabled and self.cgroups.root:
            for kind, value in pressure(self.cgroups.root).items():
                psi[kind] = max(psi.get(kind, 0), value)
        return psi

    def admission(self, psi, *, excluding=None):
        local = Capacity(self.workers, self.memory_mib, self.model_slots, {
            id(self.agents[key]): self.agents[key].task for key in self.active if key != excluding
        })
        shared = self.capacity
        if excluding is not None:
            excluded = id(self.agents[excluding])
            shared = replace(shared, active={key: task for key, task in shared.active.items() if key != excluded})
        memory_stalled = (not self.scheduler and shared.active and "memory" in psi
                          and psi["memory"] >= self.pressure_threshold)
        tool_count = sum(spec.resource == "tool" for spec in shared.active.values())
        tool_pressure = [psi[kind] for kind in ("cpu", "io") if kind in psi]
        tool_stalled = (self.pressure_threshold is not None and tool_pressure and max(tool_pressure) >= self.pressure_threshold
                        and tool_count >= max(1, shared.workers // 2))

        def admits(spec):
            return (not memory_stalled and (spec.resource == "model" or not tool_stalled)
                    and local.admits(spec) and shared.admits(spec)
                    and (spec.resource != "model" or not self.backends or self.backends.available()))

        return local, admits

    def needed_senders(self, sources=None):
        def producers(waiter):
            progress = waiter.peer_progress
            source = progress.get("sender")
            if source is None and self.scheduler:
                return self.mailboxes.members[progress["channel"]] - {waiter.task.id}
            return [source]

        if sources is None:
            sources = [key for a in self.agents.values() if a.state == "WAITING_MESSAGE"
                       and a.peer_progress for key in producers(a)]
        pending = list(sources)
        needed = set()
        while pending:
            key = pending.pop()
            if key is None or key in needed:
                continue
            needed.add(key)
            if self.scheduler:
                agent = self.agents[key]
                if agent.state == "WAITING":
                    pending.extend(agent.task.deps)
                elif agent.state == "WAITING_MESSAGE" and agent.peer_progress:
                    pending.extend(producers(agent))
        return needed

    def sender_is_blocked(self, receiver, sender, channel=None):
        sources = [sender] if sender else self.mailboxes.members[channel] - {receiver}
        ready = [self.agents[key].task for key in self.needed_senders(sources)
                 if self.agents[key].state == "READY"]
        if not ready:
            return False
        if self.scheduler and len(self.capacity.active) >= self.scheduler.limit:
            return True
        psi = self.observed_pressure()
        _, admits = self.admission(psi)
        if any(admits(task) for task in ready):
            return False
        _, admits_without_receiver = self.admission(psi, excluding=receiver)
        return any(admits_without_receiver(task) for task in ready)

    def candidate(self, psi):
        if not self.ready or len(self.active) >= self.workers:
            return None
        _, admits = self.admission(psi)
        candidates = [self.agents[key] for key in self.ready if admits(self.agents[key].task)]
        if not candidates:
            return None
        if self.peer_wait == "on-demand":
            senders = self.needed_senders()
            unblocking = [agent for agent in candidates if agent.task.id in senders
                          or (self.scheduler and agent.peer_progress is not None)]
            candidates = unblocking or candidates
        now = time.monotonic()
        depths = self.critical_depths() if self.policy != "fifo" else {}

        def rank(agent):
            waiting = now - agent.ready_at
            if waiting >= 1:
                return (1, waiting)
            shared_bytes = sum(block.stored_bytes for block in agent.context
                               if block.fd in self.last_context)
            if self.backends and agent.task.resource == "model":
                shared_bytes = self.backends.affinity(agent)
            return (0, 4 * agent.task.priority + 2 * depths.get(agent.task.id, 0)
                    + min(shared_bytes / 4096, 4) + waiting)

        if self.policy == "fifo":
            return max(candidates, key=lambda agent: agent.task.priority if agent.reprioritized else 0)
        return max(candidates, key=rank)

    def choose(self):
        if not self.ready or len(self.active) >= self.workers:
            return None
        psi = self.observed_pressure()
        chosen = self.candidate(psi)
        if chosen is None or (self.scheduler and not self.scheduler.grant(self, chosen, psi)):
            return None
        now = time.monotonic()
        local, _ = self.admission(psi)
        self.last_context = set(block.fd for block in chosen.context)
        reserved = sum(spec.memory_mib for spec in local.active.values())
        model_count = sum(spec.resource == "model" for spec in local.active.values())
        self.journal.emit("dispatch", id=chosen.task.id, policy=self.policy,
                          queue_ms=round((now - chosen.ready_at) * 1000, 3),
                          active=len(local.active), reserved_mib=reserved + chosen.task.memory_mib,
                          resuming=chosen.peer_progress is not None,
                          model_slots_used=model_count + (chosen.task.resource == "model"),
                          pressure_avg10=psi)
        return chosen

    async def run(self, raw, context=(), snapshot=None, *, channels=None):
        raw = list(raw)
        if channels is not None:
            ids = {spec["id"] for spec in raw if isinstance(spec, dict) and isinstance(spec.get("id"), str)}
            self.mailboxes = Mailboxes(channels, ids)
        with self.store:
            common = self.store.fork(append=context)
            if snapshot:
                self.restore(snapshot, common)
            else:
                self.register(raw, common=common)
            self.save()
            try:
                if self.scheduler:
                    self.scheduler.join(self)
                    self.wake()
                    # Collect contenders submitted in the same event-loop turn.
                    await asyncio.sleep(0)
                while True:
                    self.changed.clear()
                    message_deadline = self.wake_peer_waiters()
                    self.wake()
                    alive = [a.context for a in self.agents.values() if a.state not in TERMINAL]
                    self.store.collect(alive)
                    self.last_context.intersection_update(block.fd for ctx in alive for block in ctx)
                    while (agent := self.choose()) is not None:
                        if agent.peer_progress is None:
                            agent.attempts += 1
                            agent.started_at = time.monotonic() if agent.task.op == "peer_exchange" else None
                            agent.suspended_seconds = 0
                        self.transition(agent, "RUNNING")
                        self.capacity.active[id(agent)] = agent.task
                        if self.backends and agent.task.resource == "model":
                            agent.model_backend, matching = self.backends.acquire(agent)
                            self.journal.emit("model_route", id=agent.task.id, backend=agent.model_backend,
                                              matching_prefix_bytes=matching)
                        self.active[agent.task.id] = asyncio.create_task(self.execute(agent))
                    if not self.active:
                        if not any(a.state not in TERMINAL for a in self.agents.values()):
                            break
                        if not self.ready and not any(a.state in ("SUSPENDED", "WAITING_MESSAGE")
                                                      for a in self.agents.values()):
                            raise RuntimeError("no progress with unfinished tasks")
                    self.save()
                    timeout = 0.1 if self.ready else None
                    if message_deadline is not None:
                        remaining = max(0, message_deadline - time.monotonic())
                        timeout = remaining if timeout is None else min(timeout, remaining)
                    wakeup = asyncio.create_task(self.changed.wait())
                    try:
                        await asyncio.wait([*self.active.values(), wakeup], timeout=timeout,
                                           return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        wakeup.cancel()
                        await asyncio.gather(wakeup, return_exceptions=True)
                    for key, future in list(self.active.items()):
                        if future.done():
                            del self.active[key]
                            agent = self.agents[key]
                            self.capacity.active.pop(id(agent), None)
                            blocks = agent.context
                            self.finish(agent, future)
                            if self.capacity.adaptive:
                                self.capacity.adaptive.notify()
                            if self.backends and agent.model_backend:
                                self.backends.release(agent, agent.state == "SUCCEEDED", blocks)
                    self.save()
            finally:
                for future in self.active.values():
                    future.cancel()
                await asyncio.gather(*self.active.values(), return_exceptions=True)
                for key in self.active:
                    agent = self.agents[key]
                    self.capacity.active.pop(id(agent), None)
                    if self.backends and agent.model_backend:
                        self.backends.release(agent, False)
                if self.scheduler:
                    self.scheduler.leave(self)
                elif self.capacity.adaptive:
                    self.capacity.adaptive.notify()
        states = {key: {"state": a.state, "attempts": a.attempts, "error": a.error, "result": a.result}
                  for key, a in self.agents.items()}
        return {"policy": self.policy, "states": states,
                "counts": dict(Counter(a.state for a in self.agents.values())),
                "peak_context": self.peak_context}

    def finish(self, agent, future):
        if agent.cancel_requested:
            if not future.cancelled():
                future.exception()
            agent.error = "cancelled by operator"
            self.transition(agent, "CANCELLED", error=agent.error)
            return
        try:
            reply = future.result()
            if progress := reply.get("peer_wait"):
                agent.peer_progress = progress
                if agent.state == "SUSPENDED":
                    agent.suspended_from = "WAITING_MESSAGE"
                    self.journal.emit("peer_parked", id=agent.task.id, channel=progress["channel"],
                                      step=progress["step"], attempt=agent.attempts)
                else:
                    self.transition(agent, "WAITING_MESSAGE", channel=progress["channel"], step=progress["step"])
                return
            if reply.get("spawn"):
                self.register(reply["spawn"], parent=agent)
            agent.result = reply.get("result")
        except (WorkerFailure, OSError, asyncio.TimeoutError, ValueError) as error:
            self.fail_attempt(agent, str(error) or type(error).__name__)
        else:
            agent.error = None
            self.transition(agent, "SUCCEEDED", result=agent.result)

    def fail_attempt(self, agent, error):
        agent.peer_progress = None
        agent.started_at = None
        if agent.peer_cursor:
            agent.peer_cursor.pop("receive_until", None)
        agent.error = error
        state = "READY" if agent.attempts <= agent.task.retries else "FAILED"
        self.transition(agent, state, error=error)

    def signal_worker(self, agent, sig):
        if agent.pid is not None:
            try:
                os.killpg(agent.pid, sig)
            except ProcessLookupError:
                pass

    def freeze_worker(self, agent, frozen):
        if not self.cgroups.freeze(agent.cgroup, frozen):
            self.signal_worker(agent, signal.SIGSTOP if frozen else signal.SIGCONT)

    async def control(self, operation, task_id, priority=None):
        agent = self.agents.get(task_id)
        if agent is None:
            raise ValueError(f"unknown Agent {task_id!r}")
        if agent.state in TERMINAL or agent.cancel_requested:
            raise ValueError(f"{task_id}: Agent is {agent.state} or being cancelled")
        if operation == "pause":
            if agent.state == "SUSPENDED":
                return agent.state
            if agent.state == "RUNNING":
                self.freeze_worker(agent, True)
                agent.suspended_at = time.monotonic()
            agent.suspended_from = agent.state
            self.transition(agent, "SUSPENDED")
        elif operation == "resume":
            if agent.state != "SUSPENDED":
                raise ValueError(f"{task_id}: Agent is not suspended")
            target = agent.suspended_from or "WAITING"
            if target == "RUNNING":
                if task_id in self.active:
                    self.freeze_worker(agent, False)
                else:
                    target = "READY"
            if agent.suspended_at is not None:
                agent.suspended_seconds += time.monotonic() - agent.suspended_at
            agent.suspended_at = agent.suspended_from = None
            self.transition(agent, target)
        elif operation == "reprioritize":
            if type(priority) is not int or not -10 <= priority <= 10:
                raise ValueError("priority must be an integer in [-10, 10]")
            agent.task = replace(agent.task, priority=priority)
            agent.reprioritized = True
            self.journal.emit("priority", id=task_id, priority=priority)
        elif operation == "kill":
            future = self.active.get(task_id)
            if future is not None:
                agent.cancel_requested = True
                if agent.state == "SUSPENDED":
                    self.freeze_worker(agent, False)
                self.signal_worker(agent, signal.SIGTERM)
                self.journal.emit("cancel_requested", id=task_id)
                self.save()
                done, _ = await asyncio.wait([future], timeout=0.3)
                if not done:
                    self.cgroups.kill(agent.cgroup)
                    self.signal_worker(agent, signal.SIGKILL)
                    await asyncio.wait([future], timeout=1)
            else:
                agent.error = "cancelled by operator"
                self.transition(agent, "CANCELLED", error=agent.error)
        else:
            raise ValueError(f"unknown control operation {operation!r}")
        self.save()
        self.changed.set()
        return agent.state

    @staticmethod
    def attempt_deadline(agent):
        return agent.started_at + agent.task.timeout + agent.suspended_seconds

    async def wait_for_reply(self, agent, channel, cgroup):
        reader = asyncio.create_task(self.read_worker(agent, channel, cgroup))
        if agent.started_at is None:
            agent.started_at = time.monotonic()
        try:
            while True:
                if agent.state == "SUSPENDED" and not agent.cancel_requested:
                    await asyncio.sleep(0.05)
                    continue
                if reader.done():
                    return reader.result()
                remaining = self.attempt_deadline(agent) - time.monotonic()
                if remaining <= 0:
                    raise asyncio.TimeoutError
                await asyncio.wait([reader], timeout=min(0.05, remaining))
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)

    async def execute(self, agent):
        spec = agent.task
        receive, worker = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        process = None
        cgroup = None
        try:
            if agent.cancel_requested:
                raise WorkerFailure("cancelled before launch")
            env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
            if agent.model_backend:
                env["AGENTOS_MODEL_BASE_URL"] = agent.model_backend
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "agentos.worker", str(worker.fileno()), str(os.getpid()),
                pass_fds=(worker.fileno(),), start_new_session=True,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                env=env,
            )
            worker.close()
            agent.pid = process.pid
            cgroup = self.cgroups.attach(process.pid, spec)
            agent.cgroup = cgroup
            self.journal.emit("worker_start", id=spec.id, pid=agent.pid, attempt=agent.attempts,
                              cgroup_path=str(cgroup) if cgroup else None)
            self.save()
            if agent.cancel_requested:
                self.signal_worker(agent, signal.SIGTERM)
                raise WorkerFailure("cancelled before bootstrap")
            if agent.state == "SUSPENDED":
                self.freeze_worker(agent, True)
                agent.suspended_at = time.monotonic()
            payload = {
                "args": spec.args,
                "dependencies": {dep: self.agents[dep].result for dep in spec.deps},
            }
            if spec.op == "model" and agent.parent and spec.args.get("branch_report"):
                parent = self.agents[agent.parent].task
                if parent.op == "delegate":
                    payload["original_goal"] = parent.args["goal"]
            if spec.op == "delegate" and spec.args.get("tools"):
                payload.update(pids_max=spec.pids_max, io_max=spec.io_max)
            if cursor := agent.peer_progress or agent.peer_cursor:
                payload["peer_progress"] = {key: cursor[key] for key in ("step", "received", "tool_result")}
            receive.settimeout(0.5)
            send_packet(receive, {
                "id": spec.id, "op": spec.op, "attempt": agent.attempts,
                "cpu_seconds": spec.cpu_seconds, "cpu_percent": spec.cpu_percent,
                "memory_mib": spec.memory_mib, "timeout": spec.timeout, "retries": spec.retries,
                "sandbox_enabled": cgroup is not None and (cgroup / "pids.max").exists(),
                "durable_peer": self.checkpoint is not None,
            }, payload, blocks=agent.context)
            receive.setblocking(False)
            reply = await self.wait_for_reply(agent, receive, cgroup)
            code = await asyncio.wait_for(process.wait(), 1)
            while agent.state == "SUSPENDED" and not agent.cancel_requested:
                await asyncio.sleep(0.05)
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
                    self.cgroups.kill(cgroup)
                    if process.returncode is None:
                        self.signal_worker(agent, signal.SIGKILL)
                    await process.wait()
                    if self.scheduler:
                        self.scheduler.record(spec, cgroup)
                    self.journal.emit("worker_exit", id=spec.id, pid=process.pid,
                                      attempt=agent.attempts, returncode=process.returncode,
                                      cgroup=self.cgroups.snapshot(cgroup))
            finally:
                agent.pid = None
                agent.cgroup = None
                if cgroup:
                    for attempt in range(20):
                        try:
                            self.cgroups.release(cgroup)
                            break
                        except OSError:
                            if attempt == 19:
                                raise
                            await asyncio.sleep(0.05)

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
                self.save()
            elif message.get("type") == "metric":
                payload = payload or {}
                total = payload.get("total_tokens")
                if isinstance(total, int) and total >= 0:
                    self.used_tokens += total
                self.journal.emit("model_usage", id=agent.task.id, attempt=agent.attempts,
                                  workflow_tokens=self.used_tokens, **payload)
                self.changed.set()
                self.save()
            elif message.get("type") == "progress":
                self.journal.emit("progress", id=agent.task.id, attempt=agent.attempts, **(payload or {}))
                self.save()
            elif message.get("type") == "peer":
                await self.peer_request(agent, channel, payload)
            elif message.get("type") == "result":
                return {**(payload or {}), **message}
            else:
                raise WorkerFailure("unexpected worker message")

    async def peer_request(self, agent, channel, payload):
        sender = agent.task.id
        try:
            if not isinstance(payload, dict):
                raise ValueError("peer request must be an object")
            name = payload.get("channel")
            action = payload.get("action")
            cursor = None
            if self.checkpoint is not None and agent.task.op == "peer_exchange":
                if agent.peer_cursor is None:
                    agent.peer_cursor = {"step": 0, "received": [], "tool_result": None}
                cursor = agent.peer_cursor
                if payload.get("step") != cursor["step"]:
                    raise ValueError("peer cursor does not match the running step")
                if action == "checkpoint":
                    cursor.update(step=cursor["step"] + 1, tool_result=payload["tool_result"])
                    self.journal.emit("peer_checkpoint", id=sender, step=cursor["step"])
                    self.save()
                    send_packet(channel, {"type": "peer_reply"}, {"saved": True})
                    return
            if action == "send":
                target = payload.get("to")
                self.mailboxes.authorize(name, sender)
                if not isinstance(target, str) or target not in self.agents or self.agents[target].state in TERMINAL:
                    raise ValueError("peer recipient is unavailable")
                size = self.mailboxes.send(name, sender, target, payload["value"])
                self.changed.set()
                result = {"queued": True}
                origin = sender
            elif action == "recv":
                timeout = receive_timeout(payload.get("timeout", 2))
                policy = self.peer_wait if agent.task.op == "peer_exchange" else "block"
                producer = payload.get("source")
                if policy == "on-demand" and producer is None:
                    producer = self.mailboxes.only_sender(name, sender)
                yield_when = None
                if (producer or self.scheduler) and policy == "on-demand":
                    yield_when = lambda: self.sender_is_blocked(sender, producer, name)
                started = time.monotonic()
                deadline = started + timeout
                if cursor is not None:
                    if "receive_until" not in cursor:
                        cursor["receive_until"] = time.time() + timeout
                        self.journal.emit("peer_wait_start", id=sender, channel=name, step=cursor["step"])
                        self.save()
                    deadline = started + (cursor["receive_until"] - time.time())
                received = await self.mailboxes.receive(name, sender, timeout, wait=policy != "always",
                                                       yield_when=yield_when, deadline=deadline, source=producer)
                if received is None:
                    self.journal.emit("peer_yield", id=sender, attempt=agent.attempts,
                                      channel=name, sender=producer, policy=policy)
                    send_packet(channel, {"type": "peer_reply"},
                                {"wait": {"channel": name, "deadline": deadline, "sender": producer}})
                    return
                result, size = received
                origin, target = result["sender"], sender
                if cursor is not None:
                    step = agent.task.args["steps"][cursor["step"]]
                    if "expect" in step and step["expect"] != result:
                        raise ValueError("unexpected message from peer")
                    cursor["received"].append(result)
                    cursor.pop("receive_until", None)
                    agent.peer_progress = None
            else:
                raise ValueError("unknown peer operation")
        except (ValueError, KeyError) as error:
            send_packet(channel, {"type": "peer_reply", "error": str(error)})
            return
        if cursor is not None:
            # Cursor and mailbox changes share the SQLite transaction. A Worker
            # may advance only after this checkpoint has been committed.
            cursor["step"] += 1
        self.journal.emit(f"peer_{action}", id=sender, attempt=agent.attempts, channel=name,
                          sender=origin, recipient=target, bytes=size)
        self.save()
        send_packet(channel, {"type": "peer_reply"}, result)


def read_workflow(path):
    workflow = json.loads(Path(path).read_text(encoding="utf-8"))
    workflow_context(workflow)
    return workflow


def load_workflow(path):
    workflow = read_workflow(path)
    return workflow["tasks"], workflow.get("context", [])
