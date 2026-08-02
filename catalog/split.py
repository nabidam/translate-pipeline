"""Train/test assignment as a pure function of a content key.

The split is never stored. Recomputing it from the key is what makes growing
the corpus safe: a row that was train last month is still train this month,
with no bookkeeping and nothing that can drift.

`split_key` is opaque here on purpose. Callers pass `src_key` (see
`catalog.identity`), so all language pairs sharing a source share a side.
"""

import hashlib

BUCKETS = 10_000
DEFAULT_TEST_BP = 500  # 500/10000 = 5%


def split_of(split_key, salt, test_bp=DEFAULT_TEST_BP):
    """Return "train" or "test" for `split_key` under `salt`."""
    if not 0 <= test_bp <= BUCKETS:
        raise ValueError(f"test_bp must be within [0, {BUCKETS}], got {test_bp}")
    digest = hashlib.sha256(f"{salt}:{split_key}".encode("utf-8")).hexdigest()
    bucket = int(digest[:8], 16) % BUCKETS
    return "test" if bucket < test_bp else "train"
