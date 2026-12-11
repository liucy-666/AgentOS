"""Trusted worker operations and a deterministic software maintenance scenario."""

import difflib
import hashlib
import os
from pathlib import Path
import time

from ._example_labels import normalize_label
from .model import MODEL_OPERATIONS
from .repository import repository_feedback, repository_plan, repository_propose, repository_verify
from .sandbox import sandbox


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
    received = []
    for step in steps:
        action, name = step["action"], step["channel"]
        if action == "send":
            request["peer"]("send", name, to=step["to"], value=step["value"])
        elif action == "recv":
            message = request["peer"]("recv", name, timeout=step.get("timeout", 2))
            if "expect" in step and message != step["expect"]:
                raise ValueError("unexpected message from peer")
            received.append(message)
        else:
            raise ValueError("peer_exchange step must send or receive")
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
    read_context, sleep, crash_once, crash, cpu_bound, memory_probe, spawn, peer_exchange,
    plan, analyze, propose, verify, integrate, sandbox,
    repository_plan, repository_feedback, repository_propose, repository_verify,
)}
OPERATIONS.update(MODEL_OPERATIONS)
