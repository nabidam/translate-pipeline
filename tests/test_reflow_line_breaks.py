"""Paragraph reflow: undoing the PDF's hard wrapping (issue 3).

A PDF column is about 35 Chinese characters wide, so the extractor writes a line
break every 35 characters whether or not the sentence ends there. Those breaks
are layout: 20,559 rows of the zh_papers export carry them inside sentences, and
they also make hundreds of chunks look like they were cut mid-sentence.

These tests pin both halves of the behaviour: what must be joined, and what must
be left alone. The negative cases matter more, because joining a heading, a list
item or a table row into the prose is worse than leaving the break.
"""

import yaml

import preprocess_translations as pp

CFG = yaml.safe_load(open("preprocess_translations.yaml", encoding="utf-8"))


def reflow(text, cfg=None):
    return pp.reflow_line_breaks(text, cfg or CFG)


def test_joins_chinese_hard_wrapping():
    text = (
        "这是一段被PDF硬换行打断的中文文本,每行都在句子中间\n"
        "断开,所以需要重新连接起来。第二句话也一样,\n"
        "它也在中间被打断。"
    )
    assert reflow(text) == (
        "这是一段被PDF硬换行打断的中文文本,每行都在句子中间"
        "断开,所以需要重新连接起来。第二句话也一样,"
        "它也在中间被打断。"
    )


def test_chinese_comma_is_not_a_sentence_end():
    # `，`/`,` end a clause, not a sentence; a break after one is still a wrap.
    text = "第一行以中文逗号结尾,而这一行足够长了,\n第二行继续写完这句话。"
    assert "\n" not in reflow(text)


def test_joins_latin_hard_wrapping_with_a_space():
    text = (
        "The quick brown fox jumps over the\n"
        "lazy dog and keeps running until it\n"
        "stops."
    )
    assert reflow(text) == (
        "The quick brown fox jumps over the lazy dog and keeps running until it stops."
    )


def test_joins_persian_hard_wrapping_with_a_space():
    text = (
        "این یک متن فارسی است که در میانهٔ جمله\n"
        "شکسته شده و باید دوباره به هم متصل شود."
    )
    assert reflow(text) == (
        "این یک متن فارسی است که در میانهٔ جمله شکسته شده و باید دوباره به هم متصل شود."
    )


def test_restores_the_zwnj_of_a_split_particle():
    # A break between `می` and the verb loses the ZWNJ; the join puts it back.
    text = "این کار را می\nتوان انجام داد و نتیجهٔ آن مشخص است."
    assert reflow(text) == "این کار را می\u200cتوان انجام داد و نتیجهٔ آن مشخص است."


def test_dehyphenates_a_word_broken_at_the_line_end():
    text = "the inter-\nnational standard applies here and it is\nlong enough."
    assert reflow(text) == "the international standard applies here and it is long enough."


def test_keeps_blank_line_paragraphs():
    text = "پاراگراف اول که در یک خط کامل است.\n\nپاراگراف دوم که خط دیگری است."
    assert reflow(text) == text


def test_does_not_join_a_numbered_heading_to_prose():
    text = (
        "2.3 上海A 公司绩效管理现状\n"
        "A 公司员工绩效管理由关键绩效指标、员工自我评价组成,这套体系已经运行多年。"
    )
    assert reflow(text) == (
        "2.3 上海A 公司绩效管理现状\n"
        "A 公司员工绩效管理由关键绩效指标、员工自我评价组成,这套体系已经运行多年。"
    )


def test_does_not_join_a_caption_to_the_body():
    text = (
        "图9 不同倾角下液滴直径分布\n"
        "采用控制变量的方式研究倾斜射角对雾化效果的影响,内容足够长。"
    )
    assert reflow(text) == text


def test_does_not_join_list_items():
    text = "主要结论如下:\n1. 第一点是关于成本的;\n2. 第二点关于效率;"
    assert reflow(text) == text


def test_does_not_join_a_spaced_rule_or_an_unnumbered_heading():
    # "─ ─" is this export's page break, and "5 结语" is a heading with no
    # punctuation. Both used to be treated as prose.
    assert reflow("第一期仅出现了5 种类型,而第二期和\n─ ─\n第三期则持续增加。").splitlines()[1] == "─ ─"
    assert reflow("这一段的结论已经在上面写完了,内容足够长。\n5 结语\n本文首先介绍了系统概况。").splitlines()[1] == "5 结语"


def test_does_not_join_a_page_number_or_a_rule_to_prose():
    assert reflow("123\n这是正文的第一行,内容还算比较长,应该被重新连接。") == (
        "123\n这是正文的第一行,内容还算比较长,应该被重新连接。"
    )
    assert reflow("------\n正文内容足够长的一行,不应该与上面的分隔线连接。").startswith(
        "------\n"
    )


def test_does_not_join_page_furniture_to_prose():
    text = (
        "水电科技·2024 第7卷 第5期\n"
        " Hydroelectric Science & Technology.2024,7(5)\n"
        "配电自动化终端和配电通信网络,实现业务系统的集成应用,简化业务流程。"
    )
    out = reflow(text)
    assert out.splitlines()[0].startswith("水电科技")
    assert "配电自动化终端" in out.splitlines()[-1]


