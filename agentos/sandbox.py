"""Launch a fail-closed Linux workspace sandbox through bubblewrap."""

import fnmatch
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import time


WORKSPACE_LIMIT = 64 * 1024 * 1024
EXCLUDED = (".git", ".env", ".env.*", "__pycache__", ".venv", ".references", "ccfa-workfiles")


def copy_workspace(root, destination):
    remaining = WORKSPACE_LIMIT
    entries = 0
    for directory, folders, files in os.walk(root):
        current = Path(directory)
        folders[:] = [name for name in folders if not (current / name).is_symlink()
                      and not any(fnmatch.fnmatchcase(name, pattern) for pattern in EXCLUDED)]
        output = destination / current.relative_to(root)
        output.mkdir(exist_ok=True)
        entries += len(folders) + len(files)
        if entries > 10_000:
            raise ValueError("sandbox workspace exceeds 10000 entries")
        for name in files:
            if any(fnmatch.fnmatchcase(name, pattern) for pattern in EXCLUDED):
                continue
            source = current / name
            if not stat.S_ISREG(source.lstat().st_mode):
                continue
            descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, "rb") as stream:
                source_info = os.fstat(stream.fileno())
                if not stat.S_ISREG(source_info.st_mode):
                    continue
                target = output / name
                with target.open("wb") as copy:
                    while chunk := stream.read(64 * 1024):
                        remaining -= len(chunk)
                        if remaining < 0:
                            raise ValueError("sandbox workspace exceeds 64 MiB")
                        copy.write(chunk)
                target.chmod(source_info.st_mode & 0o777)


def run_sandbox(workspace, args, *, enabled):
    if not enabled:
        raise ValueError("sandbox requires a delegated cgroup v2 with cpu, memory and pids enabled")
    bubblewrap = shutil.which("bwrap")
    if not bubblewrap:
        raise ValueError("sandbox requires bubblewrap on the host")
    root = Path(workspace).resolve(strict=True)
    if not root.is_dir() or root in (Path("/"), Path.home().resolve()):
        raise ValueError("sandbox requires an explicit project workspace")
    runner = Path(__file__).with_name("sandbox_child.py").resolve()
    command = [bubblewrap, "--unshare-all", "--unshare-user", "--die-with-parent", "--new-session",
               "--cap-drop", "ALL", "--clearenv", "--setenv", "PATH", "/usr/bin:/bin",
               "--setenv", "HOME", "/tmp", "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
               "--setenv", "PYTHONUTF8", "1", "--ro-bind", "/usr", "/usr", "--proc", "/proc",
               "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/work", "--ro-bind", str(runner), "/runner.py"]
    for name in ("bin", "sbin", "lib", "lib64"):
        path = Path("/") / name
        if path.is_symlink():
            command += ["--symlink", str(path.readlink()), str(path)]
        elif path.is_dir():
            command += ["--ro-bind", str(path), str(path)]
    if Path("/etc/ld.so.cache").is_file():
        command += ["--ro-bind", "/etc/ld.so.cache", "/etc/ld.so.cache"]
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="agentos-input-") as snapshot, tempfile.TemporaryFile() as input_stream:
        copy_workspace(root, Path(snapshot))
        command += ["--ro-bind", snapshot, "/input", "--chdir", "/work", "--", "/usr/bin/python3", "-I", "/runner.py"]
        input_stream.write(json.dumps(args, ensure_ascii=False).encode("utf-8"))
        input_stream.seek(0)
        with subprocess.Popen(command, stdin=input_stream, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as child:
            output = child.stdout.read(1024 * 1024 + 1)
            if len(output) > 1024 * 1024:
                child.kill()
                raise ValueError("sandbox response exceeds 1 MiB")
            returncode = child.wait()
    try:
        result = json.loads(output)
    except ValueError as error:
        raise ValueError(f"sandbox setup failed with code {returncode}: {output[:800].decode(errors='replace')}") from error
    if returncode:
        raise ValueError(f"sandbox failed: {result.get('error', returncode)}")
    return {**result["result"], "sandbox_ms": round((time.monotonic() - started) * 1000, 3)}


def sandbox(request, _chunks):
    args = request["args"]
    result = run_sandbox(args["workspace"], args, enabled=request["sandbox_enabled"])
    if args.get("check") and result.get("returncode", 0):
        raise ValueError(f"command exited with code {result['returncode']}: {result['output'][-1400:]}")
    return {"result": result}


def tool(request, chunks):
    """Execute an application-defined JSON tool without importing user code."""
    args = request["args"]
    payload = {"input": args.get("input"), "dependencies": request["dependencies"],
               "context": [block.decode("utf-8") for block in chunks]}
    result = run_sandbox(args["workspace"], {"action": "tool", "argv": args["argv"], "payload": payload},
                         enabled=request["sandbox_enabled"])
    if "emit" in request:
        request["emit"]("progress", {"kind": "tool", "sandbox_ms": result["sandbox_ms"]})
    return {"result": result["value"]}
