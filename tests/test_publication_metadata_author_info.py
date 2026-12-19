"""Masthead rejection (issue 4) at the gate.

`furniture_dominated` drops a chunk only when it has no content line at all, so
a masthead that also prints the journal name survived it and was translated.
This rule takes that slice and stops there: a title page keeps its title, an
abstract stays, and a sentence that quotes a DOI is prose.

Whole-chunk, dominance-based, size-capped, content-vetoed.
"""

import yaml

import preprocess_translations as pp

CFG = yaml.safe_load(open("preprocess_translations.yaml", encoding="utf-8"))


def row(en):
    return {"id": "3:3", "en": en, "fa": "متن", "domain": "Engineering"}


def verdict(en, cfg=None):
    return pp.reject_publication_metadata(row(en), cfg or CFG)


def test_rejects_a_cjk_masthead_block():
    text = (
        "中国科学: 地球科学 2023 年 第 53 卷 第 4 期\n"
        "引用格式: 张三, 李四. 2023. 论文题目. 中国科学, 53(4): 1-10"
    )
    assert verdict(text) == "publication_metadata"


def test_rejects_an_issn_and_doi_block():
    assert verdict("ISSN 1006-9283\nDOI: 10.1360/N072022-0001") == "publication_metadata"


def test_rejects_a_copyright_and_received_block():
    text = (
        "Received: 12 May 2023\nAccepted: 3 June 2023\n"
        "Copyright © 2023 by the authors"
    )
    assert verdict(text) == "publication_metadata"


def test_keeps_a_prose_sentence_that_quotes_a_doi():
    text = (
        "数据可从 https://doi.org/10.1016/j.petrol.2021.109384 获取,"
        "与文献报道一致,本文的分析方法在其基础上做了改进。"
    )
    assert verdict(text) is None


def test_keeps_a_masthead_prefix_above_a_body_paragraph():
    text = (
        "第 53 卷 第 4 期\n"
        + "本文以某地铁车站深基坑工程为背景,通过现场监测与数值模拟相结合的方法,"
        "分析了开挖过程中围护结构的变形规律与周边地表沉降的空间分布特征。" * 3
    )
    assert verdict(text) is None


def test_keeps_a_title_page_because_the_title_is_content():
    text = (
        "智能城市应用·2024 第7卷 第9期\n"
        "22 Copyright © 2024 by authors and Viser Technology Pte. Ltd.\n"
        "高层建筑暖通设计中存在的问题及改进策略吴海博"
    )
    # Two metadata lines dominate the characters, but the title line is content
    # and longer than a fragment: this is the band the export judged sample
    # called a false positive, so the content-line cap keeps it.
    assert verdict(text) is None


MASTHEAD_WITH_AUTHOR = (
    "智能城市应用·2024 第7卷 第9期\n"
    "22 Copyright © 2024 by authors and Viser Technology Pte. Ltd.\n"
    "谢李鑫  赵国强\n"
    "中煤航测遥感集团有限公司"
)


def test_a_chunk_with_an_author_line_belongs_to_the_author_rule():
    text = MASTHEAD_WITH_AUTHOR
    assert verdict(text) is None


def test_band_comes_from_the_config():
    text = "ISSN 1006-9283\nDOI: 10.1360/N072022-0001"
    cfg = yaml.safe_load(open("preprocess_translations.yaml", encoding="utf-8"))
    assert verdict(text, cfg) == "publication_metadata"
    cfg["filters"]["publication_metadata"]["enabled"] = False
    assert verdict(text, cfg) is None
    cfg["filters"]["publication_metadata"]["enabled"] = True
    cfg["filters"]["publication_metadata"]["min_metadata_lines"] = 3
    assert verdict(text, cfg) is None
    cfg["filters"]["publication_metadata"]["min_metadata_lines"] = 2
    cfg["filters"]["publication_metadata"]["max_chars"] = 10
    assert verdict(text, cfg) is None
