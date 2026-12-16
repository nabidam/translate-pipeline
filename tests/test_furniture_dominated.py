"""Page-furniture rejection (issues 4, 5 and 6).

Three of the reported defects are the same thing seen through different
detectors: a chunk that carries the journal's running head, the printed page
number, the DOI/ISSN/ISBN/classification block, and the author's biography.

The fix is a rejection, not an edit. `en` and `fa` are wrapped independently, so
cutting a masthead line out of one field and not the other would put a
translation pair out of step. What is rejected is a row whose source is mostly
furniture and has almost nothing else left — the "rest is thin" condition is
what keeps a chunk that happens to start with a masthead but still holds a real
paragraph.

The negative cases are the ones that matter: a short title line, a prose line
that mentions a volume number, a table with a bare number per row, and a bare
number in the middle of a chunk (a cell value, not a page number).
"""

import yaml

import preprocess_translations as pp

CFG = yaml.safe_load(open("preprocess_translations.yaml", encoding="utf-8"))


def stats(text, repeated=frozenset()):
    return pp.furniture_stats(text, repeated)


def kind(line, repeated=frozenset(), edge=False):
    return pp.furniture_line_kind(line, repeated, edge=edge)


def row(en, fa="متن فارسی نمونه که به‌اندازهٔ کافی طولانی است و ترجمه را می‌سازد."):
    return {"id": "9:1", "en": en, "fa": fa, "domain": "Engineering"}


def verdict(en, repeated=frozenset(), cfg=None):
    cfg = cfg or CFG
    return pp.reject_furniture_dominated(
        pp.canonicalize_row(row(en), cfg, repeated), cfg
    )


# ------------------------------------------------------------------ line kinds


def test_classifies_a_running_head_a_page_number_and_a_metadata_block():
    assert kind("工程建设·2022 第5卷 第10期") == "metadata"
    assert kind("154", edge=True) == "page"
    assert kind("( 717 ) 175", edge=True) == "page"
    assert kind("中图分类号:TM615") == "metadata"
    assert kind("DOI:10.33142/ec.v7i12.14550") == "metadata"
    assert kind("Copyright © 2022 by authors and Viser Technology Pte. Ltd.") == "metadata"
    assert kind("作者简介:徐国巍(1992.6—),男") == "author"
    assert kind("hjwang@mail.ncku.edu.tw") == "author"
    assert kind("河北建筑设计研究院有限责任公司,河北 石家庄 050000") == "author"
    assert kind("─ ─") == "page"


def test_a_bare_number_is_a_page_number_only_at_a_chunk_edge():
    # "220" in the middle of a chunk is a table cell or an equation value; it is
    # issue 8, not page furniture.
    assert kind("220", edge=False) is None
    assert kind("220", edge=True) == "page"


def test_a_line_that_repeats_in_the_document_is_furniture():
    repeated = frozenset({pp.furniture_key("Indexed in the Thai-Journal Citation Index (TCI 2)")})
    assert kind("Indexed in the Thai-Journal Citation Index (TCI 2)", repeated) == "repeated"
    assert kind("本文提出了一种新的调度方法。", repeated) is None


def test_prose_that_mentions_metadata_is_not_furniture():
    # A sentence ending in a full stop is never a metadata line, however many
    # volume or date markers it quotes.
    assert kind("本文第 3 期试验结果与文献一致,说明该方法有效。") is None
    assert kind("本文研究的是第 3 期试验。") is None
    assert kind("自动化关键设备之工业机器人橡塑[J].技术与装备,2022(2):58-65.") is None


def test_a_short_affiliation_or_title_line_is_not_furniture_by_itself():
    # A title is content: 21 characters, no affiliation, no marker.
    assert kind("数字化技术在市政建筑道桥施工中的应用与优化") is None


# --------------------------------------------------------------- share + filter


def test_share_is_measured_over_the_line_characters():
    text = "中图分类号:TM615\n文献标识码:A"
    got = stats(text)
    assert got["share"] == 1.0
    assert got["content_chars"] == 0
    assert got["kinds"] == {"metadata": 2}


def test_rejects_a_chunk_that_is_only_classification_codes():
    assert verdict("中图分类号:TM615\n文献标识码:A") == "furniture_dominated"


def test_keeps_a_title_page_because_the_title_is_content():
    # A judged sample was explicit: the title and the author names are content,
    # so a title page is a usable pair and is kept however loud its masthead.
    text = (
        "智能城市应用·2024 第7卷 第9期\n"
        "Smart City Application.2024,7(9)\n"
        "22 Copyright © 2024 by authors and Viser Technology Pte. Ltd.\n"
        "高层建筑暖通设计中存在的问题及改进策略吴海博\n"
        "河北拓朴建筑设计有限公司,河北 石家庄 050000"
    )
    assert stats(text)["share"] >= 0.5
    assert verdict(text) is None


