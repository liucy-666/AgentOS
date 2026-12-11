"""Single activation worker entered by the runtime."""

import socket
import sys

from .context import receive_packet, send_packet
from .resources import limits
from .workload import OPERATIONS


def main():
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
            result = OPERATIONS[request["op"]](request, chunks)
            send_packet(channel, {"type": "result", "ok": True}, result)
        except Exception as error:
            send_packet(channel, {"type": "result", "ok": False,
                                  "error": f"{type(error).__name__}: {str(error)[:2000]}"})


if __name__ == "__main__":
    main()
