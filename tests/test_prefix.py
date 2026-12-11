import unittest

from agentos.context import ContextStore
from agentos.prefix import BackendPool
from agentos.runtime import Agent, task


class PrefixRouting(unittest.TestCase):
    def test_longest_completed_prefix_wins_and_busy_backends_do_not_block(self):
        pool = BackendPool(["http://slot-a", "http://slot-b"])
        with ContextStore() as store:
            shared, old, new = (store.block(text) for text in (b"shared", b"old suffix", b"new suffix"))
            spec = task({"id": "model", "op": "model", "args": {"goal": "summarize"}})
            warm = Agent(spec, None, (shared, old))
            warm.model_backend, matched = pool.acquire(warm)
            self.assertEqual((warm.model_backend, matched), ("http://slot-a", 0))
            pool.release(warm, True, warm.context)

            reuse = Agent(spec, None, (shared, new))
            reuse.model_backend, matched = pool.acquire(reuse)
            self.assertEqual((reuse.model_backend, matched), ("http://slot-a", len(b"shared")))
            concurrent = Agent(spec, None, reuse.context)
            concurrent.model_backend, matched = pool.acquire(concurrent)
            self.assertEqual((concurrent.model_backend, matched), ("http://slot-b", 0))
            pool.release(concurrent, False)
            pool.release(reuse, True, reuse.context)