def test_keeps_a_masthead_with_author_names_below_the_sentence_band():
    # Author names are content lines too. This row sits at share 0.92 with 8
    # characters of content, i.e. exactly the band the judged sample rejected as
    # a false positive, so it is kept. Only a row with no content line at all is
    # dropped.
    text = (
        "智能城市应用·2024 第7卷 第9期\n"
        "22 Copyright © 2024 by authors and Viser Technology Pte. Ltd.\n"
        "谢李鑫  赵国强\n"
        "中煤航测遥感集团有限公司"
    )
    got = stats(text)
    assert got["share"] > 0.9
    assert got["content_lines"] == ["谢李鑫  赵国强"]
    assert verdict(text) is None


# Every line carries a marker; a bare English masthead line without `Vol.` is
# not recognised as furniture (see test_an_unmarked_english_masthead_line).
MASTHEAD = (
    "水电科技·2024 第7卷 第5期\n"
    "108 Copyright © 2024 by authors and Viser Technology Pte. Ltd.\n"
)
SENTENCE = (
    "本文以某地铁车站深基坑工程为背景,通过现场监测与数值模拟相结合的方法,"
    "分析了开挖过程中围护结构的变形规律与周边地表沉降的空间分布特征,"
    "并据此提出了分区分级开挖与动态调整支撑轴力的施工控制措施。"
)


def test_keeps_a_chunk_that_holds_a_real_paragraph_next_to_its_masthead():
    # Over the content floor: the masthead is noise but the paragraph is the
    # pair, so the row stays and only the reported defect remains.
    text = MASTHEAD + SENTENCE * 8  # 768 characters of prose
    assert stats(text)["content_chars"] > 600
    assert verdict(text) is None


def test_the_share_is_what_decides_not_the_presence_of_a_masthead():
    # One masthead and one sentence: 81 furniture characters against 140 of
    # prose, a usable pair with a noisy prefix, so it stays.
    one = MASTHEAD + SENTENCE
    assert stats(one)["share"] < 0.5
    assert verdict(one) is None
    # A second masthead takes the same prose over the share, but the sentence
    # still ends a sentence, so the row is content and stays.
    two = MASTHEAD + MASTHEAD.replace("第5期", "第6期") + SENTENCE
    assert stats(two)["share"] >= 0.5
    assert verdict(two) is None


def test_keeps_a_short_chunk_of_pure_prose():
    assert verdict("本文提出了一种新的调度方法,并在实际系统中验证了其有效性。") is None


def test_a_table_of_bare_numbers_is_not_page_furniture():
    text = "额定蒸发量\n220\n额定发电量\n65\n额定功率\n30"
    assert verdict(text) is None


def test_can_be_disabled_from_config():
    cfg = yaml.safe_load(open("preprocess_translations.yaml", encoding="utf-8"))
    cfg["filters"]["furniture_dominated"]["enabled"] = False
    assert verdict("中图分类号:TM615\n文献标识码:A", cfg=cfg) is None


def test_thresholds_come_from_the_config():
    cfg = yaml.safe_load(open("preprocess_translations.yaml", encoding="utf-8"))
    knobs = cfg["filters"]["furniture_dominated"]
    # Masthead, copyright, one name line and an affiliation: share 0.92, one
    # 8-character content line.
    text = (
        "智能城市应用·2024 第7卷 第9期\n"
        "22 Copyright © 2024 by authors and Viser Technology Pte. Ltd.\n"
        "谢李鑫  赵国强\n"
        "中煤航测遥感集团有限公司"
    )
    # Defaults: the content-line cap of 0 keeps it.
    assert knobs["max_content_line_chars"] == 0
    assert verdict(text, cfg=cfg) is None
    # Widening the cap to the rejected 20-character band drops it...
    knobs["max_content_line_chars"] = 20
    assert verdict(text, cfg=cfg) == "furniture_dominated"
    # ...and the share bar still gates inside that band.
    knobs["max_share"] = 0.95
    assert verdict(text, cfg=cfg) is None


# ------------------------------------------------------------ repetition index


def test_repetition_index_finds_the_running_head_of_a_document(tmp_path):
    head = "Indexed in the Thai-Journal Citation Index (TCI 2)"
    rows = [
        {"id": f"77:{i}", "en": f"{head}\n第{i} 节的正文内容在这里,长度足够作为一行。", "fa": "متن"}
        for i in range(4)
    ]
    rows.append({"id": "78:0", "en": f"{head}\n另一份文档的正文,不应共享索引。", "fa": "متن"})
    path = tmp_path / "in.csv"
    import csv

    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=["id", "en", "fa"])
        writer.writeheader()
        writer.writerows(rows)

    index = pp.build_repetition_index(str(path), CFG)
    assert pp.furniture_key(head) in index["77"]
    # A single chunk cannot establish a repetition.
    assert "78" not in index


def test_repetition_index_is_empty_when_the_filter_is_off(tmp_path):
    cfg = yaml.safe_load(open("preprocess_translations.yaml", encoding="utf-8"))
    cfg["filters"]["furniture_dominated"]["enabled"] = False
    path = tmp_path / "in.csv"
    path.write_text("id,en,fa\n1:0,正文,متن\n", encoding="utf-8")
    assert pp.build_repetition_index(str(path), cfg) == {}
