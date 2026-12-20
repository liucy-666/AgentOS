"""Trusted worker operations and a deterministic software maintenance scenario."""

import difflib
import hashlib
import os
from pathlib import Path
import time

from ._example_labels import normalize_label
from .model import MODEL_OPERATIONS
from .repository import repository_feedback, repository_plan, repository_propose, repository_verify
from .sandbox import sandbox, tool


def control(result=None, spawn=None):
    return {"result": result, "spawn": spawn or []}


def read_context(request, chunks):
    return control({"sha256": [hashlib.sha256(chunk).hexdigest() for chunk in chunks],
                    "lengths": [len(chunk) for chunk in chunks]})


def sleep(request, chunks):
    time.sleep(request["args"].get("seconds", 0.1))
    return control({"slept": True})


def crash_once(request, chunks):
    if request["attempt"] == 1:
        os._exit(42)
    return control({"recovered": True})


def crash(request, chunks):
    os._exit(43)


def cpu_bound(request, chunks):
    while True:
        pass


def memory_probe(request, chunks):
    try:
        allocation = bytearray(request["args"]["mib"] * 1024 * 1024)
    except MemoryError:
        return control({"allocation_denied": True})
    return control({"allocation_denied": False, "allocated_bytes": len(allocation)})


def spawn(request, chunks):
    return control({"spawned": True}, request["args"]["children"])


def peer_exchange(request, chunks):
    steps = request["args"]["steps"]
    if not isinstance(steps, list) or not 1 <= len(steps) <= 32:
        raise ValueError("peer_exchange expects 1 to 32 steps")
    progress = request.get("peer_progress")
    start = progress["step"] if progress else 0
    received = progress["received"] if progress else []
    tool_result = progress.get("tool_result") if progress else None
    for index in range(start, len(steps)):
        step = steps[index]
        action = step["action"]
        if action == "send":
            if "from_tool" in step:
                if tool_result is None:
                    raise ValueError("peer send needs a preceding sandbox result")
                value = {key: tool_result[key] for key in step["from_tool"]}
            else:
                value = step["value"]
            request["peer"]("send", step["channel"], to=step["to"], value=value, step=index)
        elif action == "recv":
            message = request["peer"]("recv", step["channel"], timeout=step.get("timeout", 2),
                                      source=step.get("from"), step=index)
            if "wait" in message:
                return {"peer_wait": {**message["wait"], "step": index, "received": received,
                                      "tool_result": tool_result}}
            if "expect" in step and message != step["expect"]:
                raise ValueError("unexpected message from peer")
            received.append(message)
        elif action == "tool":
            args = dict(step["args"])
            dependencies = {}
            if step.get("from_peer"):
                if not received:
                    raise ValueError("tool needs a preceding peer message")
                message = received[-1]
                dependencies[message["sender"]] = message["value"]
            tool_result = tool({**request, "args": args, "dependencies": dependencies}, chunks)["result"]
        elif action == "sandbox":
            args = dict(step["args"])
            if step.get("patch_from_peer"):
                if args.get("action") != "replace_and_exec" or not received:
                    raise ValueError("applying a peer patch requires a received message and replace_and_exec")
                patch = received[-1]["value"]
                args.update(old=patch["old"], new=patch["new"])
            tool_result = sandbox({"args": args, "sandbox_enabled": request["sandbox_enabled"]}, chunks)["result"]
            returncode = tool_result.get("returncode")
            request["emit"]("progress", {"kind": "peer_tool", "step": index, "returncode": returncode,
                                         "sandbox_ms": tool_result["sandbox_ms"]})
            if "expect_returncode" in step and returncode != step["expect_returncode"]:
                raise ValueError(f"unexpected sandbox exit code {returncode}: {tool_result.get('output', '')[-500:]}")
        else:
            raise ValueError("peer_exchange step must send, receive or run a tool")
        if action in ("sandbox", "tool") and request.get("durable_peer"):
            request["peer"]("checkpoint", None, step=index, tool_result=tool_result)
    return control({"received": received})


SAMPLE_INPUTS = ["  Straße  ", "ﬀ", "  OpenEuler ", ""]
EXPECTED = ["strasse", "ff", "openeuler", ""]


def normalize(value, variant):
    return value.strip().casefold() if variant == "casefold" else normalize_label(value)


def plan(request, chunks):
    return control({"issue": "Unicode labels must normalize consistently"}, [
        {"id": "analyze", "op": "analyze"},
        {"id": "propose", "op": "propose", "deps": ["analyze"], "resource": "model",
         "args": {"variant": "lower"}, "append": ["candidate A"]},
        {"id": "verify", "op": "verify", "deps": ["propose"], "args": {"candidate": "propose"}},
        {"id": "audit", "op": "crash_once", "retries": 1},
        {"id": "index", "op": "read_context"},
    ])


def analyze(request, chunks):
    failures = [value for value, expected in zip(SAMPLE_INPUTS, EXPECTED)
                if normalize(value, "lower") != expected]
    return control({"regressions": failures, "context_bytes": sum(map(len, chunks))})


def propose(request, chunks):
    time.sleep(0.08)
    return control({"variant": request["args"]["variant"], "backend": "mock"})


def verify(request, chunks):
    candidate = request["dependencies"][request["args"]["candidate"]]
    result = [normalize(value, candidate["variant"]) for value in SAMPLE_INPUTS]
    if result == EXPECTED:
        return control({"passed": True, "cases": len(EXPECTED)}, [
            {"id": "integrate", "op": "integrate", "deps": ["repair"],
             "args": {"candidate": "repair"}},
        ])
    if request["id"] != "verify":
        raise ValueError("repair failed the regression tests")
    return control({"passed": False, "expected": EXPECTED, "actual": result}, [
        {"id": "repair", "op": "propose", "resource": "model", "args": {"variant": "casefold"},
         "append": ["Unicode case folding"]},
        {"id": "verify-repair", "op": "verify", "deps": ["repair"], "args": {"candidate": "repair"}},
    ])


def integrate(request, chunks):
    variant = request["dependencies"][request["args"]["candidate"]]["variant"]
    original = Path(normalize_label.__code__.co_filename).read_text(encoding="utf-8")
    patched = original.replace(".lower()", f".{variant}()")
    patch = "".join(difflib.unified_diff(
        original.splitlines(keepends=True), patched.splitlines(keepends=True),
        "a/agentos/_example_labels.py", "b/agentos/_example_labels.py",
    ))
    return control({"patch": patch})


OPERATIONS = {operation.__name__: operation for operation in (
    read_context, sleep, crash_once, crash, cpu_bound, memory_probe, spawn, peer_exchange, tool,
    plan, analyze, propose, verify, integrate, sandbox,
    repository_plan, repository_feedback, repository_propose, repository_verify,
)}
OPERATIONS.update(MODEL_OPERATIONS)
