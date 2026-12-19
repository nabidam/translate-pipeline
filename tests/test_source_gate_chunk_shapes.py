"""The export cleaner's narrow chunk shapes, moved to the source gate.

Roadmap phase 2 (`docs/ROADMAP_ZH_PAPERS_QUALITY_2026-06-19.md` §4): the rules
that ship are the ones a judged sample agreed on at export, applied one stage
earlier so the translation call is not spent on a row that will be dropped.
The predicate is the *same function* the export pass calls; only the call site
is new. These tests pin the gate wiring, not the rule bodies — those live in
`tests/test_caption_short_pair.py`, `tests/test_table_only.py` and
`tests/test_furniture_dominated.py`.
"""

import yaml

import preprocess_translations as pp
from source_gate import GATE_REASONS, source_gate_reason, source_gate_rule_hits

CFG = yaml.safe_load(open("preprocess_translations.yaml", encoding="utf-8"))
# The worker injects the pipeline's source language into the gate config; a
# zh pipeline judged by the English Latin floor would reject almost everything.
CFG = {**CFG, "source_language": "zh"}


def cfg_with(filters: dict) -> dict:
    """Base config with one level of a filter block overridden."""
    merged = dict(CFG["filters"])
    for name, value in filters.items():
        merged[name] = {**(merged.get(name) or {}), **value}
    return {**CFG, "filters": merged}


def gate(text, cfg=None):
    return source_gate_reason(text, cfg or CFG, math_protection_enabled=True)


def hits(text, cfg=None):
    return source_gate_rule_hits(text, cfg or CFG, math_protection_enabled=True)


def test_every_shipped_reason_is_named():
    for reason in ("caption_only", "short_pair"):
        assert reason in GATE_REASONS, reason


# ---------------------------------------------------------- caption records

def test_rejects_a_chunk_that_is_one_caption():
    assert gate("图4 表流湿地+草甸湿地+林下湿地施工过程及总体效果") == "caption_only"


def test_rejects_a_caption_with_other_rules_disabled():
    # The reason comes from the caption predicate itself, not from a neighbour.
    cfg = cfg_with({"short_pair": {"enabled": False}})
    assert "caption_only" in hits("图6 图7 图8", cfg)


def test_keeps_a_caption_next_to_body_text():
    text = (
        "图4 施工过程\n"
        "本文以某地铁车站深基坑工程为背景,分析了围护结构的变形规律。"
    )
    assert "caption_only" not in hits(text)


# --------------------------------------------------------------- thin sources

def test_rejects_a_bare_label_or_word():
    for text in ("帐篷", "内容", "验证性因子分析", "PBS 缓冲液"):
        assert "short_pair" in hits(text), text


def test_rejects_a_table_header_row():
    assert gate("出席人数\n迟到人数") == "short_pair"


def test_keeps_a_row_at_the_character_floor():
    # Ten characters is where the judged sample stopped agreeing that the row
    # was a fragment.
    assert "short_pair" not in hits("教学案例不是标准答案")


def test_keeps_a_short_sentence():
    assert "short_pair" not in hits("他不是好人。")


def test_short_pair_floor_comes_from_the_config():
    cfg = cfg_with({"short_pair": {"min_source_chars": 20}})
    assert "short_pair" in hits("教学案例不是标准答案", cfg)
    cfg = cfg_with({"short_pair": {"enabled": False}})
    assert "short_pair" not in hits("教学案例不是标准答案", cfg)
