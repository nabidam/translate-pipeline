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


def test_chunk_cache_loads_canonical_and_dict_formats(tmp_path):
    """chunk_cache.load_chunk_texts must seamlessly load canonical and dict formats without KeyError."""
    import json
    from chunk_cache import load_chunk_texts
    from scripts.repair_cp1251_mojibake import canonicalize_cache_files

    # 1. Canonical format
    f1 = tmp_path / "doc_1.chunks.jsonl"
    f1.write_text(json.dumps({"corpus_id": "1", "chunks": ["c1_0", "c1_1"]}) + "\n", encoding="utf-8")
    t1 = load_chunk_texts(str(f1))
    assert t1 == {"1": ["c1_0", "c1_1"]}

    # 2. Dict format: {"2": ["c2_0", "c2_1"]} (from previous repair rewrite)
    f2 = tmp_path / "doc_2.chunks.jsonl"
    f2.write_text(json.dumps({"2": ["c2_0", "c2_1"]}) + "\n", encoding="utf-8")
    t2 = load_chunk_texts(str(f2))
    assert t2 == {"2": ["c2_0", "c2_1"]}

    # 3. Mixed / malformed lines (must skip gracefully without throwing KeyError or JSONDecodeError)
    f3 = tmp_path / "doc_3.chunks.jsonl"
    f3.write_text(
        "\n"
        + "not valid json\n"
        + json.dumps({"unexpected_key": "unexpected_val"}) + "\n"
        + json.dumps([1, 2, 3]) + "\n"
        + json.dumps({"corpus_id": "3", "chunks": ["valid_chunk"]}) + "\n",
        encoding="utf-8",
    )
    t3 = load_chunk_texts(str(f3))
    assert t3 == {"3": ["valid_chunk"]}

    # 4. Canonicalize function rewrites non-canonical files (f2 and f3) into clean canonical format
    total, fixed = canonicalize_cache_files(str(tmp_path))
    assert total == 3
    assert fixed == 2
    # Check that f2 now contains "corpus_id" and "chunks"
    data_f2 = json.loads(f2.read_text(encoding="utf-8").strip())
    assert data_f2 == {"corpus_id": "2", "chunks": ["c2_0", "c2_1"]}
    # Check that f3 was also cleaned to only valid canonical entry
    data_f3 = json.loads(f3.read_text(encoding="utf-8").strip())
    assert data_f3 == {"corpus_id": "3", "chunks": ["valid_chunk"]}


def test_mojibake_repair_preserves_scientific_symbols():
    """CP1251 repair must preserve degree, multiply, and superscript symbols in math/units."""
    from scripts.repair_cp1251_mojibake import repair_cp1251_text

    mixed = "°ãðàðíûé âåñòíèê c T = 20°; A = 5 × 2; v = 3 m²"
    repaired = repair_cp1251_text(mixed)
    assert repaired == "Аграрный вестник c T = 20°; A = 5 × 2; v = 3 m²"


def test_source_copy_ratio_detects_cyrillic_echoes():
    """Source copy detection must catch copied Russian text in Persian translations."""
    cfg = pp.load_config("preprocess_translations.yaml")
    cfg["filters"]["pair_consistency"]["max_source_copy_ratio"] = 0.35
    ru_source = "Экспериментальные данные подтверждают теоретическую модель квантового перехода."
    # Target that prefixes Persian sentence but copies the rest of Russian source
    fa_target = f"نتایج نشان می‌دهد که {ru_source}"

    row = {"id": "1:0", "en": ru_source, "fa": fa_target, "domain": "Physics"}
    c_row = pp.canonicalize_row(row, cfg)
    assert pp.reject_pair_consistency(c_row, cfg) == "source_copied_to_target"


def test_reference_entry_re_distinguishes_numbered_prose_from_gost_citations():
    """Numbered instructions must not be mistaken for bibliography entries."""
    cfg = pp.load_config("preprocess_translations.yaml")

    # Numbered procedure (prose)
    numbered_procedure = (
        "1. Measure the energy distribution across all detectors.\n"
        "2. Calculate the total momentum of the collision products.\n"
        "3. Compare the resulting distribution with the theoretical simulation."
    )
    assert pp.reject_references({"en": numbered_procedure}, cfg) is None

    # Russian numbered procedure (prose)
    ru_procedure = (
        "1. Вычислить полную энергию исследуемой системы.\n"
        "2. Измерить температуру на границе раздела фаз.\n"
        "3. Сравнить полученные результаты с теоретической моделью."
    )
    assert pp.reject_references({"en": ru_procedure}, cfg) is None

    # Real GOST bibliography entries
    gost_bibliography = (
        "1. Иванов И. И. Квантовая теория поля. 2018. 200 с.\n"
        "2. Петров А. Б., Сидоров В. Г. Физика твердого тела. 2020. 150 с.\n"
        "3. Smith, J. D. Advanced quantum optics. 2019. 320 p."
    )
    assert pp.reject_references({"en": gost_bibliography}, cfg) == "reference_like"
