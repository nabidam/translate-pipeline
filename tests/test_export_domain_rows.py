"""Unit tests for export_domain_rows selection parsing and header checks."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from export_domain_rows import _check_header, parse_selection


def test_parse_single_and_multi():
    indices, errors = parse_selection("1,3", 5)
    assert indices == [0, 2]
    assert errors == []


def test_parse_range():
    indices, errors = parse_selection("2-4", 5)
    assert indices == [1, 2, 3]
    assert errors == []


def test_parse_all_variants():
    for raw in ("all", "ALL", "a"):
        indices, errors = parse_selection(raw, 3)
        assert indices == [0, 1, 2]
        assert errors == []


def test_parse_range_and_single_mixed():
    indices, errors = parse_selection("1, 3-4", 5)
    assert indices == [0, 2, 3]
    assert errors == []


def test_parse_deduplicates():
    indices, errors = parse_selection("1,1,1-2", 3)
    assert indices == [0, 1]
    assert errors == []


def test_parse_rejects_out_of_range():
    indices, errors = parse_selection("1,9,3-9", 3)
    assert indices == [0]
    assert errors == ["9", "3-9"]


def test_parse_rejects_garbage():
    indices, errors = parse_selection("x, -1, 1-", 3)
    assert indices == []
    assert errors == ["x", "-1", "1-"]


def test_parse_reversed_range_is_error():
    indices, errors = parse_selection("3-1", 5)
    assert indices == []
    assert errors == ["3-1"]


def test_parse_zero_count():
    indices, errors = parse_selection("all", 0)
    assert indices == []
    assert errors == ["nothing to select"]


def test_check_header_ok():
    assert _check_header(["id", "en", "fa", "domain", "extra"]) == []


def test_check_header_missing():
    missing = _check_header(["id", "en"])
    assert missing == ["fa", "domain"]


def test_check_header_empty():
    assert _check_header(None) == ["id", "en", "fa", "domain"]
