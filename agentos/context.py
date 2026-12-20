"""Immutable Linux-backed context blocks and worker IPC."""

import array
import fcntl
from hashlib import sha256
import json
import mmap
import os
import socket
import zlib
from dataclasses import dataclass, replace


MAX_PACKET = 64 * 1024
INLINE_PAYLOAD = 16 * 1024
MAX_PAYLOAD = 16 * 1024 * 1024
MAX_BLOCKS = 128
# Portable Python builds sometimes omit these Linux UAPI constants. The
# kernel still has to set and verify all four seals or the operation fails.
ADD_SEALS = getattr(fcntl, "F_ADD_SEALS", 1033)
GET_SEALS = getattr(fcntl, "F_GET_SEALS", 1034)
SEALS = (getattr(fcntl, "F_SEAL_WRITE", 8) | getattr(fcntl, "F_SEAL_GROW", 4)
         | getattr(fcntl, "F_SEAL_SHRINK", 2) | getattr(fcntl, "F_SEAL_SEAL", 1))


def sealed_memfd(name, data):
    fd = os.memfd_create(name, os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    try:
        with os.fdopen(os.dup(fd), "wb") as stream:
            stream.write(data)
        fcntl.fcntl(fd, ADD_SEALS, SEALS)
    except BaseException:
        os.close(fd)
        raise
    return fd


@dataclass(frozen=True)
class Block:
    fd: int
    logical_bytes: int
    stored_bytes: int
    compressed: bool
    digest: str
    offset: int = 0
    source_bytes: int | None = None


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
        fd = sealed_memfd("agentos-context", payload)
        block = Block(fd, len(data), len(payload), compressed, sha256(data).hexdigest())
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
    def window(block, start, end):
        if not 0 <= start <= end <= block.logical_bytes:
            raise ValueError("context window is outside the source block")
        if start == 0 and end == block.logical_bytes:
            return block
        offset = start + block.offset
        identity = f"{block.digest}:{offset}:{end - start}"
        return replace(block, logical_bytes=end - start, offset=offset,
                       source_bytes=block.logical_bytes if block.source_bytes is None else block.source_bytes,
                       digest=sha256(identity.encode()).hexdigest())

    @staticmethod
    def stats(contexts):
        references = [block for context in contexts for block in context]
        unique = {block.fd: block for block in references}
        return {
            "block_references": len(references),
            "unique_blocks": len(unique),
            "logical_bytes_with_independent_copies": sum(b.logical_bytes for b in references),
            "unique_logical_bytes": sum(b.logical_bytes if b.source_bytes is None else b.source_bytes
                                        for b in unique.values()),
            "stored_payload_bytes": sum(b.stored_bytes for b in unique.values()),
        }


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")


def send_packet(channel, fields, payload=None, *, blocks=()):
    """Send inline metadata and, for large JSON payloads, one sealed descriptor."""
    frame = {"fields": fields}
    descriptors = array.array("i", (block.fd for block in blocks))
    if blocks:
        frame["blocks"] = [[block.stored_bytes, block.compressed, block.offset, block.logical_bytes]
                           for block in blocks]
    payload_data = None if payload is None else json_bytes(payload)
    payload_fd = None
    try:
        if payload_data is not None and len(payload_data) > MAX_PAYLOAD:
            raise ValueError("IPC payload exceeds 16 MiB")
        if payload_data is not None and len(payload_data) > INLINE_PAYLOAD:
            payload_fd = sealed_memfd("agentos-ipc", payload_data)
            descriptors.append(payload_fd)
            frame["payload_bytes"] = len(payload_data)
        elif payload is not None:
            frame["payload"] = payload
        control = json_bytes(frame)
        if len(control) > MAX_PACKET:
            raise ValueError("IPC control packet exceeds 64 KiB")
        ancillary = [(socket.SOL_SOCKET, socket.SCM_RIGHTS, descriptors)] if descriptors else []
        if channel.sendmsg([control], ancillary) != len(control):
            raise OSError("incomplete IPC control packet")
    finally:
        if payload_fd is not None:
            os.close(payload_fd)


def read_sealed(fd, size, *, compressed=False, offset=0, length=None):
    if type(size) is not int or size < 0 or os.fstat(fd).st_size != size:
        raise ValueError("IPC descriptor size does not match its metadata")
    if fcntl.fcntl(fd, GET_SEALS) & SEALS != SEALS:
        raise ValueError("IPC descriptor is not sealed")
    if not size:
        if offset or length:
            raise ValueError("IPC context view exceeds its source block")
        return b""
    with mmap.mmap(fd, size, flags=mmap.MAP_PRIVATE, prot=mmap.PROT_READ) as view:
        source = zlib.decompress(view) if compressed else view
        end = len(source) if length is None else offset + length
        if end > len(source):
            raise ValueError("IPC context view exceeds its source block")
        return source[offset:end]


def receive_packet(channel, *, allow_context=False, on_metadata=None):
    fds = array.array("i")
    max_descriptors = 1 + (MAX_BLOCKS if allow_context else 0)
    data, messages, flags, _ = channel.recvmsg(
        MAX_PACKET, socket.CMSG_SPACE(max_descriptors * fds.itemsize), socket.MSG_CMSG_CLOEXEC
    )
    for level, kind, content in messages:
        if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
            fds.frombytes(content[: len(content) - len(content) % fds.itemsize])
    try:
        if flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
            raise ValueError("truncated IPC control packet or descriptor list")
        if not data:
            raise EOFError("worker closed IPC")
        frame = json.loads(data)
        if not isinstance(frame, dict) or not isinstance(frame.get("fields"), dict):
            raise ValueError("IPC packet requires a metadata object")
        fields = frame["fields"]
        blocks = frame.get("blocks", [])
        if not isinstance(blocks, list) or len(blocks) > MAX_BLOCKS or (blocks and not allow_context):
            raise ValueError("invalid IPC context descriptor metadata")
        offloaded = "payload_bytes" in frame
        if len(fds) != len(blocks) + int(offloaded):
            raise ValueError("IPC descriptor count does not match its metadata")
        if on_metadata is not None:
            on_metadata(fields)
        payload = frame.get("payload")
        if offloaded:
            size = frame["payload_bytes"]
            if "payload" in frame or type(size) is not int or not INLINE_PAYLOAD < size <= MAX_PAYLOAD:
                raise ValueError("invalid IPC payload size")
            payload = json.loads(read_sealed(fds[-1], size))
        if payload is not None and not isinstance(payload, dict):
            raise ValueError("IPC payload must be an object")
        chunks = []
        for fd, metadata in zip(fds, blocks):
            if not isinstance(metadata, list) or len(metadata) != 4 or type(metadata[1]) is not bool:
                raise ValueError("invalid IPC context block metadata")
            size, compressed, offset, length = metadata
            if type(offset) is not int or type(length) is not int or min(offset, length) < 0:
                raise ValueError("invalid IPC context view bounds")
            chunks.append(read_sealed(fd, size, compressed=compressed, offset=offset, length=length))
        return fields, payload, chunks
    finally:
        for fd in fds:
            os.close(fd)
