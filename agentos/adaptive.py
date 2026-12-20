"""Shared, event-loop-local admission for adaptive AgentOS workflows."""
from collections import deque
from pathlib import Path
import time


MIB = 1024 * 1024
AGE_SECONDS = 1.0
RECOVERY_SECONDS = .25


def number(path):
    try:
        return int(path.read_text())
    except (OSError, ValueError):
        return None


def memory_window(root):
    """Tightest remaining allowance, including finite ancestor limits."""
    if root is None:
        return None, None, 0
    current = root
    headroom = limit = None
    events = 0
    while True:
        bounds = [v for key in ("memory.max", "memory.high")
                  if (v := number(current / key)) is not None]
        used = number(current / "memory.current")
        if bounds and used is not None:
            available = min(bounds) - used
            if headroom is None or available < headroom:
                headroom, limit = available, min(bounds)
            try:
                for line in (current / "memory.events").read_text().splitlines():
                    key, count = line.split()
                    if key in ("high", "max", "oom"):
                        events += int(count)
            except (OSError, ValueError):
                pass
        if current == Path("/sys/fs/cgroup") or not (current.parent / "memory.current").exists():
            break
        current = current.parent
    return headroom, limit, events


def has_tool(spec):
    return (spec.op in ("tool", "sandbox") or
            (spec.op == "peer_exchange" and any(s["action"] in ("tool", "sandbox")
                                               for s in spec.args["steps"])))


class AdaptiveScheduler:
    """One coordinator per Capacity. No await between arbitration and reservation."""

    def __init__(self, capacity):
        self.capacity = capacity
        self.clients = {}
        self.peaks = {True: deque(maxlen=16), False: deque(maxlen=16)}
        self.events = None
        self.limit = capacity.workers
        self.recover_at = 0.0
        self.status = {}

    def join(self, runtime):
        self.clients[runtime] = 0.0

    def leave(self, runtime):
        self.clients.pop(runtime, None)
        self.notify()

    def notify(self):
        for client in self.clients:
            if client.ready:
                client.changed.set()

    def record(self, spec, group):
        peak = number(group / "memory.peak") if group else None
        if peak:
            self.peaks[has_tool(spec)].append(peak)

    def estimate(self, spec):
        # memory.max is a ceiling, not an estimate of the resident working set.
        # Use a conservative initial footprint and retain a margin on observed peaks.
        sandboxed = has_tool(spec)
        samples = self.peaks[sandboxed]
        forecast = (max(samples) * 5 // 4 if samples else (64 if sandboxed else 32) * MIB)
        return min(spec.memory_mib * MIB, max(32 * MIB, forecast))

    def budget(self, runtime, spec, psi, now):
        free, ceiling, events = memory_window(runtime.cgroups.root)
        estimate = self.estimate(spec)
        target = self.capacity.workers
        reason = "capacity"
        if free is not None:
            # Deduct pending growth of Workers that have been dispatched but have
            # not reached their peak. Never count the same resident bytes twice.
            reserved = 0
            for client in self.clients:
                for key in client.active:
                    agent = client.agents[key]
                    used = number(agent.cgroup / "memory.current") if agent.cgroup else 0
                    reserved += max(0, self.estimate(agent.task) - (used or 0))
            spare = free - reserved - max(8 * MIB, ceiling // 20)
            target = min(target, max(1, len(self.capacity.active) + spare // estimate))
            if target < self.capacity.workers:
                reason = "headroom"
        threshold = runtime.pressure_threshold
        if (self.events is not None and events > self.events) or (
                threshold is not None and psi.get("memory", -1) >= threshold):
            target, reason = 1, "memory_pressure"
        self.events = events
        if target < self.limit or reason == "memory_pressure":
            self.limit = target
            self.recover_at = now + RECOVERY_SECONDS
        elif target > self.limit:
            if now >= self.recover_at:
                self.limit += 1
                self.recover_at = now + RECOVERY_SECONDS
            reason = "recovery"
        self.status = {"limit": self.limit, "reason": reason, "estimate_mib": round(estimate/MIB, 2),
                       "free_mib": None if free is None else round(free/MIB, 2),
                       "memory_psi": psi.get("memory"), "events": events}
        return self.limit

    def grant(self, runtime, candidate, psi):
        now = time.monotonic()
        offers = []
        for flow, last in self.clients.items():
            if flow is runtime:
                agent = candidate
            else:
                agent = flow.candidate(psi)
                if agent is None:
                    continue
            age = now - max(last, agent.ready_at)
            # A message handoff may finish its turn, but an old, unserved
            # workflow outranks it. Do not dispatch a second waiting peer
            # while another workflow could be running useful work.
            handoff = bool(agent.peer_progress or flow.mailboxes.pending or flow.needed_senders())
            tier = 3 if age >= AGE_SECONDS else 2 if handoff else 1
            if flow.active:
                tier = 0
            offers.append(((tier, age), flow, agent, handoff))
        (_, age), winner, selected, handoff = max(offers, key=lambda offer: offer[0])
        if winner is not runtime:
            winner.changed.set()
            return False
        limit = self.budget(runtime, selected.task, psi, now)
        if len(self.capacity.active) >= limit:
            return False
        self.clients[runtime] = now
        runtime.journal.emit("admission", id=selected.task.id, **self.status,
                             active=len(self.capacity.active), local_active=len(runtime.active),
                             contenders=len(offers),
                             waited_ms=round(age * 1000, 3), aged=age >= AGE_SECONDS,
                             continuation=handoff)
        return True
