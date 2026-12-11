"""Linux resource limits and admission signals."""

import os
from pathlib import Path
import resource
import uuid


def pressure():
    readings = {}
    for kind in ("cpu", "memory", "io"):
        try:
            line = (Path("/proc/pressure") / kind).read_text().splitlines()[0]
            readings[kind] = float(line.split()[1].split("=")[1])
        except (OSError, IndexError, ValueError):
            pass
    return readings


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
            for name in ("cpu.max", "memory.max", "cpu.stat", "memory.events", "cgroup.procs")
        }

    @staticmethod
    def release(path):
        if path is not None:
            path.rmdir()


def doctor():
    release = Path("/etc/os-release")
    path = Path("/sys/fs/cgroup/cgroup.controllers")
    return {
        "os_release": dict(
            line.split("=", 1) for line in release.read_text().splitlines()
            if "=" in line and line.split("=", 1)[0] in {"ID", "PRETTY_NAME", "VERSION_ID"}
        ) if release.exists() else {},
        "kernel": os.uname().release,
        "cgroup_v2": path.exists(),
        "controllers": path.read_text().split() if path.exists() else [],
        "pressure_avg10": pressure(),
    }
