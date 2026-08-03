import os
import sys

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from catalog.split import (
    BUCKETS,
    DEFAULT_TEST_BP,
    DEFAULT_VAL_BP,
    SPLIT_LEVELS,
    InvalidSplitLevelError,
    MissingSplitKeyError,
    split_key_of,
    split_of,
)


@given(key=st.text(min_size=1, max_size=80), salt=st.text(min_size=1, max_size=16))
def test_split_is_deterministic(key, salt):
    assert split_of(key, salt) == split_of(key, salt)


@given(key=st.text(min_size=1, max_size=80), salt=st.text(min_size=1, max_size=16))
def test_split_is_always_train_or_test(key, salt):
    assert split_of(key, salt) in {"train", "test"}


def test_split_distribution_is_within_tolerance():
    """Over 100k keys the test share must sit near 5%."""
    keys = [f"key-{i}" for i in range(100_000)]
    test_count = sum(1 for k in keys if split_of(k, "salt-v1") == "test")
    ratio = test_count / len(keys)
    assert 0.047 <= ratio <= 0.053, f"test ratio {ratio:.4f} outside 4.7%-5.3%"


def test_different_salts_give_different_assignments():
    keys = [f"key-{i}" for i in range(2_000)]
    a = [split_of(k, "salt-a") for k in keys]
    b = [split_of(k, "salt-b") for k in keys]
    assert a != b


def test_test_bp_zero_puts_everything_in_train():
    keys = [f"key-{i}" for i in range(1_000)]
    assert all(split_of(k, "s", test_bp=0) == "train" for k in keys)


def test_test_bp_full_puts_everything_in_test():
    keys = [f"key-{i}" for i in range(1_000)]
    assert all(split_of(k, "s", test_bp=BUCKETS) == "test" for k in keys)


def test_default_test_bp_is_five_percent():
    assert DEFAULT_TEST_BP / BUCKETS == 0.05


@pytest.mark.parametrize("bad_bp", [-1, BUCKETS + 1])
def test_invalid_test_bp_raises(bad_bp):
    with pytest.raises(ValueError):
        split_of("key", "salt", test_bp=bad_bp)


@settings(max_examples=200)
@given(
    keys=st.lists(
        st.text(min_size=1, max_size=40), min_size=2, max_size=30, unique=True
    ),
    salt=st.text(min_size=1, max_size=10),
)
def test_split_is_order_independent(keys, salt):
    """Assignment depends only on the key, never on iteration order."""
    forward = {k: split_of(k, salt) for k in keys}
    backward = {k: split_of(k, salt) for k in reversed(keys)}
    assert forward == backward


def test_val_bp_defaults_to_zero_for_backward_compatibility():
    assert DEFAULT_VAL_BP == 0


def test_zero_val_bp_reproduces_two_way_assignments():
    """A catalog with no validation band must split exactly as it did before."""
    for i in range(5_000):
        key = f"key-{i}"
        assert split_of(key, "salt-v1", 500, 0) in {"train", "test"}
        assert split_of(key, "salt-v1", 500, 0) == split_of(key, "salt-v1", 500)


def test_three_way_distribution():
    keys = [f"key-{i}" for i in range(100_000)]
    counts = {"train": 0, "validation": 0, "test": 0}
    for k in keys:
        counts[split_of(k, "salt-v1", 500, 500)] += 1
    assert 0.047 <= counts["test"] / len(keys) <= 0.053
    assert 0.047 <= counts["validation"] / len(keys) <= 0.053
    assert 0.894 <= counts["train"] / len(keys) <= 0.906


def test_validation_band_does_not_overlap_test_band():
    """No key may be reported as both; bands are disjoint by construction."""
    for i in range(20_000):
        result = split_of(f"key-{i}", "s", 500, 500)
        assert result in {"train", "validation", "test"}


def test_adding_validation_band_never_moves_a_test_row():
    """Widening into validation must take rows from train, never from test."""
    for i in range(20_000):
        key = f"key-{i}"
        if split_of(key, "s", 500, 0) == "test":
            assert split_of(key, "s", 500, 500) == "test"


def test_bands_exceeding_buckets_raise():
    with pytest.raises(ValueError):
        split_of("k", "s", 9_000, 2_000)


def test_negative_val_bp_raises():
    with pytest.raises(ValueError):
        split_of("k", "s", 500, -1)


def test_split_levels_are_row_and_document():
    assert SPLIT_LEVELS == frozenset({"row", "document"})


def test_split_key_of_row_level_uses_src_key():
    record = {"src_key": "S", "doc_key": "D", "cluster_key": None}
    assert split_key_of(record, "row") == "S"


def test_split_key_of_document_level_uses_doc_key():
    record = {"src_key": "S", "doc_key": "D", "cluster_key": None}
    assert split_key_of(record, "document") == "D"


def test_cluster_key_overrides_both_levels():
    record = {"src_key": "S", "doc_key": "D", "cluster_key": "C"}
    assert split_key_of(record, "row") == "C"
    assert split_key_of(record, "document") == "C"


def test_empty_cluster_key_is_treated_as_absent():
    record = {"src_key": "S", "doc_key": "D", "cluster_key": ""}
    assert split_key_of(record, "document") == "D"


def test_unknown_split_level_raises():
    record = {"src_key": "S", "doc_key": "D", "cluster_key": None}
    with pytest.raises(InvalidSplitLevelError):
        split_key_of(record, "paragraph")


def test_split_key_of_document_level_on_pre_branch_row_raises_named_error():
    """Finding 5: a pre-branch record has no `doc_key`; the failure must be a
    typed, named error rather than a bare KeyError."""
    record = {"src_key": "S", "cluster_key": None}
    with pytest.raises(MissingSplitKeyError, match="doc_key"):
        split_key_of(record, "document")


def test_missing_split_key_error_is_a_key_error():
    assert issubclass(MissingSplitKeyError, KeyError)
