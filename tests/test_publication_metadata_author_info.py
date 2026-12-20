"""Masthead and author-block rejections (issues 4 and 5) at the gate.

`furniture_dominated` drops a chunk only when it has no content line at all, so
a masthead that also prints the journal name, and an author block that also
prints a name, survived it and were translated. These two rules take that next
slice and stop there: a title page keeps its title, an abstract stays, and a
paragraph that happens to mention an institution is prose, not an author block.

Both are whole-chunk, dominance-based, size-capped and sentence-vetoed.
"""

import yaml

import preprocess_translations as pp

CFG = yaml.safe_load(open("preprocess_translations.yaml", encoding="utf-8"))


def row(en):
    return {"id": "3:3", "en": en, "fa": "متن", "domain": "Engineering"}


def metadata_verdict(en, cfg=None):
    return pp.reject_publication_metadata(row(en), cfg or CFG)


def author_verdict(en, cfg=None):
    return pp.reject_author_info(row(en), cfg or CFG)


# ------------------------------------------------------------------- mastheads

def test_rejects_a_cjk_masthead_block():
    text = (
        "中国科学: 地球科学 2023 年 第 53 卷 第 4 期\n"
        "引用格式: 张三, 李四. 2023. 论文题目. 中国科学, 53(4): 1-10"
    )
    assert metadata_verdict(text) == "publication_metadata"


def test_rejects_an_issn_and_doi_block():
    text = "ISSN 1006-9283\nDOI: 10.1360/N072022-0001"
    assert metadata_verdict(text) == "publication_metadata"


def test_rejects_a_copyright_and_received_block():
    text = (
        "Received: 12 May 2023\nAccepted: 3 June 2023\n"
        "Copyright © 2023 by the authors"
    )
    assert metadata_verdict(text) == "publication_metadata"


def test_keeps_a_prose_sentence_that_quotes_a_doi():
    text = (
        "数据可从 https://doi.org/10.1016/j.petrol.2021.109384 获取,"
        "与文献报道一致,本文的分析方法在其基础上做了改进。"
    )
    assert metadata_verdict(text) is None


def test_keeps_a_masthead_prefix_above_a_body_paragraph():
    text = (
        "第 53 卷 第 4 期\n"
        + "本文以某地铁车站深基坑工程为背景,通过现场监测与数值模拟相结合的方法,"
        "分析了开挖过程中围护结构的变形规律与周边地表沉降的空间分布特征。" * 3
    )
    assert metadata_verdict(text) is None


def test_keeps_a_title_page_because_the_title_is_content():
    text = (
        "智能城市应用·2024 第7卷 第9期\n"
        "22 Copyright © 2024 by authors and Viser Technology Pte. Ltd.\n"
        "高层建筑暖通设计中存在的问题及改进策略吴海博"
    )
    # Two metadata lines dominate the characters, but the title line is
    # content and longer than a fragment: this is the band the export judged
    # sample called a false positive, so the content-line cap keeps it.
    assert metadata_verdict(text) is None


def test_metadata_band_comes_from_the_config():
    cfg = yaml.safe_load(open("preprocess_translations.yaml", encoding="utf-8"))
    text = "ISSN 1006-9283\nDOI: 10.1360/N072022-0001"
    assert metadata_verdict(text, cfg) == "publication_metadata"
    cfg["filters"]["publication_metadata"]["enabled"] = False
    assert metadata_verdict(text, cfg) is None
    cfg["filters"]["publication_metadata"]["enabled"] = True
    cfg["filters"]["publication_metadata"]["min_metadata_lines"] = 3
    assert metadata_verdict(text, cfg) is None


# --------------------------------------------------------------- author blocks

def test_rejects_an_affiliation_block_with_contacts():
    text = (
        "1. 刘向东，广东工业大学法学院，广东广州，510520, 1129359563@qq.com\n"
        "2. 姚琳，广东工业大学法学院，广东广州，510520\n"
        "3. *通讯作者：刘向东"
    )
    assert author_verdict(text) == "author_info"


def test_rejects_a_bracketed_author_biography():
    text = (
        "【作者简介】刘向东(1999-),男,汉族,广东惠州人,广东工业大学法学院硕士研究生,"
        "研究方向:行政管理、党史党建。"
    )
    # One line only: the biography band needs the block, not a single line.
    assert author_verdict(text) is None
    two = text + "\n姚琳(2001-),女,汉族,广东梅州人,广东工业大学法学院学生,研究方向:思想政治教育。"
    assert author_verdict(two) == "author_info"


def test_keeps_a_title_page_with_authors_below_it():
    text = (
        "高层建筑暖通设计中存在的问题及改进策略\n"
        "吴海博\n"
        "河北拓朴建筑设计有限公司,河北 石家庄 050000"
    )
    assert author_verdict(text) is None


def test_keeps_prose_that_mentions_an_institution():
    text = (
        "作者在广东工业大学法学院完成了调研,样本覆盖三个年级的学生,"
        "并结合课程设置讨论了教学改革的路径与效果。"
    )
    assert author_verdict(text) is None


def test_both_rules_run_in_the_served_csv_pass():
    """Phase 4: the gate-only predicates are also export filters.

    Before this, a chunk translated before the gate rule existed still reached
    the served CSV, so the export had to reject the same shape itself. They sit
    after the four moved rules, keeping the attribution phase 2 measured.
    """
    names = [fn.__name__ for fn in pp.FILTERS]
    assert "reject_publication_metadata" in names
    assert "reject_author_info" in names
    assert names.index("reject_table_only") < names.index("reject_publication_metadata")
    assert names.index("reject_publication_metadata") < names.index("reject_language")


def test_author_band_comes_from_the_config():
    cfg = yaml.safe_load(open("preprocess_translations.yaml", encoding="utf-8"))
    text = (
        "1. 刘向东，广东工业大学法学院，广东广州，510520, 1129359563@qq.com\n"
        "2. 姚琳，广东工业大学法学院，广东广州，510520"
    )
    assert author_verdict(text, cfg) == "author_info"
    cfg["filters"]["author_info"]["enabled"] = False
    assert author_verdict(text, cfg) is None
    cfg["filters"]["author_info"]["enabled"] = True
    cfg["filters"]["author_info"]["min_author_lines"] = 3
    assert author_verdict(text, cfg) is None
