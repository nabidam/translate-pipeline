"""Ingestion drops page furniture, and only page furniture.

Extending phase 1 (roadmap `ROADMAP_ZH_PAPERS_QUALITY_2026-12-19.md`): the
normalizer used to join and measure only, so running heads, printed page numbers
and author/affiliation lines reached the chunker and the gate — the export
cleaner used to remove them, and nothing does now. Ingestion removes them with
that same classifier, `furniture_line_kind`, so ingestion and export agree.

The rule is deliberately narrow. What these tests pin:

1. furniture is gone: running heads, numeric and Chinese page footers, rules,
   author/affiliation/masthead lines;
2. content is not: headings, captions, tables, reference entries, prose, short
   numbers inside a table;
3. a furniture line that carries a TeX span or a URL is kept, because literals
   must survive byte-identically;
4. `filters.furniture_dominated.enabled: false` keeps everything;
5. the result is still a fixpoint, including the second-layer edge case where
   removing a page number promotes a table cell to the unit edge.
"""

import copy
import os
import sys

import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import preprocess_translations as pp

CFG = yaml.safe_load(open("preprocess_translations.yaml", encoding="utf-8"))

HEADER = "机械工程学报 第 58 卷第 3 期"

BODY_ONE = "第一段正文说明研究背景,\n并给出本文要解决的问题。"
BODY_TWO = "第二页的正文继续讨论方法,\n并报告主要结果。"
BODY_THREE = "第三页总结全文,\n并提出后续工作。"


def build(*bodies, header=HEADER):
    """A plain-text document the way the extractor produces it.

    Pages are joined by a blank line, each page starts with the running head and
    ends with its printed page number.
    """
    pages = [
        f"{header}\n\n{body}\n\n第 {index} 页"
        for index, body in enumerate(bodies, start=1)
    ]
    raw = "\n\n".join(pages) + "\n"
    starts, cursor = [], 0
    for page in pages:
        starts.append(cursor)
        cursor += len(page) + 2
    return raw, tuple(starts)


def normalize_pages(*bodies, header=HEADER, cfg=None):
    raw, starts = build(*bodies, header=header)
    return pp.normalize_document_text(raw, cfg or CFG, page_starts=starts)


def test_running_head_and_page_footer_are_removed_from_every_page():
    result = normalize_pages(BODY_ONE, BODY_TWO, BODY_THREE)

    assert HEADER not in result.text
    assert "第 1 页" not in result.text
    assert "第 3 页" not in result.text
    assert "并给出本文要解决的问题。" in result.text
    assert "并报告主要结果。" in result.text
    assert "并提出后续工作。" in result.text
    assert result.metrics["furniture_kinds"] == {"page": 3, "repeated": 3}
    assert result.metrics["furniture_lines_removed"] == 6


def test_content_lines_near_the_edges_survive():
    # A bare number *is* a page footer, but only at the unit edge; the same
    # number inside a table is a cell value and must stay.
    body = "| 样本 | 均值 |\n| A | 1.5 |\n| B | 2.5 |"
    result = normalize_pages(body)
    assert "| A | 1.5 |" in result.text
    assert "| B | 2.5 |" in result.text
    assert "第 1 页" not in result.text


def test_headings_captions_tables_and_references_are_not_furniture():
    # `## 结果与分析` repeats across both pages, so it is in the repeated-line
    # candidate set; the classifier still refuses to treat a heading as a running
    # head, whether it is markdown (`##`) or a numbered section title.
    body = (
        "## 结果与分析\n\n"
        "图7 误差随时间的变化\n\n"
        "| 列一 | 列二 |\n| a | b |\n\n"
        "[1] 张三. 机械工程学报, 2020, 56(3): 1-10.\n"
        "[2] 李四. 力学学报, 2021, 53(2): 21-30."
    )
    result = normalize_pages(body, body)
    for line in ("## 结果与分析", "图7 误差随时间的变化", "| 列一 | 列二 |", "[1] 张三."):
        assert line in result.text


def test_author_affiliation_and_rule_lines_are_removed():
    body = (
        "作者简介: 张三, 教授\n"
        "（1. 清华大学 机械工程系,北京 100084）\n"
        "\n"
        "———\n"
        "\n" + BODY_ONE
    )
    result = normalize_pages(body)
    assert "作者简介" not in result.text
    assert "清华大学" not in result.text
    assert "———" not in result.text
    assert "并给出本文要解决的问题。" in result.text


