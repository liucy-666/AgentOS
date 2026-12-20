"""Prepare fixed Telecom reference actions and an offline tool workspace."""
import ast
from collections import Counter
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import zipfile

from .telecom_fetch import COMMIT, DOMAIN, FILES, TASKS, verify


def make_case(index, task):
    initial = task["initial_state"]
    criteria = task["evaluation_criteria"]
    number, = [a["arguments"]["phone_number"] for a in initial["initialization_actions"]
               if a["func_name"] == "set_user_info"]
    # One real read on each side also gives single-party fixes a diagnostic handoff.
    segments = [{"role": "user", "calls": [["check_status_bar", {}]], "initial": initial}]
    for action in criteria["actions"]:
        role = action["requestor"]
        if role not in ("assistant", "user"):
            raise ValueError(role)
        if role != segments[-1]["role"]:
            segments.append({"role": role, "calls": []})
        segments[-1]["calls"].append([action["name"], action["arguments"]])
    if len(segments) == 1:
        segments.append({"role": "assistant", "calls": []})
    segments[1]["calls"].insert(0, ["get_customer_by_phone", {"phone_number": number}])
    segments[-1]["checks"] = criteria["env_assertions"]
    for step, segment in enumerate(segments):
        segment.update(index=index, step=step)
    return {"id": index, "task": task["id"], "segments": segments}


def cases(source):
    tasks = json.loads((source / TASKS).read_bytes())
    if len({t["id"] for t in tasks}) != 50 or len(tasks) != 50:
        raise ValueError("expected 50 unique English Telecom tasks")
    return [make_case(i, t) for i, t in enumerate(tasks)]


def domain_module(source, filename, *, names=None):
    """Keep upstream models, methods and sync logic without importing the LLM SDK.

    The upstream decorators only expose tool schemas. Direct calls use the same
    method bodies. The generated code is isolated in this benchmark workspace.
    """
    module = ast.parse((source / filename).read_text(encoding="utf8"))
    kept = []
    for node in module.body:
        if isinstance(node, ast.ImportFrom) and (node.level or node.module.startswith(("tau2", "loguru"))):
            continue
        if isinstance(node, ast.If):
            continue
        if names and getattr(node, "name", None) not in names:
            continue
        if isinstance(node, ast.ClassDef):
            for method in node.body:
                if isinstance(method, ast.FunctionDef):
                    method.decorator_list = [d for d in method.decorator_list if not (
                        isinstance(d, ast.Call) and isinstance(d.func, ast.Name) and d.func.id == "is_tool")]
        kept.append(node)
    module.body = kept
    return ast.unparse(module) + "\n"


def workspace(cache, root):
    import tomllib

    source = cache / "upstream"
    for name in FILES:
        verify(name, (source / name).read_bytes())
    hashes = {line.split("sha256:")[1] for line in Path(__file__).with_name("telecom-wheels.txt")
              .read_text().splitlines() if "sha256:" in line}
    for wheel in (cache / "wheels").glob("*.whl"):
        digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
        if digest in hashes:
            hashes.remove(digest)
            with zipfile.ZipFile(wheel) as package:
                for name in package.namelist():
                    if name.endswith((".py", ".so")):
                        package.extract(name, root)
    if hashes:
        raise ValueError(f"missing pinned Telecom wheels: {hashes}")
    shutil.copyfile(source / "LICENSE", root / "LICENSE")
    shutil.copyfile(Path(__file__).with_name("telecom_tool.py"), root / "job.py")
    models = domain_module(source, "src/tau2/utils/pydantic_utils.py")
    models += "\nDB = BaseModelNoExtra\n"
    for filename in ("data_model", "user_data_model"):
        models += domain_module(source, DOMAIN + filename + ".py")
    (root / "models.py").write_text(models, encoding="utf8")
    tools = """from __future__ import annotations
from models import *
import logging
logger = logging.getLogger(__name__)
class ToolKitBase:
    def __init__(self, db):
        self.db = db
class Environment:
    def __init__(self, domain_name, policy, tools, user_tools):
        self.tools, self.user_tools = tools, user_tools
        self.sync_tools()
"""
    tools += domain_module(source, "src/tau2/utils/text_match.py")
    tools += domain_module(source, DOMAIN + "utils.py", names={"get_now", "get_today"})
    tools += "from datetime import datetime\n"
    for filename in ("tools", "user_tools"):
        tools += domain_module(source, DOMAIN + filename + ".py")
    tools += domain_module(source, DOMAIN + "environment.py", names={"TelecomEnvironment"})
    (root / "domain.py").write_text(tools, encoding="utf8")
    for stem in ("db", "user_db"):
        path = source / f"data/tau2/domains/telecom/{stem}.toml"
        (root / f"{stem}.json").write_text(json.dumps(tomllib.loads(path.read_text()), default=str))
    # Avoid repeating compilation of the Python dependencies on every invocation.
    subprocess.run(["/usr/bin/python3", "-m", "compileall", "-q", "-b", str(root)], check=True)
    for path in root.rglob("*.py"):
        path.unlink()


def prepare(cache, root):
    root.mkdir()
    work = root / "workspace"
    work.mkdir()
    workspace(cache, work)
    jobs = cases(cache / "upstream")
    golden = subprocess.run(["/usr/bin/python3", "-B", "job.pyc", "--reference"], cwd=work,
                            input=json.dumps(jobs), text=True, stdout=subprocess.PIPE, check=True)
    ref = json.loads(golden.stdout)
    for job, expected in zip(jobs, ref, strict=True):
        if not all(expected["checks"]) or not expected["checks"]:
            raise ValueError(f"failed reference assertions: {job['id']}, {expected}")
        job["expected"] = expected
    (root / "cases.json").write_text(json.dumps(jobs, sort_keys=True))
    print(COMMIT, len(jobs), "tasks,", Counter(len(j["segments"]) for j in jobs), "segments,",
          sum(len(s["calls"]) for j in jobs for s in j["segments"]), "calls,",
          sum(len(j["expected"]["checks"]) for j in jobs), "checks", flush=True)


if __name__ == "__main__":
    import sys
    prepare(*map(Path, sys.argv[1:]))
