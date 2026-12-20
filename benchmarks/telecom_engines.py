"""Two-party Telecom adapters. A tool permit is never held over a framework await."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TypedDict

from agentos.runtime import Capacity, Runtime
from agentos.sandbox import tool
from .peer_wait import MEMORY_MIB, trace_metrics
from .retail_engines import aios_queue
from .retail_peer import Recorder


ROLES = ("user", "assistant")
EXPERIMENTS = ("agentos-always", "agentos-pair", "agentos-single",
               "agentos-adaptive", "agentos-adaptive-restart")


class RestartReceiver(Runtime):
    """Ablation only. Keep adaptive admission, restore the original final recv."""

    def complete_receive(self, agent, progress):
        self.transition(agent, "READY", channel=progress["channel"], step=progress["step"])


def arguments(workspace, segment):
    return {"workspace": str(workspace), "argv": ["python3", "-B", "job.pyc"], "input": segment}


def invoke(workspace, segment, previous):
    peer = ROLES[1 - ROLES.index(segment["role"])]
    deps = {peer: previous} if previous else {}
    return tool({"args": arguments(workspace, segment), "dependencies": deps, "sandbox_enabled": True},
                [])["result"]


def peer_workflow(workspace, case):
    steps = {name: [] for name in ROLES}
    for i, segment in enumerate(case["segments"]):
        role, peer = ROLES[i % 2], ROLES[1 - i % 2]
        if segment["role"] != role:
            raise ValueError("unexpected turn order")
        steps[role].extend([
            {"action": "tool", "args": arguments(workspace, segment), "from_peer": i > 0},
            {"action": "send", "channel": "phone", "to": peer, "from_tool": ["packet"]},
        ])
        steps[peer].append({"action": "recv", "channel": "phone", "timeout": 30, "from": role})
    return [{"op": "peer_exchange", "id": name, "args": {"steps": turns},
             "memory_mib": MEMORY_MIB, "cpu_seconds": 20, "timeout": 30} for name, turns in steps.items()]


class State(TypedDict):
    segments: list
    number: int
    previous: dict | None


@dataclass
class Turn:
    segment: dict
    previous: dict


@asynccontextmanager
async def engine(name, workspace, cache, scope, slots):
    permits = asyncio.Semaphore(slots)

    async def stage(segment, previous):
        async with permits:
            return await asyncio.to_thread(invoke, workspace, segment, previous)

    async def iterate(case, dispatch):
        result = None
        for segment in case["segments"]:
            result = await dispatch(segment, result)
        return result["packet"], {}

    if name == "linux":
        async def run(case):
            return await iterate(case, stage)

    elif name.startswith("aios-"):
        def execute(segment, role, previous):
            return invoke(workspace, segment, previous)

        async with aios_queue(name, cache, execute, consumers=slots) as queue:
            async def run(case):
                return await iterate(case, lambda segment, prev: queue(segment, segment["role"], prev))
            yield run
        return

    elif name == "langgraph":
        from langgraph.graph import StateGraph, START, END

        async def advance(state):
            i = state["number"]
            return {"number": i + 1, "previous": await stage(state["segments"][i], state["previous"])}

        def next_role(state):
            i = state["number"]
            return END if i == len(state["segments"]) else state["segments"][i]["role"]

        graph = StateGraph(State)
        for name_ in ROLES:
            graph.add_node(name_, advance)
            graph.add_conditional_edges(name_, next_role)
        graph.add_edge(START, "user")
        app = graph.compile()

        async def run(case):
            state = await app.ainvoke({"segments": case["segments"], "number": 0, "previous": None})
            return state["previous"]["packet"], {}

    elif name == "autogen":
        from autogen_core import AgentId, MessageContext, RoutedAgent, SingleThreadedAgentRuntime, message_handler

        class Role(RoutedAgent):
            @message_handler
            async def process(self, message: Turn, ctx: MessageContext) -> dict:
                if self.id.type != message.segment["role"]:
                    raise ValueError("misrouted Telecom turn")
                return await stage(message.segment, message.previous)

        runtime = SingleThreadedAgentRuntime()
        for role in ROLES:
            await Role.register(runtime, role, lambda role=role: Role(role))
        runtime.start()

        async def run(case):
            async def dispatch(segment, previous):
                return await runtime.send_message(Turn(segment, previous or {}),
                                                  AgentId(segment["role"], str(case["id"])))
            return await iterate(case, dispatch)

        try:
            yield run
        finally:
            await runtime.stop_when_idle()
        return

    elif name == "crewai":
        from crewai.flow.flow import Flow, listen, start

        def build(length):
            def make_turn(index):
                async def turn(self, previous=None):
                    return await stage(self.state["segments"][index], previous)
                turn.__name__ = f"{ROLES[index % 2]}_{index}"
                return turn

            methods = {}
            for i in range(length):
                fn = make_turn(i)
                methods[fn.__name__] = start()(fn) if i == 0 else listen(previous)(fn)
                previous = methods[fn.__name__]
            return type(f"TelecomFlow{length}", (Flow,), methods)

        flows = {i: build(i) for i in range(2, 6)}

        async def run(case):
            flow = flows[len(case["segments"])]()
            output = await flow.kickoff_async(inputs={"segments": case["segments"]})
            return output["packet"], {}

    elif name == "agentos" or name in EXPERIMENTS:
        capacity = Capacity(slots, MEMORY_MIB * slots, 1)
        policy = "always" if name == "agentos-always" else "on-demand"
        local = 1 if name == "agentos-single" else slots
        # Diagnostic variants only. The original benchmark keeps the production
        # shared Capacity. These gates are inside the timed region.
        gate = asyncio.Semaphore(1 if name == "agentos-pair" else slots)

        async def run_peer(case):
            journal = Recorder()
            scheduler = "adaptive" if name.startswith("agentos-adaptive") else "aware"
            cls = RestartReceiver if name == "agentos-adaptive-restart" else Runtime
            runtime = cls(journal, workers=local, memory_mib=MEMORY_MIB * slots, model_slots=1,
                          policy=scheduler, compress=True, capacity=capacity, cgroup_root=scope, peer_wait=policy)
            result = await runtime.run(peer_workflow(workspace, case),
                                       channels=[{"name": "phone", "members": list(ROLES)}])
            if result["counts"] != {"SUCCEEDED": 2}:
                raise RuntimeError({key: r["error"] for key, r in result["states"].items()})
            trace = trace_metrics(journal.rows)
            if scheduler == "adaptive":
                trace["admissions"] = [r for r in journal.rows if r["event"] == "admission"]
                trace["inline_receives"] = sum(bool(r.get("inline")) for r in journal.rows)
            steps = len(case["segments"])
            if trace["messages_delivered"] != steps or trace["peak_workers"] > slots:
                raise RuntimeError("missing message or Worker limit violated")
            packet = result["states"][ROLES[steps % 2]]["result"]["received"][-1]["value"]["packet"]
            return packet, trace

        async def run(case):
            if name in ("agentos-pair", "agentos-single"):
                async with gate:
                    return await run_peer(case)
            return await run_peer(case)
    else:
        raise ValueError(name)
    yield run
