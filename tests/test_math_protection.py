import ast
import hashlib
import json
import os
import sys
from dataclasses import fields, replace

import pytest
from hypothesis import given, settings, strategies as st

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import math_protection
from math_protection import (
    ManifestV1,
    MaskResult,
    MathProtectionError,
    ParseStatus,
    ProtectionMode,
    SpanConfidence,
    ValidationResult,
    is_formula_only,
    mask,
    meaningful_prose_word_count,
    restore,
    validate_protected,
    validate_restored_candidate,
)


def _restore(result: MaskResult) -> str:
    assert result.manifest is not None
    restored = result.masked_text
    for span in result.manifest.spans:
        restored = restored.replace(span.placeholder, span.raw)
    return restored


def _raw_bytes(value: str) -> bytes:
    return value.encode("utf-8", errors="surrogatepass")


def test_mask_contract_has_closed_plain_and_protected_shapes():
    plain = mask("Price is $5 and the result follows.")
    assert tuple(field.name for field in fields(plain)) == (
        "mode",
        "masked_text",
        "manifest",
    )
    assert plain == MaskResult(ProtectionMode.PLAIN, plain.masked_text, None)

    protected = mask(r"The result is \(x = 1\).")
    assert protected.mode == "protected"
    assert isinstance(protected.manifest, ManifestV1)
    assert tuple(protected.manifest.to_dict()) == (
        "version",
        "strategy",
        "source_sha256",
        "masked_sha256",
        "namespace",
        "parse_status",
        "spans",
    )
    assert set(protected.manifest.to_dict()["spans"][0]) == {
        "ordinal",
        "placeholder",
        "raw",
        "start",
        "end",
        "confidence",
    }


