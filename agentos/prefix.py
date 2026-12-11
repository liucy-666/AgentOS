"""Prefix affinity for independently addressable model backend slots."""

from dataclasses import dataclass, field
import os
from urllib.parse import urlsplit


@dataclass
class PrefixNode:
    children: dict = field(default_factory=dict)


@dataclass
class Backend:
    url: str
    root: PrefixNode = field(default_factory=PrefixNode)
    busy: bool = False
    entries: int = 0

    def matches(self, mode, blocks):
        node = self.root.children.get(mode)
        size = 0
        for block in blocks:
            if node is None or block.digest not in node.children:
                break
            node = node.children[block.digest]
            size += block.logical_bytes
        return size

    def record(self, mode, blocks):
        if self.entries >= 128:
            self.root = PrefixNode()
            self.entries = 0
        node = self.root.children.setdefault(mode, PrefixNode())
        for block in blocks:
            node = node.children.setdefault(block.digest, PrefixNode())
        self.entries += 1


class BackendPool:
    def __init__(self, urls):
        self.backends = [Backend(url) for url in urls]

    @classmethod
    def from_environment(cls):
        urls = list(dict.fromkeys(value.strip().rstrip("/") for value in
                                  os.getenv("AGENTOS_MODEL_BACKENDS", "").split(",") if value.strip()))
        for value in urls:
            url = urlsplit(value)
            if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
                    or url.query or url.fragment):
                raise ValueError("AGENTOS_MODEL_BACKENDS requires comma-separated HTTP(S) API prefixes")
        return cls(urls) if urls else None

    @staticmethod
    def mode(agent):
        return (agent.task.op, bool(agent.task.args.get("branch_report")), bool(agent.task.args.get("summarize")))

    def available(self):
        return any(not backend.busy for backend in self.backends)

    def affinity(self, agent):
        return max((backend.matches(self.mode(agent), agent.context) for backend in self.backends
                    if not backend.busy), default=0)

    def acquire(self, agent):
        possible = [backend for backend in self.backends if not backend.busy]
        backend = max(possible, key=lambda item: item.matches(self.mode(agent), agent.context))
        matching = backend.matches(self.mode(agent), agent.context)
        backend.busy = True
        self.backends.remove(backend)
        self.backends.append(backend)
        return backend.url, matching

    def release(self, agent, successful, blocks=()):
        backend = next(item for item in self.backends if item.url == agent.model_backend)
        if successful:
            backend.record(self.mode(agent), blocks)
        backend.busy = False
        agent.model_backend = None
