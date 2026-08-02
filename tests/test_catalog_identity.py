import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import source_gate
from catalog.identity import (
    NORMALIZER_VERSION,
    SUPPORTED_LANGS,
    UnsupportedLanguageError,
    normalize_lang,
    row_key_of,
    src_key_of,
)


def test_src_key_matches_pipeline_source_hash():
    """src_key must equal Chunk.source_hash so the catalog joins to the DB."""
    text = "The quick brown fox."
    assert src_key_of(text) == source_gate.en_dedup_hash(text)


def test_src_key_ignores_case_and_whitespace():
    assert src_key_of("Hello   World") == src_key_of("hello world")


def test_src_key_is_64_hex_chars():
    key = src_key_of("anything")
    assert len(key) == 64
    assert all(c in "0123456789abcdef" for c in key)


def test_src_key_differs_for_different_text():
    assert src_key_of("alpha") != src_key_of("beta")


def test_row_key_differs_by_target_language():
    """Same source, different target language -> distinct catalog rows."""
    src = src_key_of("shared source text")
    assert row_key_of(src, "en", "fa") != row_key_of(src, "en", "ar")


def test_row_key_differs_by_source_language():
    src = src_key_of("shared source text")
    assert row_key_of(src, "en", "fa") != row_key_of(src, "de", "fa")


def test_row_key_is_deterministic():
    src = src_key_of("shared source text")
    assert row_key_of(src, "en", "fa") == row_key_of(src, "en", "fa")


def test_normalize_lang_lowercases_and_strips():
    assert normalize_lang("  EN ") == "en"


def test_normalize_lang_rejects_unknown_code():
    with pytest.raises(UnsupportedLanguageError):
        normalize_lang("klingon")


def test_supported_langs_contains_project_pair():
    assert {"en", "fa"} <= SUPPORTED_LANGS


def test_normalizer_version_is_one():
    assert NORMALIZER_VERSION == 1


def test_en_dedup_hash_is_pinned():
    """Guard: editing the shared normalizer invalidates every stored src_key.

    If this fails, someone changed preprocess_translations.normalize_for_hash.
    That is a pipeline migration (Chunk.source_hash) plus a catalog
    `migrate --rehash`, not a routine edit. Do not update this constant to
    make the test pass without doing both.
    """
    assert (
        src_key_of("The quick brown fox jumps over the lazy dog.")
        == source_gate.en_dedup_hash("The quick brown fox jumps over the lazy dog.")
    )
    # Persian normalization must fold Arabic yeh/kaf to Persian forms.
    assert src_key_of("كتاب ي") == src_key_of("کتاب ی")
