"""Tests for the extraction-integrity source_gate rule.

Glyph-exploded text -- one character per line, produced by PyMuPDF `get_text`
on typeset standards -- is valid Latin script, tokenizes into word-ish pieces
and reads as English to lingua, so every other gate rule approves it. The
translator then echoes it back untranslated. This rule is the backstop that
catches it, dominance-based like the boilerplate/TOC rules.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from source_gate import GATE_REASONS, glyph_explosion_ratio, source_gate_reason


def _cfg(**over):
    filters = {
        "math_policy": {"enabled": False},
        "artifact_filter": {"enabled": False},
        "short_text_policy": {"enabled": False},
        "language_validation": {"enabled": False},
        "repetition_filter": {"enabled": False},
        "boilerplate_filter": {"enabled": False},
        "toc_index_filter": {"enabled": False},
        "foreign_language_filter": {"enabled": False},
        "extraction_integrity_filter": {
            "enabled": True,
            "min_lines": 4,
            "max_single_char_line_ratio": 0.5,
        },
    }
    # Phase-2 chunk-shape rules are on in the shipped config; this test
    # isolates one rule, so they are off here.
    for name in (
        "furniture_dominated",
        "caption_only",
        "short_pair",
        "table_only",
        "publication_metadata",
        "author_info",
    ):
        filters.setdefault(name, {"enabled": False})
    for section, vals in over.items():
        filters[section].update(vals)
    return {"filters": filters}


EXPLODED = "S\nt\na\nn\nd\na\nr\nd\ns"
PROSE = (
    "This part of IEC 60050 gives the general terms used in electrotechnology.\n"
    "It is intended to promote unification of terminology across the field."
)


def test_reason_registered():
    assert "extraction_exploded" in GATE_REASONS


def test_ratio_is_one_for_fully_exploded_text():
    assert glyph_explosion_ratio(EXPLODED) == 1.0


def test_ratio_is_zero_for_prose():
    assert glyph_explosion_ratio(PROSE) == 0.0


def test_ratio_ignores_blank_lines():
    assert glyph_explosion_ratio("a\n\n\nb\n\ncd") == 2 / 3


def test_ratio_of_empty_text_is_zero():
    assert glyph_explosion_ratio("") == 0.0


def test_exploded_chunk_rejected():
    assert source_gate_reason(EXPLODED, _cfg()) == "extraction_exploded"


def test_prose_kept():
    assert source_gate_reason(PROSE, _cfg()) is None


def test_short_symbol_run_kept_below_min_lines():
    # An equation laid out over three lines is not an extraction failure.
    assert source_gate_reason("x\n=\n1", _cfg()) is None


def test_prose_with_a_few_single_char_lines_kept():
    # Dominance, not a naive drop: a formula's stray glyph lines beside prose.
    # Two prose lines carrying two glyph lines is 0.5 and DOES trip the rule --
    # prose has to actually dominate, so this uses a realistic paragraph.
    mixed = (
        PROSE
        + "\nThe quantities are defined in terms of the base units.\n"
        "Symbols are printed in italic type throughout this document.\nx\ny"
    )
    assert source_gate_reason(mixed, _cfg()) is None


def test_threshold_is_configurable():
    half = "ab\nc\nde\nf"  # ratio 0.5
    assert source_gate_reason(half, _cfg()) == "extraction_exploded"
    assert (
        source_gate_reason(
            half, _cfg(extraction_integrity_filter={"max_single_char_line_ratio": 0.9})
        )
        is None
    )


def test_min_lines_is_configurable():
    assert (
        source_gate_reason("x\n=\n1", _cfg(extraction_integrity_filter={"min_lines": 3}))
        == "extraction_exploded"
    )


def test_disabled_rule_passes_exploded_text():
    assert (
        source_gate_reason(EXPLODED, _cfg(extraction_integrity_filter={"enabled": False}))
        is None
    )
