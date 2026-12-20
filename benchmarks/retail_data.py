"""Pin public inputs and stage the upstream tools as a minimal offline sandbox."""
import ast
import hashlib
import io
import json
import math
from pathlib import Path
import shutil
import tarfile
import urllib.request


ENGINES = ("linux", "langgraph", "autogen", "crewai", "aios-fifo", "aios-rr", "agentos")


def percentile(values, p):
    return sorted(values)[math.ceil(len(values) * p) - 1] if values else None


SOURCES = {
    "tau-bench": ("sierra-research/tau-bench", "59a200c6d575d595120f1cb70fea53cef0632f6b",
                  "03ba20e51590dd5f117bcb8b209f02c90035a44a0d2456da21b20eed6cf2322c"),
    "AIOS": ("agiresearch/AIOS", "292d98f78c835499df18cdb6de6325bba1895862",
             "02c8caeebb595123e2d356eb9a7eb91ab10f4166166ba7c78488c96e99e0364b"),
}


def ensure_sources(cache, *, only=None):
    cache.mkdir(parents=True, exist_ok=True)
    for name in (SOURCES if only is None else only):
        repo, commit, digest = SOURCES[name]
        archive = cache / (name + ".tgz")
        if not archive.exists():
            url = f"https://codeload.github.com/{repo}/tar.gz/{commit}"
            with urllib.request.urlopen(url, timeout=90) as response:
                raw = response.read(32 * 1024 * 1024)
            if hashlib.sha256(raw).hexdigest() != digest:
                raise ValueError(f"unexpected archive digest for {name}")
            archive.write_bytes(raw)
        raw = archive.read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError(f"unexpected archive digest for {name}")
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
            for item in tar:
                if not item.isfile():
                    continue
                path = Path(*Path(item.name).parts[1:])
                if path.is_absolute() or ".." in path.parts:
                    raise ValueError("unsafe archive member")
                if not str(path).startswith(("aios/", "tau_bench/envs/", "historical_trajectories/gpt-4o-retail")):
                    continue
                target = cache / name / path
                data = tar.extractfile(item).read()
                if target.exists():
                    if data != target.read_bytes():
                        raise ValueError(f"locally modified source: {target}")
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)


def workspace(cache, root):
    env = Path("tau_bench/envs")
    source = cache / "tau-bench" / env
    for part in ("tools", "data"):
        shutil.copytree(source / "retail" / part, root / env / "retail" / part)
    shutil.copyfile(source / "tool.py", root / env / "tool.py")
    shutil.copyfile(Path(__file__).with_name("retail_tool.py"), root / "job.py")
    # Load the two original hash functions without importing online simulators.
    code = (source / "base.py").read_text()
    functions = [ast.get_source_segment(code, item) for item in ast.parse(code).body
                 if isinstance(item, ast.FunctionDef) and item.name in ("to_hashable", "consistent_hash")]
    if len(functions) != 2:
        raise ValueError("unexpected upstream evaluator")
    (root / "state_hash.py").write_text("from __future__ import annotations\nfrom hashlib import sha256\n"
                                       + "\n".join(functions))


def cases(cache, trial):
    path = cache / "tau-bench/historical_trajectories/gpt-4o-retail.json"
    traces = sorted((r for r in json.loads(path.read_bytes()) if r["trial"] == trial), key=lambda r: r["task_id"])
    if [r["task_id"] for r in traces] != list(range(115)):
        raise ValueError("expected one trajectory per retail task")
    for trace in traces:
        calls, results = [], []
        for message in trace["traj"]:
            if message["role"] == "tool":
                results.append((message["tool_call_id"], hashlib.sha256(message["content"].encode()).hexdigest()))
            for call in message.get("tool_calls") or []:
                fn = call["function"]
                calls.append((call["id"], fn["name"], json.loads(fn["arguments"])))
        if [c[0] for c in calls] != [r[0] for r in results]:
            raise ValueError("mismatched tool call IDs")
        expected = trace["info"]["task"]["actions"]
        audit = {"task_id": trace["task_id"], "observations": [r[1] for r in results],
                 "actions": [[a["name"], a["kwargs"]] for a in expected if a["name"] != "transfer_to_human_agents"]}
        yield {"replay": {"actions": [[name, args] for _, name, args in calls]}, "audit": audit}
