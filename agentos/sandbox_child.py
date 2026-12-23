"""Read, search, or run an argv inside the isolated workspace."""

import ast
from difflib import unified_diff
import json
import os
from pathlib import Path
import selectors
import shutil
import subprocess
import sys
import tempfile


WORK = Path("/work")


def confined(name):
    path = (WORK / name).resolve()
    if not path.is_relative_to(WORK):
        raise ValueError("path must stay inside the sandbox workspace")
    return path


def run_command(args, *, stdin=subprocess.DEVNULL, strict=False, separate_stderr=False, cwd=None):
    if not isinstance(args, list) or not args or any(not isinstance(part, str) or "\0" in part for part in args):
        raise ValueError("command must be a nonempty argv array")
    output, errors = bytearray(), bytearray()
    stderr = subprocess.PIPE if separate_stderr else subprocess.STDOUT
    with subprocess.Popen(args, cwd=WORK if cwd is None else cwd, stdin=stdin,
                          stdout=subprocess.PIPE, stderr=stderr) as process:
        # Drain both pipes concurrently so a full diagnostic pipe cannot stall a tool.
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ, output)
            if separate_stderr:
                selector.register(process.stderr, selectors.EVENT_READ, errors)
            while selector.get_map():
                for key, _ in selector.select():
                    data = os.read(key.fd, 4096)
                    if not data:
                        selector.unregister(key.fileobj)
                        continue
                    key.data.extend(data)
                    if strict and len(output) + len(errors) > 48 * 1024:
                        process.kill()
                        raise ValueError("tool response exceeds 48 KiB")
                    if not strict:
                        del key.data[:-48 * 1024]
        code = process.wait()
        result = {"returncode": code, "output": output.decode("utf-8", errors="strict" if strict and not code else "replace")}
        if separate_stderr:
            result["stderr"] = errors.decode("utf-8", errors="replace")
        return result


def dispatch(request):
    shutil.copytree("/input", WORK, symlinks=True, dirs_exist_ok=True)
    action = request.get("action", "exec")
    if action == "tool":
        # A file avoids deadlocking when a tool writes before draining stdin.
        with tempfile.TemporaryFile() as source:
            source.write(json.dumps(request["payload"], allow_nan=False).encode() + b"\n")
            source.seek(0)
            result = run_command(request["argv"], stdin=source, strict=True, separate_stderr=True)
        if result["returncode"]:
            detail = (result.get("stderr") or result["output"])[-500:]
            raise ValueError(f"tool exited with code {result['returncode']}: {detail}")
        value = json.loads(result["output"])
        if not isinstance(value, dict):
            raise ValueError("tool must print one JSON object")
        json.dumps(value, allow_nan=False)
        return {"value": value}
    if action == "read":
        path = confined(request["path"])
        with path.open(encoding="utf-8") as stream:
            text = stream.read(256 * 1024)
        symbol = request.get("symbol")
        if symbol:
            node = next((item for item in ast.parse(text).body
                         if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                         and item.name == symbol), None)
            if node is None:
                raise ValueError(f"source symbol {symbol!r} was not found")
            text = "".join(text.splitlines(keepends=True)[node.lineno - 1:node.end_lineno])
        return {"path": str(path.relative_to(WORK)), "text": text[:64 * 1024]}
    if action == "search":
        query = request["query"].casefold()
        if not query:
            raise ValueError("search query must be nonempty")
        matches = []
        for path in sorted(WORK.rglob("*.py")):
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
                continue
            for lineno, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if query in line.casefold():
                    matches.append({"file": str(path.relative_to(WORK)), "line": lineno, "text": line[:240]})
                    if len(matches) == 64:
                        return {"matches": matches}
        return {"matches": matches}
    if action == "exec":
        return run_command(request["argv"])
    if action == "replace_and_exec":
        path = confined(request["path"])
        before = path.read_text(encoding="utf-8")
        old, new = request["old"], request["new"]
        if not old or before.count(old) != 1:
            return {"returncode": 125, "output": "replacement must match exactly one source fragment"}
        after = before.replace(old, new, 1)
        path.write_text(after, encoding="utf-8")
        name = path.relative_to(WORK).as_posix()
        diff = unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                            f"a/{name}", f"b/{name}")
        patch = "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in diff)
        return {**run_command(request["argv"]), "patch": patch}
    raise ValueError(f"unknown sandbox action {action!r}")


def main():
    try:
        request = json.load(sys.stdin)
        print(json.dumps({"result": dispatch(request)}, ensure_ascii=False))
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(json.dumps({"error": str(error)}))
        return 1
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
