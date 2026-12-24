"""Check duplicate nonempty lines in a local UTF-8 document using two isolated roles."""
import json
from pathlib import Path
import sys


def worker(role):
    data = json.load(sys.stdin)
    if role in ("normalize", "duplicates"):
        text = data["context"][0]
        if role == "duplicates":
            # goal --context-file adds a filename header before the document.
            text = text.partition("\n")[2]
        lines = [line.strip().casefold() for line in text.splitlines()]
        if role == "normalize":
            return {"lines": lines}
    else:
        lines = data["dependencies"]["normalize"]["lines"]
    first, duplicates = {}, []
    for number, text in enumerate(lines, 1):
        if text and text in first:
            duplicates.append([first[text], number])
        elif text:
            first[text] = number
    return {"line_count": len(lines), "duplicates": duplicates}


def review(path):
    from agentos.client import Client
    text = path.read_text(encoding="utf8")
    if len(text.encode("utf8")) > 8192:
        raise ValueError("this example accepts up to 8 KiB of UTF-8")
    tasks = [{"id": role, "op": "tool", "args": {"workspace": str(Path(__file__).resolve().parent),
              "argv": ["python3", "text_review.py", "--worker", role]},
              "deps": [] if role == "normalize" else ["normalize"],
              "context_indices": [0] if role == "normalize" else []} for role in ("normalize", "review")]
    outcome = Client().run({"context": [text], "tasks": tasks})
    if outcome["status"] != "SUCCEEDED":
        raise SystemExit(f"workflow {outcome['id']} failed. See agentctl ps {outcome['id']}")
    return outcome["result"]["states"]["review"]["result"]


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--worker":
        result = worker(sys.argv[2])
    elif len(sys.argv) == 2:
        result = review(Path(sys.argv[1]))
    else:
        raise SystemExit("usage: python examples/text_review.py FILE")
    print(json.dumps(result, ensure_ascii=False))
