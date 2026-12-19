"""Flattened-table sources with no prose line (issue 8).

`broken_table` reports any table shape and measured 0.70 precision after pipe
tables were excluded; most of its false positives are a grid *inside* a chunk
that still has a sentence. What ships is the narrower `table_only` rule: the
source has no prose line at all. The first band measured 0.68, so the prose
veto below now also treats captions, numbered headings, subfigure labels and
path-diagram labels as prose. On the judged sample the narrowed band was 1.00.
"""

import yaml

import preprocess_translations as pp

CFG = yaml.safe_load(open("preprocess_translations.yaml", encoding="utf-8"))
FA = "این یک ترجمهٔ فارسی است که به‌اندازهٔ کافی طولانی است."
CELLS = "0\n10\n20\n30\n40\n50"


def row(en, fa=FA):
    return {"id": "3:3", "en": en, "fa": fa, "domain": "Engineering"}


def verdict(en, cfg=None):
    return pp.reject_table_only(row(en), cfg or CFG)


# ------------------------------------------------------------ flattened tables

def test_rejects_a_bare_numeric_grid():
    assert verdict(CELLS) == "table_only"


def test_rejects_cells_with_short_labels():
    assert verdict(f"变量\n{CELLS}") == "table_only"


def test_rejects_short_labels_mixed_with_numbers():
    text = "转子内径\n10.33\n转子高度\n2.378\n转速\n0.25\n0.75\n1.5"
    assert verdict(text) == "table_only"


def test_rejects_a_long_label_without_a_sentence():
    # Nine characters, no inner punctuation and no sentence ending: a cell.
    assert verdict(f"每台空预器受热面积\n{CELLS}") == "table_only"


# ---------------------------------------------------------------- prose vetoes

def test_keeps_a_prose_sentence_before_the_grid():
    text = (
        "根据指标体系,利用上述标度法,通过邀请本领域 8 位专家分别对指标的重要程度打分\n"
        + CELLS
    )
    assert verdict(text) is None


def test_keeps_a_sentence_fragment_with_inner_punctuation():
    # A false positive the first band let through: a cut sentence continuation.
    assert verdict(",则三个主成分可依次写\n" + CELLS) is None


def test_keeps_a_cjk_fragment_of_twelve_chars_or_more():
    # `汉-本族语词典解释不全面` is a survey item, judged prose, not a cell.
    assert verdict("汉-本族语词典解释不全面\n" + CELLS) is None


def test_keeps_a_line_that_ends_a_sentence():
    assert verdict("该结果与现场监测一致。\n" + CELLS) is None


def test_keeps_a_figure_caption_line():
    assert verdict("图4 悬臂板颤振响应与模拟响应对比\n" + CELLS) is None


def test_keeps_subfigure_labels():
    assert verdict("(a) 最小支撑半径\n" + CELLS) is None


def test_keeps_a_numbered_section_heading():
    assert verdict("4.3进一步分析\n" + CELLS) is None


def test_keeps_path_diagram_labels():
    # Structural-equation path labels read as prose to a judge, not as cells.
    assert verdict("神经质(妻)→妻子支持→婚姻质量(妻)\n" + CELLS) is None


# ------------------------------------------------------------- shape details

def test_keeps_a_preserved_pipe_table():
    text = "| 变量 | 均值 | 标准差 |\n|---|---|---|\n| 1 | 2.5 | 0.4 |"
    assert verdict(text) is None


def test_cell_share_floor_comes_from_the_config():
    # Six cells of twelve lines is 0.50, below the 0.55 floor.
    text = "变量\n" + CELLS + "\n类别\n单位\n数量\n名称\n说明"
    assert verdict(text) is None
    cfg = yaml.safe_load(open("preprocess_translations.yaml", encoding="utf-8"))
    cfg["filters"]["table_only"]["min_cell_share"] = 0.5
    assert verdict(text, cfg) == "table_only"


def test_the_rule_can_be_disabled():
    cfg = yaml.safe_load(open("preprocess_translations.yaml", encoding="utf-8"))
    cfg["filters"]["table_only"]["enabled"] = False
    assert verdict(CELLS, cfg) is None
