"""Single activation worker entered by the runtime."""

import socket
import sys

from .context import packet, receive_boot
from .resources import limits
from .workload import OPERATIONS


def main():
    with socket.socket(fileno=int(sys.argv[1])) as channel:
        try:
            # Bootstrap metadata is small. The declared limit applies before
            # the worker materializes any context blocks or runs the handler.
            request, chunks = receive_boot(
                channel, lambda data: channel.sendall(packet({
                    "type": "limits", "limits": limits(data["cpu_seconds"], data["memory_mib"]),
                }))
            )
            result = OPERATIONS[request["op"]](request, chunks)
            reply = packet({"type": "result", "ok": True, **result})
        except Exception as error:
            reply = packet({"type": "result", "ok": False,
                            "error": f"{type(error).__name__}: {str(error)[:2000]}"})
        channel.sendall(reply)


if __name__ == "__main__":
    main()