def test_leaves_a_cell_per_line_table_alone():
    # Eight short lines in a row is a table, not a paragraph.
    text = (
        "实现层次\n特点\n防护方法\n文献\n"
        "实现成本\n主动防护\n硬件层\n由芯片硬件电路实现"
    )
    assert reflow(text) == text


def test_a_two_line_block_is_not_mistaken_for_a_table():
    # The table guard needs a block of several short lines; two long lines are
    # prose. A short line is still refused by `min_line_chars` (next test).
    text = (
        "第一行以逗号结尾,而这一行足够长了,\n"
        "第二行继续写完这句话,也一样足够长。"
    )
    assert "\n" not in reflow(text)


def test_refuses_to_join_a_short_line():
    # Below `min_line_chars` the break may be structural (a cell, a label, a
    # figure number), so it is left alone.
    text = "图注\n采用控制变量的方式研究倾斜射角对雾化效果的影响,内容足够长。"
    assert reflow(text) == text


def test_is_idempotent():
    text = "这是一段被打断的中文文本,每行都在句子中间\n断开。\n\n第二段也是这样,\n它也需要连接。"
    once = reflow(text)
    assert reflow(once) == once


def test_noop_without_line_breaks_and_on_empty_input():
    assert reflow("没有任何换行的一行文本。") == "没有任何换行的一行文本。"
    assert reflow("") == ""
    assert reflow(None) is None


def test_can_be_disabled_from_config():
    cfg = yaml.safe_load(open("preprocess_translations.yaml", encoding="utf-8"))
    cfg["normalization"]["reflow"]["enabled"] = False
    text = "这是一段被打断的中文文本,每行都在句子中间\n断开。"
    assert pp.reflow_line_breaks(text, cfg) == text


def test_canonicalize_row_reflows_both_fields():
    row = {
        "id": "7:1",
        "en": "这是一段被打断的中文文本,每行都在句子中间\n断开,所以需要重新连接起来。",
        "fa": "این یک متن فارسی است که در میانهٔ جمله\nشکسته شده و باید دوباره متصل شود.",
        "domain": "Energy Engineering",
    }
    out = pp.canonicalize_row(row, CFG)
    assert "\n" not in out["en"]
    assert "\n" not in out["fa"]
    assert "断开" in out["en"]


def test_keeps_the_whitespace_edges_next_to_a_literal():
    # normalize_text leaves the gaps beside a math span or URL unsqueezed, so a
    # gap can start with a newline. Absorbing that newline into the first line
    # moves text next to the literal and changes which `$...$` pair the math
    # pass sees.
    text = "\n第一条内容足够长,可以在中间被打断,\n第二条内容同样足够长。\n"
    out = reflow(text)
    assert out.startswith("\n")
    assert out.endswith("\n")


def test_norm_bars_are_not_table_markup():
    # `||x||` is math. Once the reflow puts several norms on one line, an
    # unguarded share rule reads them as table cells and drops the row.
    row = {
        "id": "4:2",
        "en": (
            "任何将消耗降到最低必然满足方程:||x+y||<||x||+||y||,"
            "而范数||·||:X→R 把三种情形分开讨论,内容足够长。"
        ),
        "fa": "هر کاهش مصرف لزوماً در معادلهٔ نرم صدق می‌کند و این متن به‌اندازهٔ کافی طولانی است.",
        "domain": "Mathematics",
    }
    out = pp.canonicalize_row(row, CFG)
    assert pp.reject_artifacts(out, CFG) is None
    table = {
        "id": "4:3",
        "en": "实现层次 | 特点 | 防护方法\n硬件层 | 主动防护 | 由芯片实现\n软件层 | 被动防护 | 由程序实现",
        "fa": "لایهٔ سخت‌افزاری و لایهٔ نرم‌افزاری هر دو در این جدول توضیح داده شده‌اند.",
        "domain": "Computer Science",
    }
    assert pp.reject_artifacts(pp.canonicalize_row(table, CFG), CFG) == "table_like"


def test_reflow_never_touches_a_math_span():
    # Reflow runs per prose gap. A literal is copied byte-for-byte, because a
    # changed span makes `math_metadata` reject the row.
    tex = "\\begin{equation}\nx = \\frac{a}{b}\n\\end{equation}"
    row = {
        "id": "8:2",
        "en": f"计算过程如下,其中每个变量都已在上一节定义,\n所以这里只写出结果。{tex}\n最后是结论部分,内容也在段落中间被换行打断。",
        "fa": f"محاسبه به این صورت است و هر متغیر در بخش قبل تعریف شده,\nپس فقط نتیجه نوشته می‌شود. {tex} در پایان نتیجه‌گیری آمده است.",
        "domain": "Physics",
    }
    out = pp.canonicalize_row(row, CFG)
    assert tex in out["en"]
    assert tex in out["fa"]
    assert not out.get("_math_normalization_changed")
    assert "最后是结论部分" in out["en"]

