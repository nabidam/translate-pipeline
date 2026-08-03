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

    This asserts LITERAL hex digests, not a call to the normalizer itself --
    `src_key_of` IS `source_gate.en_dedup_hash`, so comparing the two against
    each other (as an earlier version of this test did) is tautological and
    can never fail no matter how the normalizer changes.

    If this test fails, someone changed
    `preprocess_translations.normalize_for_hash` (directly, or indirectly
    through a dependency such as the invisible-character stripping the spec
    anticipates adding later). That is NOT a routine edit: every
    `Chunk.source_hash` already persisted in the live pipeline database, and
    every catalog `src_key` already written to `rows/`, was computed with the
    old normalizer and is now wrong. Fixing it requires, in order: (1) a
    `Chunk.source_hash` migration that rehashes the pipeline database, (2)
    bumping `catalog.identity.NORMALIZER_VERSION`, and (3) running the
    catalog's `migrate --rehash` to rewrite every stored `src_key`. Do NOT
    just recompute these constants from the new implementation and paste them
    in to make the test pass -- that silently defeats the guard.
    """
    expected = {
        "The quick brown fox jumps over the lazy dog.": (
            "6d3412836adab14249a587c7bd2711524151c517a1b7d96b7440f6e91f374670"
        ),
        # Arabic yeh/kaf must fold to their Persian forms before hashing.
        "كتاب ي": "259b3ad2420c8889e3c91d5bd47de3d67b5d77830aae07ead9d81f8e5d6d1178",
        "کتاب ی": "259b3ad2420c8889e3c91d5bd47de3d67b5d77830aae07ead9d81f8e5d6d1178",
        # Zero-width non-joiner inside a Persian word.
        "می‌روم": "f2e4b1fc292a7d8f999d3566452c1d5d2d0651400066b64f33aed52ff5eb4419",
        # Collapsing internal whitespace.
        "Hello   World": "7b05f008ec2a71526c46c1094ad39fe3c7911d093770f7605bdf4b3038dc72f6",
    }
    for text, digest in expected.items():
        assert src_key_of(text) == digest, (
            f"src_key_of({text!r}) changed -- see this test's docstring "
            "before touching the expected constants"
        )

    # Still exercise the behavioral guarantee that src_key_of IS the shared
    # pipeline normalizer, so the two never drift apart from each other.
    assert src_key_of(
        "The quick brown fox jumps over the lazy dog."
    ) == source_gate.en_dedup_hash("The quick brown fox jumps over the lazy dog.")
    # Persian normalization must fold Arabic yeh/kaf to Persian forms.
    assert src_key_of("كتاب ي") == src_key_of("کتاب ی")


from catalog.identity import doc_key_of


def test_doc_key_prefers_source_sha256():
    """The PDF hash is stable across instances; document_id is not."""
    a = doc_key_of("sha-abc", "instance-one", "12", "src-1")
    b = doc_key_of("sha-abc", "instance-two", "99", "src-2")
    assert a == b


def test_doc_key_falls_back_to_instance_and_doc():
    key = doc_key_of("", "instance-one", "12", "src-1")
    assert key == doc_key_of("", "instance-one", "12", "src-other")
    assert key != doc_key_of("", "instance-two", "12", "src-1")
    assert key != doc_key_of("", "instance-one", "13", "src-1")


def test_doc_key_falls_back_to_src_key_when_no_document():
    """A document-less row is its own document."""
    assert doc_key_of("", "", "", "src-1") == "src-1"


def test_doc_key_fallback_tiers_do_not_collide():
    """Tier 1 and tier 2 must be namespaced apart.

    Without the tier discriminator prefix ("doc" vs "inst"), a sha256 and an
    (instance, doc) pair with the right values could hash identically. The
    prefixes ("doc" and "inst") prevent this collision.

    This test constructs tier 1 and tier 2 such that without the prefixes,
    they would hash the same value. Tier 1 uses a sha256 with the separator
    (\\x1f) embedded in it, which when hashed alongside tier 2's split
    arguments (without prefixes) would produce identical digests.
    """
    # Tier 1: sha256 that contains the separator that stable_hash uses
    sep = "\x1f"
    tier_one = doc_key_of(f"collision{sep}test", "", "", "src")
    # Tier 2: instance and doc values that, without the "inst" prefix, would
    # concatenate to the same input as tier 1 without the "doc" prefix
    tier_two = doc_key_of("", "collision", "test", "src")
    # The prefixes ensure these produce different hashes despite the similar
    # underlying values
    assert tier_one != tier_two


def test_doc_key_tier_two_is_instance_scoped():
    """The same source_doc from different instances must produce different keys.

    Instance A's document 12 is not instance B's document 12, even though the
    document ID value is identical. This ensures proper instance scoping.
    """
    a_key = doc_key_of("", "instance-a", "12", "src")
    b_key = doc_key_of("", "instance-b", "12", "src")
    assert a_key != b_key


def test_doc_key_is_deterministic():
    assert doc_key_of("sha", "i", "d", "s") == doc_key_of("sha", "i", "d", "s")


def test_doc_key_treats_none_as_absent():
    assert doc_key_of(None, None, None, "src-1") == "src-1"
