"""Runs inside the sandbox. Each handoff carries the actual two updated databases."""
import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import uuid


def fingerprint(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def apply(env, side, name, args):
    target = {"user": env.user_tools, "assistant": env.tools}[side]
    result = getattr(target, name)(**args)
    env.sync_tools()
    return result.model_dump(mode="json") if hasattr(result, "model_dump") else result


def initialize(segment, state):
    import domain
    from models import TelecomDB, TelecomUserDB, update_pydantic_model_with_dict
    if state is None:
        db = TelecomDB.model_validate_json(Path("db.json").read_bytes())
        user = TelecomUserDB.model_validate_json(Path("user_db.json").read_bytes())
        init = segment["initial"]["initialization_data"]
        if init["agent_data"]:
            db = update_pydantic_model_with_dict(db, init["agent_data"])
        if init["user_data"]:
            user = update_pydantic_model_with_dict(user, init["user_data"])
    else:
        db = TelecomDB.model_validate(state["db"])
        user = TelecomUserDB.model_validate(state["user"])
    env = domain.TelecomEnvironment("telecom", "", domain.TelecomTools(db), domain.TelecomUserTools(user))
    if state is None:
        for call in segment["initial"]["initialization_actions"]:
            apply(env, call["env_type"], call["func_name"], call["arguments"])
    return env


def advance(env, segment, previous):
    import domain
    index, step = segment["index"], segment["step"]
    # Fix only the random suffix on newly created draft bills for paired comparisons.
    ids = iter(range(100))
    domain.uuid = SimpleNamespace(uuid4=lambda: uuid.uuid5(uuid.NAMESPACE_OID, f"{index}/{step}/{next(ids)}"))
    if step == 0:
        if previous is not None:
            raise ValueError("unexpected predecessor")
        chain, count = "", 0
    else:
        if previous["index"] != index or previous["step"] + 1 != step:
            raise ValueError("wrong case or step")
        chain, count = previous["chain"], previous["count"]
    for name, args in segment["calls"]:
        value = apply(env, segment["role"], name, args)
        chain = fingerprint([chain, segment["role"], name, args, value])
        count += 1
    checks = [apply(env, c["env_type"], c["func_name"], c["arguments"]) == c["assert_value"]
              for c in segment.get("checks", [])]
    state = {"db": env.tools.db.model_dump(mode="json"), "user": env.user_tools.db.model_dump(mode="json")}
    output = {"index": index, "step": step, "chain": chain, "count": count}
    if "checks" in segment:
        output.update(checks=checks, digest=fingerprint(state))
    else:
        output["state"] = state
    return output


def reference(job):
    """Run the same reference actions uninterrupted, without restoring a snapshot."""
    env = initialize(job["segments"][0], None)
    packet = None
    for segment in job["segments"]:
        packet = advance(env, segment, packet)
    return packet


if __name__ == "__main__":
    value = json.load(sys.stdin)
    if sys.argv[1:] == ["--reference"]:
        print(json.dumps([reference(job) for job in value]))
    else:
        segment = value["input"]
        peer = "user" if segment["role"] == "assistant" else "assistant"
        previous = value["dependencies"][peer]["packet"] if segment["step"] else None
        env = initialize(segment, previous["state"] if previous else None)
        print(json.dumps({"packet": advance(env, segment, previous)}))
