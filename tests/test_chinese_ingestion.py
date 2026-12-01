"""Chinese (zh) source support tests.

Covers the zh-specific pieces added to the pipeline: Han-aware word counting,
the Han/kana script gate, the document-level Chinese/Japanese quarantine, the
Chinese sentence segmenter and no-space sentence packing, prompt language
naming, math prose counting, and the CJK-aware target/source length cap.
No network, no OpenAI calls, no database.
"""

import copy
import csv
import os
import sys
import tempfile

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, os.path.join(REPO_ROOT, "scripts"))

import preprocess_translations as pp  # noqa: E402
from source_gate import source_gate_reason  # noqa: E402

ZH_PROSE = (
    "本文研究了人口流动与城市化的关系。结果表明，这一现象对经济发展"
    "具有显著影响，并改变了区域劳动力结构。"
)

ZH_MATH = "设 $x = y^2$，则函数在区间内单调递增，且满足边界条件。"

JA_PROSE = (
    "本稿では，名詞句と“ 了2” の組み合わせに焦点を当て，統語的側面において"
    "分析した。また，語用的側面において用法を分類した。"
)

FA_PROSE = (
    "این مقاله رابطه میان جابه‌جایی جمعیت و شهرنشینی را بررسی می‌کند. "
    "نتایج نشان می‌دهد که این پدیده تأثیر معناداری بر توسعه اقتصادی دارد "
    "و ساختار نیروی کار منطقه‌ای را تغییر می‌دهد."
)


def _zh_cfg():
    cfg = pp.load_config(os.path.join(REPO_ROOT, "preprocess_translations.yaml"))
    cfg["source_language"] = "zh"
    return cfg


def _en_cfg():
    cfg = copy.deepcopy(_zh_cfg())
    cfg["source_language"] = "en"
    return cfg


def _run_pp(rows, cfg_override=None):
    cfg = copy.deepcopy(cfg_override or _zh_cfg())
    with tempfile.TemporaryDirectory(prefix="zh-test-") as directory:
        cfg.setdefault("output", {})
        cfg["output"].update(
            {"directory": directory, "prefix": "cleaned", "report_prefix": "rep"}
        )
        cfg.setdefault("logging", {}).setdefault("progress", {})["enabled"] = False
        input_path = os.path.join(directory, "in.csv")
        with open(input_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=["id", "en", "fa", "domain"])
            writer.writeheader()
            for r in rows:
                writer.writerow(r)
        _csv, _rep, report = pp.preprocess(input_path, cfg)
    reasons = {item["reason"]: item["count"] for item in report["rejection_reasons"]}
    return report["summary"]["accepted"], reasons


# --------------------------------------------------------------- primitives


def test_word_count_counts_han_characters():
    # A whole Han run must not collapse to a single token.
    assert pp.word_count("人口流动与城市化") == 8
    assert pp.word_count("人口流动 and cities") == 6


def test_source_script_ok_accepts_han_and_rejects_latin():
    cfg = _zh_cfg()
    assert pp.source_script_ok(ZH_PROSE, cfg) is True
    assert pp.source_script_ok("English prose only.", cfg) is False
    # A Han-bearing Japanese chunk passes the *chunk* script check: a Chinese
    # paper quoting Japanese is not separable from Japanese here. The document
    # gate below is what quarantines Japanese documents.
    assert pp.source_script_ok(JA_PROSE, cfg) is True


def test_cjk_kana_share_separates_chinese_from_japanese():
    assert pp.cjk_kana_share(ZH_PROSE) == 0.0
    assert pp.cjk_kana_share(JA_PROSE) > 0.20


# ------------------------------------------------------------ source gate


def test_source_gate_accepts_chinese_prose():
    assert source_gate_reason(ZH_PROSE, _zh_cfg()) is None


def test_source_gate_rejects_english_prose_in_chinese_pipeline():
    assert source_gate_reason("English prose only, no Han here.", _zh_cfg()) in {
        "low_english_latin_signal",
        "non_english_language",
    }


def test_source_gate_keeps_han_chunk_even_if_lingua_says_japanese():
    # lingua calls Chinese chunks with a Japanese quotation "Japanese"; the chunk
    # gate must not act on that, only the document-level kana gate does.
    assert source_gate_reason(JA_PROSE, _zh_cfg()) is None


# --------------------------------------------------------- postprocess pass