def test_domain_module_imports_only_standard_library_and_pylatexenc():
    source_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "math_protection.py",
    )
    with open(source_path, encoding="utf-8") as source_file:
        tree = ast.parse(source_file.read())
    roots = {
        alias.name.split(".", 1)[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    roots.update(
        node.module.split(".", 1)[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
    )
    assert roots <= {
        "__future__",
        "collections",
        "dataclasses",
        "enum",
        "hashlib",
        "json",
        "pylatexenc",
        "re",
    }


def test_parser_valid_and_confident_malformed_spans_are_ordered():
    raw = r"Start \(x=1\), then \(\frac{1}{\), end."
    result = mask(raw)
    assert result.manifest is not None
    assert result.manifest.parse_status == ParseStatus.MIXED
    assert [span.raw for span in result.manifest.spans] == [
        r"\(x=1\)",
        r"\(\frac{1}{\)",
    ]
    assert [span.confidence for span in result.manifest.spans] == [
        SpanConfidence.PARSED,
        SpanConfidence.CONFIDENT_DELIMITED,
    ]
    assert all(
        left.end <= right.start
        for left, right in zip(
            result.manifest.spans, result.manifest.spans[1:], strict=False
        )
    )
    assert _restore(result).encode() == raw.encode()


def test_supported_delimiters_are_selected_but_currency_is_prose():
    raw = (
        r"$5 and $10 remain prices. $x+1$ \[y\] $$z$$ "
        r"\begin{align}a&=b\end{align}"
    )
    result = mask(raw)
    assert result.manifest is not None
    assert [span.raw for span in result.manifest.spans] == [
        "$x+1$",
        r"\[y\]",
        "$$z$$",
        r"\begin{align}a&=b\end{align}",
    ]
    assert result.masked_text.startswith("$5 and $10 remain prices.")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (r"Adjacent \(x\)\[y\] formulas.", (r"\(x\)", r"\[y\]")),
        (r"Escaped \$x$ and price $12 remain prose.", ()),
        (r"Unclosed \(x + 1 and $5 remains prose.", ()),
        (r"Nested \(f(x_{1}) = \frac{1}{2}\).", (r"\(f(x_{1}) = \frac{1}{2}\)",)),
    ],
)
def test_delimiter_edge_cases_select_only_confident_literal_tex(raw, expected):
    result = mask(raw)
    spans = () if result.manifest is None else result.manifest.spans
    assert tuple(span.raw for span in spans) == expected
    assert _raw_bytes(
        _restore(result) if result.manifest else result.masked_text
    ) == _raw_bytes(raw)


def test_repeated_spans_get_unique_placeholders_and_preserve_surroundings():
    raw = r"before \(x\) middle \(x\) after"
    result = mask(raw)
    assert result.manifest is not None
    first, second = result.manifest.spans
    assert first.placeholder != second.placeholder
    assert first.raw == second.raw == r"\(x\)"
    assert result.masked_text == (
        f"before {first.placeholder} middle {second.placeholder} after"
    )
    assert _restore(result) == raw


def test_collision_advances_to_lowest_safe_namespace(monkeypatch):
    colliding_namespace = "a" * 16
    safe_namespace = "b" * 16
    raw = (
        r"formula \(x\) existing "
        f"__QP_MATH_{colliding_namespace}_0000__"
    )
    real_sha256 = math_protection._sha256

    def controlled_sha256(value: str) -> str:
        if value == f"qp-math-v1\0{raw}":
            return colliding_namespace + "0" * 48
        if value == f"qp-math-v1\0{raw}\0{0}":
            return safe_namespace + "0" * 48
        return real_sha256(value)

    monkeypatch.setattr(math_protection, "_sha256", controlled_sha256)
    result = mask(raw)
    assert result.manifest is not None
    assert result.manifest.namespace == safe_namespace
    assert f"__QP_MATH_{colliding_namespace}_0000__" in result.masked_text


def test_manifest_json_is_canonical_exact_and_deterministic():
    raw = "مقدار " + r"\(x = 1\)"
    first = mask(raw)
    second = mask(raw)
    assert first == second
    assert first.manifest is not None
    manifest = first.manifest
    encoded = manifest.to_json()
    assert encoded == json.dumps(
        manifest.to_dict(),
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    assert manifest.source_sha256 == hashlib.sha256(raw.encode()).hexdigest()
    assert (
        manifest.masked_sha256 == hashlib.sha256(first.masked_text.encode()).hexdigest()
    )
    span = manifest.spans[0]
    assert raw[span.start : span.end] == span.raw


def test_lone_surrogate_is_preserved_and_manifest_json_remains_valid_utf8():
    raw = "\\(0\\)\ud800"
    first = mask(raw)
    second = mask(raw)
    assert first == second
    assert first.manifest is not None
    assert _raw_bytes(_restore(first)) == _raw_bytes(raw)
    assert first.masked_text.endswith("\ud800")
    first.manifest.to_json().encode("utf-8")


@settings(max_examples=80, deadline=None)
@given(
    prefix=st.text(alphabet=st.characters(blacklist_characters="\\$"), max_size=30),
    formula=st.text(
        alphabet=st.characters(blacklist_characters="\\()"),
        min_size=1,
        max_size=20,
    ),
    suffix=st.text(alphabet=st.characters(blacklist_characters="\\$"), max_size=30),
)
def test_generated_unicode_masking_is_exact_and_deterministic(
    prefix: str, formula: str, suffix: str
):
    raw = f"{prefix}\\({formula}\\){suffix}"
    first = mask(raw)
    second = mask(raw)
    assert first == second
    assert first.manifest is not None
    assert _raw_bytes(_restore(first)) == _raw_bytes(raw)
    assert all(span.placeholder not in raw for span in first.manifest.spans)
    assert len({span.placeholder for span in first.manifest.spans}) == len(
        first.manifest.spans
    )


def _protected_two_span_result() -> MaskResult:
    return mask(r"First \(x\), then \[y\].")


def test_validation_and_restore_contract_shapes_are_closed():
    masked = mask(r"The result is \(x = 1\).")
    assert masked.manifest is not None
    candidate = f"نتیجه {masked.manifest.spans[0].placeholder} است."
    validation = validate_protected(candidate, masked.manifest)
    assert tuple(field.name for field in fields(validation)) == (
        "accepted",
        "reason",
        "expected_count",
        "observed_count",
    )
    assert validation == ValidationResult(True, None, 1, 1)
    restored = restore(candidate, masked.manifest)
    assert isinstance(restored, str)
    assert restored == r"نتیجه \(x = 1\) است."

    legacy = validate_restored_candidate(
        r"The result is \(x = 1\).",
        r"نتیجه \(x = 1\) است.",
    )
    assert legacy == ValidationResult(True, None, 1, 1)


def test_manifest_missing_has_first_rejection_precedence():
    assert validate_protected("__QP_MATH_bad__", None) == ValidationResult(
        False, "manifest_missing", 0, 0
    )


def test_manifest_corrupt_precedes_candidate_rejections():
    masked = mask(r"\(x\)")
    assert masked.manifest is not None
    corrupt = replace(masked.manifest, version=2)
    assert validate_protected("__QP_MATH_bad__", corrupt).reason == "manifest_corrupt"


def test_unknown_placeholder_precedes_missing_placeholder():
    masked = mask(r"\(x\)")
    assert masked.manifest is not None
    unknown = "__QP_MATH_ffffffffffffffff_9999__"
    result = validate_protected(unknown, masked.manifest)
    assert result == ValidationResult(False, "placeholder_unknown", 1, 1)


def test_altered_placeholder_precedes_missing_placeholder():
    masked = mask(r"\(x\)")
    assert masked.manifest is not None
    altered = masked.manifest.spans[0].placeholder.upper()
    result = validate_protected(altered, masked.manifest)
    assert result == ValidationResult(False, "placeholder_altered", 1, 0)


def test_missing_placeholder_precedes_duplicate_of_another():
    masked = _protected_two_span_result()
    assert masked.manifest is not None
    first = masked.manifest.spans[0].placeholder
    result = validate_protected(first + first, masked.manifest)
    assert result == ValidationResult(False, "placeholder_missing", 2, 2)


def test_duplicate_placeholder_precedes_reordering_and_target_tex():
    masked = _protected_two_span_result()
    assert masked.manifest is not None
    first, second = (span.placeholder for span in masked.manifest.spans)
    result = validate_protected(second + first + first + r"\(z\)", masked.manifest)
    assert result == ValidationResult(False, "placeholder_duplicate", 2, 3)


def test_reordered_placeholder_precedes_target_tex():
    masked = _protected_two_span_result()
    assert masked.manifest is not None
    first, second = (span.placeholder for span in masked.manifest.spans)
    result = validate_protected(second + first + r"\(z\)", masked.manifest)
    assert result == ValidationResult(False, "placeholder_reordered", 2, 2)


def _inline_pair_result() -> MaskResult:
    return mask(r"soit $a$ et $b$ ici")


def test_inline_reorder_is_rejected_by_default():
    masked = _inline_pair_result()
    assert masked.manifest is not None
    first, second = (span.placeholder for span in masked.manifest.spans)
    candidate = f"soit {second} et {first} ici"
    assert validate_protected(candidate, masked.manifest) == ValidationResult(
        False, "placeholder_reordered", 2, 2
    )


def test_inline_reorder_is_accepted_and_restored_in_place_when_enabled():
    masked = _inline_pair_result()
    assert masked.manifest is not None
    first, second = (span.placeholder for span in masked.manifest.spans)
    candidate = f"soit {second} et {first} ici"
    assert validate_protected(
        candidate, masked.manifest, allow_reorder=True
    ) == ValidationResult(True, None, 2, 2)
    assert restore(candidate, masked.manifest, allow_reorder=True) == "soit $b$ et $a$ ici"


def test_display_placeholder_stays_pinned_even_when_reorder_enabled():
    masked = _protected_two_span_result()
    assert masked.manifest is not None
    first, second = (span.placeholder for span in masked.manifest.spans)
    result = validate_protected(
        f"نتیجه {second} سپس {first}.", masked.manifest, allow_reorder=True
    )
    assert result == ValidationResult(False, "placeholder_reordered", 2, 2)
    with pytest.raises(MathProtectionError, match="placeholder_reordered"):
        restore(f"نتیجه {second} سپس {first}.", masked.manifest, allow_reorder=True)


def test_reorder_enabled_keeps_every_other_rule():
    masked = _inline_pair_result()
    assert masked.manifest is not None
    first, second = (span.placeholder for span in masked.manifest.spans)
    assert (
        validate_protected(second, masked.manifest, allow_reorder=True).reason
        == "placeholder_missing"
    )
    assert (
        validate_protected(
            second + first + first, masked.manifest, allow_reorder=True
        ).reason
        == "placeholder_duplicate"
    )
    assert (
        validate_protected(
            second + first + r" \(z\)", masked.manifest, allow_reorder=True
        ).reason
        == "target_tex_invented"
    )


def test_reorder_enabled_still_requires_the_same_raw_spans():
    masked = _inline_pair_result()
    assert masked.manifest is not None
    first, second = (span.placeholder for span in masked.manifest.spans)
    # Wrapping a placeholder in delimiters would restore a *different* span.
    candidate = f"soit ${first}$ et {second} ici"
    assert validate_protected(
        candidate, masked.manifest, allow_reorder=True
    ).reason == ("restoration_mismatch")


def test_target_tex_invented_rejects_before_restoration():
    masked = mask(r"\(x\)")
    assert masked.manifest is not None
    placeholder = masked.manifest.spans[0].placeholder
    result = validate_protected(placeholder + r" and \(z\)", masked.manifest)
    assert result == ValidationResult(False, "target_tex_invented", 1, 1)


def test_restoration_mismatch_returns_reason_and_never_partial_output():
    masked = mask(r"\(x\)")
    assert masked.manifest is not None
    placeholder = masked.manifest.spans[0].placeholder
    candidate = f"${placeholder}$"
    result = validate_protected(candidate, masked.manifest)
    assert result == ValidationResult(False, "restoration_mismatch", 1, 1)
    with pytest.raises(MathProtectionError, match="restoration_mismatch"):
        restore(candidate, masked.manifest)


@pytest.mark.parametrize(
    "candidate",
    [
        r"Only \(x\).",
        r"Changed \(z\), then \[y\].",
        r"Missing \(x\).",
        r"Duplicated \(x\), then \(x\), then \[y\].",
        r"Reordered \[y\], then \(x\).",
        r"Extra \(x\), then \[y\], then $$z$$.",
    ],
)
def test_legacy_changed_missing_duplicate_reordered_or_extra_math_rejects(
    candidate: str,
):
    raw = r"First \(x\), then \[y\]."
    result = validate_restored_candidate(raw, candidate)
    assert result.accepted is False
    assert result.reason == "legacy_raw_math_mismatch"
    assert result.expected_count == 2


def test_legacy_plain_source_preserves_established_acceptance_path():
    assert validate_restored_candidate("ordinary prose", r"target \(new\)") == (
        ValidationResult(True, None, 0, 0)
    )


def test_formula_only_removes_math_before_meaningful_prose_threshold():
    formula = r"\[x + y = z\]"
    prose = r"The equation explains the result \[x + y = z\]."
    assert meaningful_prose_word_count(formula) == 0
    assert is_formula_only(formula, min_prose_words=3) is True
    assert meaningful_prose_word_count(prose) == 5
    assert is_formula_only(prose, min_prose_words=3) is False
    assert is_formula_only("x", min_prose_words=3) is False


@settings(max_examples=60, deadline=None)
@given(
    prose=st.text(
        alphabet=st.characters(blacklist_characters="\\$"),
        max_size=30,
    ),
    formula=st.text(
        alphabet=st.characters(blacklist_characters="\\()"),
        min_size=1,
        max_size=20,
    ),
)
def test_generated_accepted_candidate_restores_exact_raw_bytes(
    prose: str, formula: str
):
    raw = f"{prose}\\({formula}\\)"
    masked = mask(raw)
    assert masked.manifest is not None
    candidate = f"ترجمه {masked.manifest.spans[0].placeholder}"
    assert validate_protected(candidate, masked.manifest).accepted is True
    assert _raw_bytes(restore(candidate, masked.manifest)).endswith(
        _raw_bytes(f"\\({formula}\\)")
    )


def test_bounded_generated_inputs_have_linear_span_work_and_exact_bytes(monkeypatch):
    calls = 0
    original_is_parser_valid = math_protection._is_parser_valid

    def counted_is_parser_valid(candidate: str) -> bool:
        nonlocal calls
        calls += 1
        return original_is_parser_valid(candidate)

    monkeypatch.setattr(math_protection, "_is_parser_valid", counted_is_parser_valid)
    small = " ".join(r"prose \(x_%d = %d\)" % (index, index) for index in range(64))
    large = " ".join(r"prose \(x_%d = %d\)" % (index, index) for index in range(128))

    small_result = mask(small)
    small_calls = calls
    large_result = mask(large)
    large_calls = calls - small_calls

    assert small_result.manifest is not None
    assert large_result.manifest is not None
    assert len(small_result.manifest.spans) == 64
    assert len(large_result.manifest.spans) == 128
    assert small_calls == 64
    assert large_calls == 128
    assert _raw_bytes(_restore(small_result)) == _raw_bytes(small)
    assert _raw_bytes(_restore(large_result)) == _raw_bytes(large)
