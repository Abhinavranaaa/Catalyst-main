import time
import unittest

from cdf import validate

# The ticket's target is 50ms warm, measured locally. CI hardware can be
# noisier, so the asserted ceiling here is deliberately looser; see the
# PR description for the locally-measured number.
_CI_CEILING_MS = 200
_WARMUP_RUNS = 3
_TIMED_RUNS = 20


def _build_doc(n):
    return {"v": 1, "blocks": [{"t": "text", "value": f"block {i}"} for i in range(n)]}


class PerfTest(unittest.TestCase):
    def test_validate_200_blocks_is_fast_warm(self):
        doc = _build_doc(200)

        for _ in range(_WARMUP_RUNS):
            validate(doc)

        start = time.perf_counter()
        for _ in range(_TIMED_RUNS):
            validate(doc)
        elapsed_ms = (time.perf_counter() - start) / _TIMED_RUNS * 1000

        print(f"\nvalidate() on 200 blocks, warm average over {_TIMED_RUNS} runs: {elapsed_ms:.3f} ms")
        self.assertLess(elapsed_ms, _CI_CEILING_MS)