def test_postprocess_accepts_chinese_pair():
    accepted, reasons = _run_pp(
        [{"id": "s:1:0", "en": ZH_PROSE, "fa": FA_PROSE, "domain": "Physics"}]
    )
    assert accepted == 1
    assert not reasons


def test_postprocess_rejects_english_source_in_chinese_pipeline():
    en = "English prose only, no Han characters in this row at all."
    accepted, reasons = _run_pp(
        [{"id": "s:1:0", "en": en, "fa": FA_PROSE, "domain": "Physics"}]
    )
    assert accepted == 0
    assert reasons.get("low_english_latin_signal") == 1


# ------------------------------------------------------ document language gate


def test_document_language_gate_chinese_passes():
    text = (ZH_PROSE + "\n") * 5
    assert pp.source_document_language_reason(text, "zh") is None


def test_document_language_gate_japanese_quarantined():
    text = (JA_PROSE + "\n") * 5
    reason = pp.source_document_language_reason(text, "zh")
    assert reason and reason.startswith("foreign_language_document")
    assert "kana_share" in reason


def test_document_language_gate_english_in_chinese_pipeline_quarantined():
    text = ("English prose only, no Han characters here.\n" * 5)
    reason = pp.source_document_language_reason(text, "zh")
    assert reason and "han_ratio" in reason


def test_document_language_gate_russian_unchanged():
    text = ("Русский научный текст без латиницы.\n" * 5)
    assert pp.source_document_language_reason(text, "ru") is None
    assert pp.source_document_language_reason(
        "English prose only, no Cyrillic here.\n" * 5, "ru"
    ).startswith("foreign_language_document")


# -------------------------------------------------------------- chunk split


def test_chinese_split_uses_zh_segmenter_and_no_space_join():
    from translate_text import _detect_language, split_into_chunks

    text = (
        "本文研究人口流动。结果表明影响显著！第三句提出了新的机制？"
        "最后一句总结了全文的研究贡献和现实意义。"
    )
    assert _detect_language(text) == "zh"
    chunks = split_into_chunks(text, 20)
    assert len(chunks) > 1
    # Chinese sentences are packed without inserted spaces.
    assert "".join(chunks) == text
    assert not any("。 " in chunk or "！ " in chunk or "？ " in chunk for chunk in chunks)


# ----------------------------------------------------------------- prompts


def test_translation_prompt_names_chinese():
    from translate_batch import build_system_prompt

    prompt = build_system_prompt("__FAIL__", source_language="zh")
    assert "Chinese academic and scientific text" in prompt


def test_approval_prompt_names_chinese():
    from worker_approver import build_approval_prompt

    prompt = build_approval_prompt("zh", "Persian")
    assert "from Chinese to Persian" in prompt


# ------------------------------------------------------------ math prose


def test_math_prose_count_is_han_aware():
    from math_protection import meaningful_prose_word_count, is_formula_only

    assert meaningful_prose_word_count(ZH_MATH) >= 3
    assert is_formula_only(ZH_MATH, 3) is False


# ----------------------------------------------------- pair length cap (CJK)


def test_length_filter_allows_longer_persian_for_chinese_source():
    zh = ZH_PROSE * 4  # still under max_en_chars
    fa_long = "کلمه " * 2800  # ~14k chars: over the 10k cap, under the CJK cap
    assert pp.reject_length({"en": zh, "fa": fa_long}, _zh_cfg()) is None

    latin = "word " * 1500  # same Persian target, Latin source keeps the 10k cap
    assert (
        pp.reject_length({"en": latin, "fa": fa_long}, _en_cfg()) == "fa_too_long"
    )


def test_pair_consistency_allows_chinese_expansion_only_for_cjk_source():
    # Chinese source with ~6x expansion: above the Latin/Cyrillic cap, inside
    # the CJK cap.
    fa_words = ["کلمه"] * max(1, (len(ZH_PROSE) * 6) // 5)
    fa = " ".join(fa_words)
    assert pp.reject_pair_consistency({"en": ZH_PROSE, "fa": fa}, _zh_cfg()) is None

    # The same ~6x expansion from a Latin source stays capped at 4x.
    latin_en = "word " * 20
    latin_fa = "کلمه " * 120
    assert (
        pp.reject_pair_consistency({"en": latin_en, "fa": latin_fa}, _en_cfg())
        == "target_too_long_for_source"
    )
