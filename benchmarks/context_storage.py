"""Measure memfd payload storage with identical logical contexts in each case."""

from hashlib import sha256
import json
import os

from agentos.context import ContextStore


def measure(shared, compress, common, private):
    with ContextStore(compress=compress) as store:
        prefix = store.fork(append=[common]) if shared else ()
        contexts = [store.fork(prefix, append=[item] if shared else [common, item]) for item in private]
        measured = sum(os.fstat(block.fd).st_size for block in store.blocks)
        stats = store.stats(contexts)
        if measured != stats["stored_payload_bytes"]:
            raise RuntimeError("reported context payload size differs from kernel file lengths")
        return {**stats, "measured_memfd_bytes": measured}


def main():
    line = "Test fixture: parse a Unicode label, trim whitespace, and normalize its case.\n"
    common = (line * (1 + 1024**2 // len(line)))[:1024**2]
    private = [f"Agent {index}: private development notes.\n" * 256 for index in range(8)]
    print(json.dumps({
        "workload": "8 synthetic contexts with a repetitive shared prefix",
        "common_sha256": sha256(common.encode()).hexdigest(),
        "independent": measure(False, False, common, private),
        "shared": measure(True, False, common, private),
        "shared_compressed": measure(True, True, common, private),
    }, indent=2))


if __name__ == "__main__":
    main()
