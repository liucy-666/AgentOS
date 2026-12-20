"""Orchestration adapters. Each case runs a replay and a dependent audit."""
import ast
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import queue
from types import SimpleNamespace
from typing import TypedDict

from agentos.runtime import Capacity, Journal, Runtime
from agentos.sandbox import tool


def arguments(workspace, case, role):
    return {"workspace": str(workspace), "argv": ["python3", "job.py", role], "input": case[role]}


def invoke(workspace, case, role, deps):
    return tool({"args": arguments(workspace, case, role), "dependencies": deps, "sandbox_enabled": True},
                [])["result"]


def load_aios(cache):
    """Isolate upstream scheduler classes from optional LLM, storage & SDK imports.

    Preserve method bodies, threading, logger, status and completion signals.
    Only the tool queue runs. Never use this adapter for LLM scheduling.
    """
    namespace = {}
    for filename in ("utils/logger.py", "syscall/__init__.py", "syscall/tool.py", "context/base.py",
                     "context/simple_context.py", "scheduler/base.py", "scheduler/fifo_scheduler.py",
                     "scheduler/rr_scheduler.py"):
        path = cache / "AIOS/aios" / filename
        module = ast.parse(path.read_text(), filename)
        module.body = [node for node in module.body if not (
            (isinstance(node, ast.ImportFrom) and (node.level or node.module.split(".")[0] in
                                                    ("aios", "cerebrum", "litellm", "openai")))
            or (isinstance(node, ast.Import) and node.names[0].name == "torch"))]
        source = "from __future__ import annotations\n" + ast.unparse(module)
        exec(compile(source, str(path), "exec"), namespace)
    return namespace


@asynccontextmanager
async def aios_queue(name, cache, invoke_tool, consumers=1):
    classes = load_aios(cache)
    pending = queue.Queue()
    scheduler_type = classes["FIFOScheduler" if name == "aios-fifo" else "RRScheduler"]

    def handle(call):
        try:
            return invoke_tool(*call.tool_calls)
        except Exception as error:
            return error

    schedulers = []
    for _ in range(consumers):
        scheduler = scheduler_type(None, None, None, SimpleNamespace(address_request=handle),
                                   "console", None, None, None, lambda: pending.get(timeout=0.05))
        scheduler.active = True
        scheduler.start_processing_threads([scheduler.process_tool_requests])
        schedulers.append(scheduler)

    async def dispatch(case, role, dependencies):
        call = classes["ToolSyscall"](role, (case, role, dependencies))
        pending.put(call)
        if not await asyncio.to_thread(call.event.wait, 12):
            raise TimeoutError("no AIOS tool response")
        value = call.get_response()
        if isinstance(value, Exception):
            raise value
        return value

    try:
        yield dispatch
    finally:
        for scheduler in schedulers:
            scheduler.stop()


@asynccontextmanager
async def aios(name, cache, workspace):
    async with aios_queue(name, cache, lambda *parts: invoke(workspace, *parts)) as dispatch:
        async def run(case):
            data = await dispatch(case, "replay", {})
            return await dispatch(case, "audit", {"replay": data})

        yield run


class State(TypedDict, total=False):
    case: dict
    replay: dict
    audit: dict


@dataclass
class Job:
    case: dict
    dependencies: dict


@asynccontextmanager
async def engine(name, workspace, cache, scope, slots):
    async def stage(case, role, deps):
        return await asyncio.to_thread(invoke, workspace, case, role, deps)

    if name == "linux":
        async def run(case):
            result = await stage(case, "replay", {})
            return await stage(case, "audit", {"replay": result})
    elif name == "langgraph":
        from langgraph.graph import StateGraph, START, END

        async def replay(state):
            return {"replay": await stage(state["case"], "replay", {})}

        async def audit(state):
            return {"audit": await stage(state["case"], "audit", {"replay": state["replay"]})}

        graph = (StateGraph(State).add_node("replay", replay).add_node("audit", audit)
                 .add_edge(START, "replay").add_edge("replay", "audit").add_edge("audit", END).compile())

        async def run(case):
            return (await graph.ainvoke({"case": case}))["audit"]
    elif name == "autogen":
        from autogen_core import AgentId, MessageContext, RoutedAgent, SingleThreadedAgentRuntime, message_handler

        class Role(RoutedAgent):
            @message_handler
            async def process(self, message: Job, ctx: MessageContext) -> dict:
                return await stage(message.case, self.id.type, message.dependencies)

        runtime = SingleThreadedAgentRuntime()
        for role in ("replay", "audit"):
            await Role.register(runtime, role, lambda role=role: Role(role))
        runtime.start()

        async def run(case):
            key = str(case["audit"]["task_id"])
            result = await runtime.send_message(Job(case, {}), AgentId("replay", key))
            return await runtime.send_message(Job(case, {"replay": result}), AgentId("audit", key))
        try:
            yield run
        finally:
            await runtime.stop_when_idle()
        return
    elif name == "crewai":
        from crewai.flow.flow import Flow, listen, start

        class RetailFlow(Flow):
            @start()
            async def replay(self):
                return await stage(self.state["case"], "replay", {})

            @listen(replay)
            async def audit(self, result):
                return await stage(self.state["case"], "audit", {"replay": result})

        async def run(case):
            return await RetailFlow().kickoff_async(inputs={"case": case})
    elif name.startswith("aios-"):
        async with aios(name, cache, workspace) as run:
            yield run
        return
    elif name == "agentos":
        capacity = Capacity(slots, 192 * slots, 1)

        async def run(case):
            runtime = Runtime(Journal(), workers=slots, memory_mib=192 * slots, model_slots=1, policy="aware",
                              compress=True, capacity=capacity, cgroup_root=scope, peer_wait="on-demand")
            tasks = [{"id": role, "op": "tool", "args": arguments(workspace, case, role),
                      "memory_mib": 192, "cpu_seconds": 8, "timeout": 12,
                      "deps": ["replay"] if role == "audit" else []} for role in ("replay", "audit")]
            result = await runtime.run(tasks)
            if result["counts"] != {"SUCCEEDED": 2}:
                raise RuntimeError({key: row["error"] for key, row in result["states"].items()})
            return result["states"]["audit"]["result"]
    else:
        raise ValueError(f"unknown engine {name}")
    yield run
