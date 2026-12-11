"""Immutable Linux-backed context blocks and the worker bootstrap protocol."""

import array
import fcntl
import json
import mmap
import os
import socket
import zlib
from dataclasses import dataclass


MAX_PACKET = 64 * 1024
MAX_BLOCKS = 128
SEALS = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL


@dataclass(frozen=True)
class Block:
    fd: int
    logical_bytes: int
    stored_bytes: int
    compressed: bool


class ContextStore:
    def __init__(self, *, compress=True):
        self.compress = compress
        self.blocks = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        for block in self.blocks:
            os.close(block.fd)
        self.blocks.clear()

    def block(self, data: bytes) -> Block:
        packed = zlib.compress(data, level=1) if self.compress else data
        compressed = len(packed) < len(data)
        payload = packed if compressed else data
        fd = os.memfd_create("agentos-context", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
        try:
            with os.fdopen(os.dup(fd), "wb") as stream:
                stream.write(payload)
            fcntl.fcntl(fd, fcntl.F_ADD_SEALS, SEALS)
        except BaseException:
            os.close(fd)
            raise
        block = Block(fd, len(data), len(payload), compressed)
        self.blocks.append(block)
        return block

    def fork(self, parent=(), *, append=(), replace=None):
        region = list(parent)
        if len(region) + len(append) > MAX_BLOCKS:
            raise ValueError("context exceeds the maximum number of blocks")
        replacements = {int(index): data for index, data in (replace or {}).items()}
        if any(index < 0 or index >= len(region) for index in replacements):
            raise ValueError("context replacement index is out of range")
        for index, data in replacements.items():
            region[index] = self.block(data.encode("utf-8"))
        region.extend(self.block(data.encode("utf-8")) for data in append)
        return tuple(region)

    def collect(self, contexts):
        referenced = {block.fd for context in contexts for block in context}
        for block in self.blocks:
            if block.fd not in referenced:
                os.close(block.fd)
        self.blocks[:] = [block for block in self.blocks if block.fd in referenced]

    @staticmethod
    def stats(contexts):
        references = [block for context in contexts for block in context]
        unique = {block.fd: block for block in references}
        return {
            "block_references": len(references),
            "unique_blocks": len(unique),
            "logical_bytes_with_independent_copies": sum(b.logical_bytes for b in references),
            "unique_logical_bytes": sum(b.logical_bytes for b in unique.values()),
            "stored_payload_bytes": sum(b.stored_bytes for b in unique.values()),
        }


def packet(value):
    encoded = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(encoded) > MAX_PACKET:
        raise ValueError("control packet exceeds 64 KiB")
    return encoded


def send_boot(channel, fields, blocks):
    channel.settimeout(0.5)
    descriptors = array.array("i", (block.fd for block in blocks))
    metadata = [[block.stored_bytes, block.compressed] for block in blocks]
    ancillary = [(socket.SOL_SOCKET, socket.SCM_RIGHTS, descriptors)] if blocks else []
    channel.sendmsg([packet({**fields, "blocks": metadata})], ancillary)
    channel.settimeout(None)


def receive_boot(channel, on_metadata):
    fds = array.array("i")
    data, messages, flags, _ = channel.recvmsg(
        MAX_PACKET, socket.CMSG_SPACE(MAX_BLOCKS * fds.itemsize), socket.MSG_CMSG_CLOEXEC
    )
    for level, kind, content in messages:
        if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
            fds.frombytes(content[: len(content) - len(content) % fds.itemsize])
    try:
        if not data or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
            raise ValueError("invalid worker bootstrap packet")
        fields = json.loads(data)
        metadata = fields.pop("blocks")
        if len(metadata) != len(fds):
            raise ValueError("context descriptor count mismatch")
        on_metadata(fields)
        chunks = []
        for fd, (size, compressed) in zip(fds, metadata):
            if size:
                with mmap.mmap(fd, size, flags=mmap.MAP_PRIVATE, prot=mmap.PROT_READ) as view:
                    payload = zlib.decompress(view) if compressed else view[:]
            else:
                payload = b""
            chunks.append(payload)
        return fields, chunks
    finally:
        for fd in fds:
            os.close(fd)
