"""Caption-only rows and sources too thin to teach a translation (issues 9, 10).

Both rules are whole-row rejections, and both were narrowed by a judged sample
before shipping:

- a caption *line* inside a body chunk is kept, because cutting it out would
  leave its Persian sentence with no source (issue 9's flags are 64% of that
  shape);
- the short-pair floor is measured in characters and set at ten, because below
  it the judged rows were labels and at ten and above they were phrases.
"""

import yaml

import preprocess_translations as pp

CFG = yaml.safe_load(open("preprocess_translations.yaml", encoding="utf-8"))
FA = "این یک ترجمهٔ فارسی است که به‌اندازهٔ کافی طولانی است."


def row(en, fa=FA):
    return {"id": "3:3", "en": en, "fa": fa, "domain": "Engineering"}


def caption_verdict(en, cfg=None):
    return pp.reject_caption_only(row(en), cfg or CFG)


def short_verdict(en, cfg=None):
    return pp.reject_short_pair(row(en), cfg or CFG)


# ------------------------------------------------------------- caption records

def test_rejects_a_chunk_that_is_one_caption():
    assert caption_verdict("图4 表流湿地+草甸湿地+林下湿地施工过程及总体效果") == "caption_only"


def test_rejects_every_caption_marker_form():
    for text in (
        "图6 图7 图8",
        "表2 模型分类结果及数据的实际分布",
        "Figure 3 Convergence of the solver",
        "Tab. 1 Parameters",
        "図2 実験装置",
        "图 12 施工流程",
    ):
        assert caption_verdict(text) == "caption_only", text


def test_rejects_a_chunk_of_several_caption_lines():
    assert caption_verdict("图1 低碳钢拉伸实验\n图2 有限元模型") == "caption_only"


def test_keeps_a_caption_next_to_body_text():
    # The defect is the caption, the pair is the paragraph: cutting the caption
    # line would desynchronise en and fa, so the row stays.
    text = "图4 施工过程\n本文以某地铁车站深基坑工程为背景,分析了围护结构的变形规律。"
    assert caption_verdict(text) is None


def test_keeps_prose_that_mentions_a_figure():
    assert caption_verdict("图4 给出了施工过程,与现场监测结果一致。") is None
    assert caption_verdict("由图 3 可知,温度对结果影响显著,这与文献一致。") is None


def test_a_caption_that_ends_a_sentence_is_prose():
    assert caption_verdict("表 2 表明分类结果是稳定的。") is None


def test_a_very_long_caption_row_is_not_a_caption():
    text = "图4 " + "施工过程及总体效果" * 20
    assert len(text) > 160
    assert caption_verdict(text) is None


def test_caption_limits_come_from_the_config():
    cfg = yaml.safe_load(open("preprocess_translations.yaml", encoding="utf-8"))
    text = "图4 表流湿地+草甸湿地+林下湿地施工过程及总体效果"
    assert caption_verdict(text, cfg) == "caption_only"
    cfg["filters"]["caption_only"]["enabled"] = False
    assert caption_verdict(text, cfg) is None
    cfg["filters"]["caption_only"]["enabled"] = True
    cfg["filters"]["caption_only"]["max_chars"] = 10
    assert caption_verdict(text, cfg) is None


def test_caption_rule_runs_before_the_short_pair_rule():
    # A three-character caption is both; the more specific reason wins so the
    # rejection report stays readable.
    assert pp.FILTERS.index(pp.reject_caption_only) < pp.FILTERS.index(pp.reject_short_pair)
    assert caption_verdict("图1") == "caption_only"


# --------------------------------------------------------------- thin sources

def test_rejects_a_bare_label_or_word():
    for text in ("帐篷", "内容", "有", "验证性因子分析", "通信条件", "PBS 缓冲液"):
        assert short_verdict(text) == "short_pair", text


def test_rejects_a_table_header_row():
    assert short_verdict("出席人数\n迟到人数") == "short_pair"


def test_rejects_a_stray_name_with_its_comma():
    assert short_verdict("姜甲玉,") == "short_pair"


def test_keeps_a_row_at_the_character_floor():
    # Ten characters is where the judged sample stopped agreeing that the row
    # was a fragment: "教学案例不是标准答案" is a clause, not a label.
    assert short_verdict("教学案例不是标准答案") is None
    assert short_verdict("深度学习在图像分类中的应用") is None


def test_keeps_a_short_sentence():
    # Six characters, but it ends a sentence, which is what separates prose from
    # a fragment.
    assert short_verdict("他不是好人。") is None


def test_keeps_a_long_source():
    assert short_verdict("本文提出了一种新的调度方法,并在实际系统中验证了其有效性。") is None


def test_short_pair_floor_comes_from_the_config():
    cfg = yaml.safe_load(open("preprocess_translations.yaml", encoding="utf-8"))
    text = "教学案例不是标准答案"
    assert short_verdict(text, cfg) is None
    cfg["filters"]["short_pair"]["min_source_chars"] = 20
    assert short_verdict(text, cfg) == "short_pair"
    cfg["filters"]["short_pair"]["enabled"] = False
    assert short_verdict(text, cfg) is None
