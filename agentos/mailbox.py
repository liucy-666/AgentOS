"""Bounded, workflow-local messaging between workers."""

import asyncio

from .context import json_bytes


MAX_MESSAGE = 32 * 1024
MAX_INBOX = 8
MAX_PENDING = 64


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
        self.inboxes = {(name, member): asyncio.Queue(MAX_INBOX)
                        for name, members in self.members.items() for member in members}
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
        if inbox.full() or self.pending >= MAX_PENDING:
            raise ValueError("peer mailbox is full")
        inbox.put_nowait(({"sender": sender, "value": value}, size))
        self.pending += 1
        return size

    async def receive(self, name, member, timeout):
        self.authorize(name, member)
        if type(timeout) not in (int, float) or not 0.05 <= timeout <= 5:
            raise ValueError("peer receive timeout must be in [0.05, 5] seconds")

        async def dequeue():
            message = await self.inboxes[name, member].get()
            self.pending -= 1
            return message

        try:
            return await asyncio.wait_for(dequeue(), timeout)
        except asyncio.TimeoutError as error:
            raise ValueError("peer receive timed out") from error

    def discard(self, member):
        for name, members in self.members.items():
            if member not in members:
                continue
            inbox = self.inboxes[name, member]
            while not inbox.empty():
                inbox.get_nowait()
                self.pending -= 1
