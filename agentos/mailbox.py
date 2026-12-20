"""Bounded, workflow-local messaging between workers."""

import asyncio
from collections import deque

from .context import json_bytes


MAX_MESSAGE = 32 * 1024
MAX_INBOX = 8
MAX_PENDING = 64


def receive_timeout(value):
    if type(value) not in (int, float) or not 0.05 <= value <= 600:
        raise ValueError("peer receive timeout must be in [0.05, 600] seconds")
    return value


def channel_members(channels, task_ids):
    if not isinstance(channels, list) or len(channels) > 16:
        raise ValueError("channels must be a list of up to 16 channel objects")
    members_by_channel = {}
    for channel in channels:
        if not isinstance(channel, dict) or set(channel) != {"name", "members"}:
            raise ValueError("each channel requires name and members")
        name, members = channel["name"], channel["members"]
        if not isinstance(name, str) or not 1 <= len(name) <= 64 or name in members_by_channel:
            raise ValueError("each channel requires a unique name of 1 to 64 characters")
        if (not isinstance(members, list) or not 2 <= len(members) <= 16
                or any(not isinstance(member, str) or member not in task_ids for member in members)
                or len(set(members)) != len(members)):
            raise ValueError(f"{name}: channel requires 2 to 16 distinct declared task IDs")
        members_by_channel[name] = set(members)
    return members_by_channel


class Mailboxes:
    def __init__(self, channels, task_ids):
        self.members = channel_members(channels, task_ids)
        self.inboxes = {(name, member): deque()
                        for name, members in self.members.items() for member in members}
        self.arrived = {key: asyncio.Event() for key in self.inboxes}
        self.pending = 0

    def authorize(self, name, member):
        if not isinstance(name, str) or member not in self.members.get(name, ()):
            raise ValueError("task is not a member of the requested channel")

    def send(self, name, sender, target, value):
        self.authorize(name, sender)
        if target == sender or not isinstance(target, str):
            raise ValueError("recipient must be another channel member")
        self.authorize(name, target)
        size = len(json_bytes(value))
        if size > MAX_MESSAGE:
            raise ValueError("peer message exceeds 32 KiB")
        inbox = self.inboxes[name, target]
        if len(inbox) >= MAX_INBOX or self.pending >= MAX_PENDING:
            raise ValueError("peer mailbox is full")
        inbox.append(({"sender": sender, "value": value}, size))
        self.pending += 1
        self.arrived[name, target].set()
        return size

    def only_sender(self, name, member):
        self.authorize(name, member)
        peers = self.members[name] - {member}
        return next(iter(peers)) if len(peers) == 1 else None

    def matching_index(self, name, member, source=None):
        self.authorize(name, member)
        if source is not None:
            if not isinstance(source, str) or source == member:
                raise ValueError("receive source must be another channel member")
            self.authorize(name, source)
        return next((i for i, (message, _) in enumerate(self.inboxes[name, member])
                     if source is None or message["sender"] == source), None)

    def snapshot(self, target):
        return [{"channel": name, **message} for (name, member), items in self.inboxes.items()
                if member == target for message, _ in items]

    def restore(self, target, messages):
        for message in messages:
            self.send(message["channel"], message["sender"], target, message["value"])

    def take(self, name, member, source=None):
        index = self.matching_index(name, member, source)
        if index is None:
            return None
        inbox = self.inboxes[name, member]
        message = inbox[index]
        del inbox[index]
        self.pending -= 1
        if not inbox:
            self.arrived[name, member].clear()
        return message

    async def receive(self, name, member, timeout, *, wait=True, yield_when=None, deadline=None, source=None):
        self.authorize(name, member)
        receive_timeout(timeout)
        arrived = self.arrived[name, member]
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout if deadline is None else deadline
        while (delivery := self.take(name, member, source)) is None:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise ValueError("peer receive timed out")
            if not wait or (yield_when and yield_when()):
                return None
            # Each target has a single consumer. An unmatched queued message
            # must not keep the event set while awaiting another producer.
            arrived.clear()
            try:
                await asyncio.wait_for(arrived.wait(), min(0.025, remaining) if yield_when else remaining)
            except asyncio.TimeoutError:
                pass
        return delivery

    def discard(self, member):
        for name, members in self.members.items():
            if member not in members:
                continue
            inbox = self.inboxes[name, member]
            self.pending -= len(inbox)
            inbox.clear()
            self.arrived[name, member].clear()