def test_a_furniture_line_with_a_literal_is_kept():
    # The running head carries the DOI, so removing it would delete a URL.
    header = HEADER + " https://doi.org/10.3901/JME.2022.03.001"
    result = normalize_pages(BODY_ONE, BODY_TWO, header=header)
    assert result.text.count("https://doi.org/10.3901/JME.2022.03.001") == 2
    assert "第 2 页" not in result.text


def test_tex_spans_survive_furniture_removal():
    body = "The relation $E = mc^2$ holds,\nand the fit gives $\\chi^2 = 1.2$."
    raw, _ = build(body, body)
    before = pp.MATH_SPAN_RE.findall(raw)
    result = normalize_pages(body, body)
    assert pp.MATH_SPAN_RE.findall(result.text) == before


def test_a_corrupt_math_page_keeps_its_literals():
    # A glyph-mangled page can carry so many `$` that removing a line re-pairs
    # the delimiters. The drop is verified against the literal multiset and
    # reverted when it is not the same afterwards, so the contract here is the
    # invariant, not the drop decision.
    for body in (
        "$$\na+b\n\\int_0^1\n12\n$$",
        "$\n12\n$a$b$c$d$e\n$f$g$h$",
        "作者简介: 张三\n$\nx=1\n$",
    ):
        raw, _ = build(body)
        result = normalize_pages(body)
        assert sorted(pp.MATH_SPAN_RE.findall(result.text)) == sorted(
            pp.MATH_SPAN_RE.findall(raw)
        )


def test_disabling_the_furniture_filter_keeps_everything():
    cfg = copy.deepcopy(CFG)
    cfg["filters"]["furniture_dominated"]["enabled"] = False
    result = normalize_pages(BODY_ONE, BODY_TWO, cfg=cfg)
    assert HEADER in result.text
    assert "第 1 页" in result.text
    assert result.metrics["furniture_lines_removed"] == 0


def test_removing_a_page_number_promotes_the_edge_without_breaking_the_fixpoint():
    # The page is a table whose first cell is a bare number, followed by prose.
    # Removing the printed page number makes that cell the unit edge, which is
    # where a bare number *is* furniture, so the drop has to be iterated with
    # reflow rather than applied once.
    body = "1.5 | 3 | 8\n| A | 2.5 | 6 |\n| B | 7.1 | 9 |\n\n上述数据说明误差较小,可以接受。"
    once = normalize_pages(body)
    assert once.text == pp.normalize_document_text(once.text, CFG).text
    assert once.text.count("\n\n") >= 1


def test_page_offsets_follow_the_removed_furniture():
    result = normalize_pages(BODY_ONE, BODY_TWO)
    starts = result.page_starts
    assert len(starts) == 2
    assert starts[0] == 0
    # The body is reflowed, but it is still page one's content from character 0.
    assert result.text.startswith(BODY_ONE.replace("\n", ""))
    assert result.text[starts[1] - 2 : starts[1]] == "\n\n"
    assert result.text[starts[1] :].startswith(BODY_TWO.replace("\n", ""))


def test_markdown_document_also_loses_its_furniture():
    text = f"{HEADER}\n\n# 标题\n\n正文内容足够长,可以成为一段。\n\n第 7 页\n"
    result = pp.normalize_document_text(text, CFG, page_joiner="")
    assert HEADER not in result.text
    assert "第 7 页" not in result.text
    assert "# 标题" in result.text
    assert result.page_starts == ()


def test_classifier_caps_first_on_a_line_the_length_of_a_book(monkeypatch):
    r"""A single OCR line can hold a whole book (zh_books 0028: 1,043,923 chars).

    `furniture_line_kind` used to run `FURNITURE_CONTACT_RE.search(text)` before
    the `len(text) <= 100` check. The pattern starts with `[\w.+-]+`, and `\w`
    is Unicode, so on a Han line with no `@` the greedy run walks to the end and
    backtracks one character at a time — quadratic, minutes for one line. Each
    branch must test the cheap length cap first: a line over the cap is rejected
    either way, so no pattern needs to see it.
    """
    seen: list[tuple[str, int]] = []

    class Recorder:
        def __init__(self, name):
            self.name = name

        def search(self, text):
            seen.append((self.name, len(text)))
            return None

        def match(self, text):
            seen.append((self.name, len(text)))
            return None

    for name in (
        "FURNITURE_CONTACT_RE",
        "FURNITURE_POSTAL_RE",
        "FURNITURE_AFFILIATION_RE",
        "FURNITURE_METADATA_RE",
    ):
        monkeypatch.setattr(pp, name, Recorder(name))

    line = "水" * 200_000
    assert pp.furniture_line_kind(line) is None
    # 200k Han chars under the old order cost minutes; under the new one no
    # capped pattern is consulted at all.
    assert seen == []
