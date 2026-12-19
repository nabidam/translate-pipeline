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
    for reason in (
        "caption_only",
        "short_pair",
        "table_only",
        "furniture_dominated",
        "publication_metadata",
        "author_info",
    ):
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


# ----------------------------------------------------------- flattened tables

CELLS = "0\n10\n20\n30\n40\n50"


def test_rejects_a_bare_numeric_grid():
    # `digit_dominated` and the Latin floor claim a numeric grid before the
    # table rule does; all three reject the same chunk, and the table rule is
    # the one that still names it when the other two are off.
    assert "table_only" in hits(CELLS)
    cfg = cfg_with(
        {"artifact_filter": {"max_digit_ratio": 2.0}, "language_validation": {"enabled": False}}
    )
    assert gate(CELLS, cfg) == "table_only"


def test_rejects_cells_with_short_labels():
    assert "table_only" in hits(f"变量\n{CELLS}")


def test_keeps_a_table_inside_a_chunk_that_has_prose():
    text = (
        "根据指标体系,利用上述标度法,通过邀请本领域 8 位专家分别对指标的"
        "重要程度打分\n" + CELLS
    )
    assert "table_only" not in hits(text)


def test_keeps_a_grid_with_a_figure_caption():
    assert "table_only" not in hits(f"图4 悬臂板颤振响应与模拟响应对比\n{CELLS}")


# ------------------------------------------------------------ page furniture

def test_rejects_a_chunk_that_is_only_classification_codes():
    assert gate("中图分类号:TM615\n文献标识码:A") == "furniture_dominated"


def test_keeps_a_title_page_because_the_title_is_content():
    text = (
        "智能城市应用·2024 第7卷 第9期\n"
        "Smart City Application.2024,7(9)\n"
        "22 Copyright © 2024 by authors and Viser Technology Pte. Ltd.\n"
        "高层建筑暖通设计中存在的问题及改进策略吴海博\n"
        "河北拓朴建筑设计有限公司,河北 石家庄 050000"
    )
    assert "furniture_dominated" not in hits(text)


def test_keeps_a_masthead_above_a_real_paragraph():
    text = (
        "水电科技·2024 第7卷 第5期\n"
        "108 Copyright © 2024 by authors and Viser Technology Pte. Ltd.\n"
        "本文以某地铁车站深基坑工程为背景,通过现场监测与数值模拟相结合的方法,"
        "分析了开挖过程中围护结构的变形规律与周边地表沉降的空间分布特征。"
    )
    assert "furniture_dominated" not in hits(text)


def test_the_gate_is_stricter_than_export_because_it_has_no_document_context():
    # Export knows the line repeats in the document; the gate only has the
    # chunk, so an unmarked running head leaves the chunk as content and it
    # survives. Paying for one chunk is the intended trade.
    text = "Indexed in the Thai-Journal Citation Index (TCI 2)\n" * 3
    repeated = frozenset(
        {pp.furniture_key("Indexed in the Thai-Journal Citation Index (TCI 2)")}
    )
    assert (
        pp.reject_furniture_dominated(
            {"en": text, "_furniture": pp.furniture_stats(text, repeated)}, CFG
        )
        == "furniture_dominated"
    )
    assert "furniture_dominated" not in hits(text)


# ----------------------------------------------------- masthead and author block

def test_rejects_a_masthead_that_also_prints_the_journal_name():
    # The journal name is a content line to the furniture classifier, so
    # `furniture_dominated` lets the chunk through; this rule drops it.
    text = (
        "中国科学: 地球科学\n"
        "2023 年 第 53 卷 第 4 期\n"
        "引用格式: 张三, 李四. 2023. 论文题目. 中国科学, 53(4): 1-10"
    )
    assert "furniture_dominated" not in hits(text)
    assert gate(text) == "publication_metadata"


def test_rejects_an_author_block_that_also_prints_names():
    text = (
        "1. 刘向东，广东工业大学法学院，广东广州，510520, 1129359563@qq.com\n"
        "2. 姚琳，广东工业大学法学院，广东广州，510520\n"
        "3. *通讯作者：刘向东"
    )
    assert gate(text) == "author_info"


# ------------------------------------------------- measurement-only invariants

def test_a_chunk_tripping_two_ceilings_reports_one_reason():
    # A bibliography carries several links, so it can trip the DOI and the URL
    # ceiling at once; both attribute to `reference_like`. Production returns
    # one reason, so the measurement list must not count the rule twice.
    text = (
        "References\n"
        "[1] A. Author, Title one. https://example.org/one doi:10.1000/one\n"
        "[2] B. Author, Title two. https://example.org/two doi:10.1000/two\n"
        "[3] C. Author, Title three. https://example.org/three doi:10.1000/three"
    )
    reasons = hits(text)
    assert reasons[0] == "reference_like"
    assert len(reasons) == len(set(reasons))
