"""Linux resource limits and admission signals."""

import os
from pathlib import Path
import resource
import shutil
import uuid


def pressure(cgroup=None):
    readings = {}
    for kind in ("cpu", "memory", "io"):
        try:
            path = cgroup / f"{kind}.pressure" if cgroup else Path("/proc/pressure") / kind
            line = path.read_text().splitlines()[0]
            readings[kind] = float(line.split()[1].split("=")[1])
        except (OSError, IndexError, ValueError):
            pass
    return readings


def delegated_service_root():
    """Use only a private systemd service cgroup, never a shared session."""
    group = next((line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines()
                  if line.startswith("0::/")), "")
    root = Path("/sys/fs/cgroup") / group.lstrip("/")
    if not group or root.name != "agentos.service" or ".." in root.parts:
        raise ValueError("--systemd requires a delegated agentos.service cgroup")
    controllers = (root / "cgroup.controllers").read_text().split()
    if not {"cpu", "memory", "pids"} <= set(controllers):
        raise ValueError("agentos.service needs Delegate=cpu memory pids in the user slice")
    launcher = root / "daemon"
    launcher.mkdir(exist_ok=True)
    (launcher / "cgroup.procs").write_text(str(os.getpid()))
    (root / "cgroup.subtree_control").write_text("+cpu +memory +pids")
    return root


def limits(cpu_seconds, memory_mib):
    for key, maximum in (
        (resource.RLIMIT_CPU, cpu_seconds),
        (resource.RLIMIT_AS, memory_mib * 1024 * 1024),
    ):
        _, inherited = resource.getrlimit(key)
        effective = maximum if inherited == resource.RLIM_INFINITY else min(maximum, inherited)
        resource.setrlimit(key, (effective, effective))
    return {
        "cpu_seconds": resource.getrlimit(resource.RLIMIT_CPU)[0],
        "address_space_bytes": resource.getrlimit(resource.RLIMIT_AS)[0],
    }


class Cgroups:
    """Use an optional, already delegated cgroup v2 subtree."""

    def __init__(self, root):
        self.root = Path(root) if root else None
        if self.root:
            enabled = set((self.root / "cgroup.subtree_control").read_text().split())
            if not {"cpu", "memory"} <= enabled:
                raise ValueError("cgroup root needs cpu and memory in cgroup.subtree_control")

    def attach(self, pid, spec):
        if not self.root:
            return None
        path = self.root / f"agentos-{pid}-{uuid.uuid4().hex[:8]}"
        path.mkdir()
        try:
            (path / "cpu.max").write_text(f"{spec.cpu_percent * 1000} 100000\n")
            (path / "memory.max").write_text(f"{spec.memory_mib * 1024 * 1024}\n")
            (path / "memory.high").write_text(f"{spec.memory_mib * 1024 * 1024 * 9 // 10}\n")
            if (path / "pids.max").exists():
                (path / "pids.max").write_text(f"{spec.pids_max}\n")
            if spec.io_max:
                (path / "io.max").write_text(spec.io_max + "\n")
            (path / "cgroup.procs").write_text(f"{pid}\n")
        except OSError:
            path.rmdir()
            raise
        return path

    @staticmethod
    def snapshot(path):
        if path is None:
            return {}
        return {
            name: (path / name).read_text().strip()
            for name in ("cpu.max", "memory.max", "memory.high", "pids.max", "io.max", "cpu.stat",
                         "memory.events", "cgroup.procs", "cgroup.freeze") if (path / name).exists()
        }

    @staticmethod
    def freeze(path, frozen):
        if path is None or not (path / "cgroup.freeze").exists():
            return False
        (path / "cgroup.freeze").write_text("1" if frozen else "0")
        return True

    @staticmethod
    def kill(path):
        if path is not None and (path / "cgroup.kill").exists():
            (path / "cgroup.kill").write_text("1")

    @staticmethod
    def release(path):
        if path is not None:
            path.rmdir()


def subtree_controllers(root):
    if not root:
        return set()
    try:
        return set((Path(root) / "cgroup.subtree_control").read_text().split())
    except OSError:
        return set()


def doctor(cgroup_root=None):
    release = Path("/etc/os-release")
    path = Path("/sys/fs/cgroup/cgroup.controllers")
    bwrap = shutil.which("bwrap")
    root = Path(cgroup_root) if cgroup_root else (
        Path(os.environ["AGENTOS_CGROUP_ROOT"]) if os.environ.get("AGENTOS_CGROUP_ROOT") else None
    )
    root_info = None
    if root is not None:
        enabled = subtree_controllers(root)
        exists = root.is_dir()
        writable = exists and os.access(root, os.W_OK | os.X_OK)
        root_info = {
            "path": str(root),
            "exists": exists,
            "writable": writable,
            "subtree_controllers": sorted(enabled),
            "sandbox_ready": bool(bwrap and writable and {"cpu", "memory", "pids"} <= enabled),
        }
    return {
        "os_release": dict(
            line.split("=", 1) for line in release.read_text().splitlines()
            if "=" in line and line.split("=", 1)[0] in {"ID", "PRETTY_NAME", "VERSION_ID"}
        ) if release.exists() else {},
        "kernel": os.uname().release,
        "cgroup_v2": path.exists(),
        "controllers": path.read_text().split() if path.exists() else [],
        "bwrap": bwrap,
        "cgroup_root": root_info,
        "pressure_avg10": pressure(),
    }
