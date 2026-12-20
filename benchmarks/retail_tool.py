"""Two roles in isolated workspaces, using the upstream τ-bench retail tools."""
from hashlib import sha256
import json
import sys

from tau_bench.envs.retail.data import load_data
from tau_bench.envs.retail.tools import ALL_TOOLS
from state_hash import consistent_hash, to_hashable


def execute(actions):
    tools = {tool.get_info()["function"]["name"]: tool.invoke for tool in ALL_TOOLS}
    db = load_data()
    observations = []
    for name, arguments in actions:
        if name not in tools:
            result = f"Unknown action {name}"
        else:
            try:
                result = tools[name](data=db, **arguments)
            except Exception as error:
                result = f"Error: {error}"
        observations.append(sha256(result.encode()).hexdigest())
    return {"db": consistent_hash(to_hashable(db)), "observations": observations}


def main():
    request = json.load(sys.stdin)
    data = request["input"]
    result = execute(data["actions"])
    if sys.argv[1] == "replay":
        print(json.dumps(result))
        return
    actual = request["dependencies"]["replay"]
    if len(actual["observations"]) != len(data["observations"]):
        raise ValueError("truncated trace")
    print(json.dumps({
        "task_id": data["task_id"], "db": actual["db"], "reference_db": result["db"],
        "state_match": actual["db"] == result["db"],
        "calls": len(actual["observations"]),
        "observations": actual["observations"],
        "observation_matches": sum(a == b for a, b in zip(actual["observations"], data["observations"])),
    }))


if __name__ == "__main__":
    main()
