"""Unit tests for production approval fixes:
1. Catastrophic regex backtracking in single-dollar math expressions (linear scaling)
2. Whitespace exclusion in repeated_character_run filter (preserving layout-spaced prose)
3. Corrupt C0 control character filtering (excluding legitimate soft-hyphens)
"""

import os
import sys
import time
import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

import math_protection as mp
import preprocess_translations as pp
from source_gate import source_gate_reason


def test_single_dollar_regex_does_not_backtrack_catastrophically():
    """Inputs with unbalanced dollars and many backslashes must resolve in milliseconds,
    not exponential hours.
    """
    bs = "\\"
    # Pathological string: $ followed by 200 backslashes and no closing $
    pathological = "$a" + (bs * 200) + "b"
    t0 = time.perf_counter()
    matches = list(mp._DELIMITED_TEX_RE.finditer(pathological))
    elapsed = time.perf_counter() - t0

    assert matches == []
    # Must complete almost instantaneously (well under 50ms)
    assert elapsed < 0.05, f"Regex took {elapsed:.4f}s, expected < 0.05s"


def test_single_dollar_regex_matches_valid_tex_equations():
    """Valid inline math equations must continue to match correctly."""
    valid_samples = [
        ("$x = 1$", "$x = 1$"),
        ("$\\alpha + \\beta = \\gamma$", "$\\alpha + \\beta = \\gamma$"),
        ("Let $x_i \\in \\mathbb{R}^n$ be given.", "$x_i \\in \\mathbb{R}^n$"),
        ("Matrix row break: $a \\\\ b$.", "$a \\\\ b$"),
        ("Escaped dollar inside math: $x\\$y$.", "$x\\$y$"),
    ]
    for text, expected in valid_samples:
        m = mp._DELIMITED_TEX_RE.search(text)
        assert m is not None, f"Failed to match valid math in: {text}"
        assert m.group(0) == expected


def test_repeated_character_run_ignores_whitespace():
    """8+ consecutive spaces from PDF column/table layout must NOT trigger repeated_character_run."""
    cfg = pp.load_config("preprocess_translations.yaml")
    # Russian academic prose with 12 spaces between header/text
    spaced_prose = "В данной статье            рассмотрен метод сопровождения маневрирующих целей в пространстве."
    
    # Gate check
    reason = source_gate_reason(spaced_prose, cfg)
    assert reason != "repeated_character_run"
    assert reason is None  # Should pass the gate

    # Preprocess reject_repetition check
    row = {"id": "1:0", "en": spaced_prose, "fa": "در این مقاله روش بررسی شده است.", "domain": "Physics"}
    c_row = pp.canonicalize_row(row, cfg)
    assert pp.reject_repetition(c_row, cfg) is None


def test_repeated_character_run_catches_non_whitespace_noise():
    """8+ consecutive non-whitespace characters (e.g. underscores, equals, hashes) MUST be rejected."""
    cfg = pp.load_config("preprocess_translations.yaml")
    noisy_texts = [
        "Header text\n________________________\nSection content.",
        "Warning: ==================== end of table.",
        "Noise text: xxxxxxxxxxxx invalid data.",
    ]
    for text in noisy_texts:
        reason = source_gate_reason(text, cfg)
        assert reason == "repeated_character_run", f"Failed to reject: {text}"

        row = {"id": "1:0", "en": text, "fa": "متن فارسی نمونه", "domain": "Physics"}
        c_row = pp.canonicalize_row(row, cfg)
        assert pp.reject_repetition(c_row, cfg) == "repeated_character_run"


def test_corrupt_c0_control_characters_rejected_at_gate():
    """Text with 50+ corrupt C0 control characters (e.g. CP437 font junk) must be rejected."""
    cfg = pp.load_config("preprocess_translations.yaml")
    # Construct text with 60 corrupt C0 control bytes
    corrupt_c0 = "\x02\x05\x04\x13\x12" * 12  # 60 chars
    corrupt_text = f"Valid Russian prose начало текста {corrupt_c0} продолжение текста статьи."

    reason = source_gate_reason(corrupt_text, cfg)
    assert reason == "too_many_control_chars"

    row = {"id": "1:0", "en": corrupt_text, "fa": "ترجمه فارسی نمونه", "domain": "Physics"}
    c_row = pp.canonicalize_row(row, cfg)
    assert pp.reject_artifacts(c_row, cfg) == "too_many_control_chars"


def test_legitimate_soft_hyphens_not_treated_as_corrupt_c0():
    """Russian PDFs with 50+ soft-hyphens (\\x1a, \\x16) across line breaks must NOT be rejected."""
    cfg = pp.load_config("preprocess_translations.yaml")
    # Construct realistic Russian prose with 60 hyphenated words across line breaks
    words_with_soft_hyphens = " ".join([f"облуче\x1a\nния_{i}" for i in range(60)])
    prose = f"Экспериментальные данные показывают: {words_with_soft_hyphens}. Все измерения выполнены точно."

    reason = source_gate_reason(prose, cfg)
    assert reason != "too_many_control_chars"

    row = {"id": "1:0", "en": prose, "fa": "داده‌های تجربی نشان می‌دهند که تمام اندازه‌گیری‌ها دقیق هستند.", "domain": "Physics"}
    c_row = pp.canonicalize_row(row, cfg)
    assert pp.reject_artifacts(c_row, cfg) is None
