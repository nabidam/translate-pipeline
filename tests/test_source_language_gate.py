"""Tests for the lingua-based foreign_language_filter rule in source_gate.

Bilingual standards (ISO/IEC ship en-fr / en-de) defeat the Latin-alphabet ratio
rule because French/German are Latin-script; this rule catches them by actual
language. Skipped entirely when lingua is not installed.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from source_gate import source_gate_reason, GATE_REASONS

pytest.importorskip("lingua")


def _lang_gate_config(**overrides):
    cfg = {
        "filters": {
            # Everything else off so only the language rule can fire.
            "math_policy": {"enabled": False},
            "artifact_filter": {"enabled": False},
            "short_text_policy": {"enabled": False},
            "language_validation": {"enabled": False},
            "repetition_filter": {"enabled": False},
            "foreign_language_filter": {
                "enabled": True,
                "min_words": 5,
                "min_confidence": 0.65,
                "languages": ["English", "French", "German", "Spanish", "Italian"],
            },
        }
    }
    cfg["filters"]["foreign_language_filter"].update(overrides)
    return cfg


EN = ("The International Commission on Radiological Protection is the primary "
      "body in protection against ionizing radiation.")
FR = ("La Commission Electrotechnique Internationale est la premiere "
      "organisation mondiale qui elabore et publie des Normes internationales.")
DE = ("Die Internationale Elektrotechnische Kommission ist die weltweit "
      "fuehrende Organisation fuer Normung im Bereich Elektrotechnik.")


def test_reason_registered():
    assert "non_english_language" in GATE_REASONS


def test_english_prose_passes():
    assert source_gate_reason(EN, _lang_gate_config()) is None


def test_french_prose_rejected():
    assert source_gate_reason(FR, _lang_gate_config()) == "non_english_language"


def test_german_prose_rejected():
    assert source_gate_reason(DE, _lang_gate_config()) == "non_english_language"


def test_short_foreign_chunk_is_left_to_other_rules():
    # Below min_words -> language rule does not judge it (avoids FP on headings).
    assert source_gate_reason("Grandeurs et unites", _lang_gate_config()) is None


def test_disabled_filter_passes_foreign_text():
    cfg = _lang_gate_config(enabled=False)
    assert source_gate_reason(FR, cfg) is None
