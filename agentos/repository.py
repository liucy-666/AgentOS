"""Repair workflow over a read-only repository and sandboxed test runs."""

import difflib

from .model import complete, json_object
from .sandbox import run_sandbox


def child(request, name, op, args, *, deps=(), model=False):
    return {"id": name, "op": op, "args": args, "deps": list(deps),
            "resource": "model" if model else "tool",
            **{key: request[key] for key in ("cpu_seconds", "cpu_percent", "memory_mib", "timeout", "retries")}}


def repository_plan(request, _chunks):
    args = request["args"]
    prefix = request["id"]
    options = {name: args[name] for name in ("workspace", "path", "issue", "argv")}
    rounds = args.get("rounds", 3)
    if type(rounds) is not int or not 1 <= rounds <= 5 or len(prefix) > 80:
        raise ValueError("repository repair supports 1 to 5 rounds and a planner id of up to 80 characters")
    options.update(prefix=prefix, rounds=rounds, source=f"{prefix}.source", baseline=f"{prefix}.baseline",
                   search=f"{prefix}.search")
    return {"result": {"issue": args["issue"]}, "spawn": [
        child(request, options["source"], "sandbox", {
            "workspace": args["workspace"], "action": "read", "path": args["path"],
            "symbol": args.get("symbol"),
        }),
        child(request, options["search"], "sandbox", {
            "workspace": args["workspace"], "action": "search", "query": args.get("symbol") or args["path"],
        }),
        child(request, options["baseline"], "sandbox", {
            "workspace": args["workspace"], "action": "exec", "argv": args["argv"],
        }),
        child(request, f"{prefix}.feedback", "repository_feedback", options,
              deps=[options["source"], options["baseline"], options["search"]]),
    ]}


def next_attempt(request, options, number, previous):
    prefix = options["prefix"]
    propose = f"{prefix}.propose{number}"
    verify = f"{prefix}.verify{number}"
    deps = [options["source"], options["baseline"], options["search"]]
    if previous and previous not in deps:
        deps.append(previous)
    return [
        child(request, propose, "repository_propose", {**options, "previous": previous}, deps=deps, model=True),
        child(request, verify, "repository_verify", {**options, "candidate": propose, "round": number}, deps=[propose]),
    ]


def repository_feedback(request, _chunks):
    options = request["args"]
    baseline = request["dependencies"][options["baseline"]]
    if baseline["returncode"] == 0:
        return {"result": {"status": "baseline_passed", "patch": ""}}
    return {"result": {"status": "regression_observed", "returncode": baseline["returncode"]},
            "spawn": next_attempt(request, options, 1, options["baseline"])}


def repository_propose(request, _chunks):
    options = request["args"]
    deps = request["dependencies"]
    previous = deps[options["previous"]]
    payload = {"goal": options["issue"], "file": options["path"],
               "context": [deps[options["source"]]["text"]],
               "references": deps[options["search"]]["matches"][:12],
               "failure": previous["output"][-6000:]}
    data = json_object(complete(
        'Return a JSON object {"old":"exact existing source fragment","new":"its replacement"}. '
        "Use one minimal contiguous replacement in the supplied file. Copy the original verbatim. "
        "Use the test failure as evidence and preserve existing behavior outside the reported problem.",
        payload, request["timeout"], json_output=True, emit=request.get("emit"),
    ), "repository proposal")
    old, new = data.get("old"), data.get("new")
    if (not isinstance(old, str) or not old.strip() or not isinstance(new, str)
            or len(old) > 8192 or len(new) > 8192 or old not in payload["context"][0]):
        raise ValueError("candidate replacement must quote a source fragment of at most 8192 characters")
    return {"result": {"old": old, "new": new}}


def repository_verify(request, _chunks):
    options = request["args"]
    candidate = request["dependencies"][options["candidate"]]
    result = run_sandbox(options["workspace"], {
        "action": "replace_and_exec", "path": options["path"], "argv": options["argv"], **candidate,
    }, enabled=request["sandbox_enabled"])
    passed = result["returncode"] == 0
    if passed:
        path = options["path"]
        result["patch"] = "".join(difflib.unified_diff(result["before"].splitlines(keepends=True),
                                                       result["after"].splitlines(keepends=True),
                                                       f"a/{path}", f"b/{path}"))
    result.pop("before", None)
    result.pop("after", None)
    result["passed"] = passed
    if passed:
        return {"result": result}
    if options["round"] >= options["rounds"]:
        raise ValueError(f"repair attempts exhausted: {result['output'][-1200:]}")
    return {"result": result, "spawn": next_attempt(request, options, options["round"] + 1, request["id"])}
