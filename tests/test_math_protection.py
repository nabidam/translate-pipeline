import ast
import hashlib
import json
import os
import sys
from dataclasses import fields

from hypothesis import given, settings, strategies as st

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import math_protection
from math_protection import (
    ManifestV1,
    MaskResult,
    ParseStatus,
    ProtectionMode,
    SpanConfidence,
    mask,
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
    assert manifest.masked_sha256 == hashlib.sha256(
        first.masked_text.encode()
    ).hexdigest()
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
        alphabet=st.characters(blacklist_characters="\\)"),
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
    assert all(
        span.placeholder not in raw for span in first.manifest.spans
    )
    assert len({span.placeholder for span in first.manifest.spans}) == len(
        first.manifest.spans
    )
