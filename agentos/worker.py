"""Single activation worker entered by the runtime."""

import ctypes
import os
import signal
import socket
import sys

from .context import receive_packet, send_packet
from .resources import limits
from .workload import OPERATIONS


def main():
    if len(sys.argv) == 3:
        expected_parent = int(sys.argv[2])
        # PR_SET_PDEATHSIG also covers an abrupt daemon death. Check the parent
        # again after registering the signal to close the fork/setup race.
        if ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "could not set worker parent-death signal")
        if os.getppid() != expected_parent:
            return 1
    with socket.socket(fileno=int(sys.argv[1])) as channel:
        try:
            # Bootstrap metadata is small. The declared limit applies before
            # the worker materializes any context blocks or runs the handler.
            fields, payload, chunks = receive_packet(
                channel, allow_context=True, on_metadata=lambda data: send_packet(
                    channel, {"type": "limits", "limits": limits(data["cpu_seconds"], data["memory_mib"])}
                ),
            )
            request = {**(payload or {}), **fields}
            request["emit"] = lambda kind, values: send_packet(channel, {"type": kind}, values)

            def peer(action, name, **values):
                send_packet(channel, {"type": "peer"}, {"action": action, "channel": name, **values})
                reply, result, _ = receive_packet(channel)
                if reply.get("type") != "peer_reply":
                    raise ValueError("unexpected peer response")
                if "error" in reply:
                    raise ValueError(reply["error"])
                return result

            request["peer"] = peer
            result = OPERATIONS[request["op"]](request, chunks)
            send_packet(channel, {"type": "result", "ok": True}, result)
        except Exception as error:
            send_packet(channel, {"type": "result", "ok": False,
                                  "error": f"{type(error).__name__}: {str(error)[:2000]}"})


if __name__ == "__main__":
    sys.exit(main())
