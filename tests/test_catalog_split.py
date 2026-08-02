import os
import sys

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from catalog.split import BUCKETS, DEFAULT_TEST_BP, split_of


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
