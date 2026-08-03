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
DEFAULT_VAL_BP = 0  # zero reproduces the original two-way split exactly

SPLIT_LEVELS = frozenset({"row", "document"})


class InvalidSplitLevelError(ValueError):
    """Raised when a split level is not one of SPLIT_LEVELS."""


class MissingSplitKeyError(KeyError):
    """Raised when a record lacks the column its split level requires.

    A pre-branch row has no `doc_key`; reading it at document level should
    name the missing column and explain why, not surface a bare KeyError.
    """


def split_of(split_key, salt, test_bp=DEFAULT_TEST_BP, val_bp=DEFAULT_VAL_BP):
    """Return "train", "validation", or "test" for `split_key` under `salt`.

    The test band is buckets [0, test_bp) and validation is
    [test_bp, test_bp + val_bp). Keeping test first means a catalog read with
    val_bp=0 assigns exactly what the original two-way function assigned, and
    widening the validation band later takes rows from train, never from test.
    """
    if test_bp < 0 or val_bp < 0:
        raise ValueError(
            f"bands must be non-negative, got test_bp={test_bp} val_bp={val_bp}"
        )
    if test_bp + val_bp > BUCKETS:
        raise ValueError(
            f"test_bp + val_bp must not exceed {BUCKETS}, got {test_bp} + {val_bp}"
        )
    digest = hashlib.sha256(f"{salt}:{split_key}".encode("utf-8")).hexdigest()
    bucket = int(digest[:8], 16) % BUCKETS
    if bucket < test_bp:
        return "test"
    if bucket < test_bp + val_bp:
        return "validation"
    return "train"


def split_key_of(record, split_level):
    """Resolve which stored key governs `record`'s split.

    Never stored. Deriving it at read time is what lets a catalog switch
    between row and document level with a manifest edit instead of rewriting
    every row.

    `cluster_key` wins when set: it is the near-duplicate hook, and rows in one
    near-duplicate cluster must not straddle the split whatever the level.
    """
    if split_level not in SPLIT_LEVELS:
        raise InvalidSplitLevelError(
            f"unknown split level {split_level!r}; expected one of {sorted(SPLIT_LEVELS)}"
        )
    cluster_key = record.get("cluster_key")
    if cluster_key:
        return cluster_key
    column = "doc_key" if split_level == "document" else "src_key"
    try:
        return record[column]
    except KeyError:
        raise MissingSplitKeyError(
            f"record has no {column!r} column; this catalog predates "
            f"document-level splitting and must be rebuilt or migrated "
            f"before it can be read at split_level={split_level!r}"
        ) from None
