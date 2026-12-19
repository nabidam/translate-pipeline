"""Tests for the pluggable extraction backends and the markdown-aware chunker.

Only the `plain` backend is exercised end-to-end here (it needs nothing beyond
pymupdf). `pymupdf4llm`/`docling` are import-gated: docling in particular is
heavy and is validated on the production host, never by this suite.
"""

import os
import sys

import pymupdf
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import extractors
from extractors import extract, unwrap_sci_tags, ExtractResult
from translate_text import split_markdown_into_chunks, split_into_chunks


@pytest.fixture
def tiny_pdf(tmp_path):
    path = tmp_path / "tiny.pdf"
    doc = pymupdf.open()
    for text in ("First page prose about physics.", "Second page prose about units."):
        page = doc.new_page()
        page.insert_text((72, 72), text)
    doc.save(path)
    doc.close()
    return str(path)


def test_plain_backend_reads_text_and_pages(tiny_pdf):
    res = extract(tiny_pdf, "plain")
    assert isinstance(res, ExtractResult)
    assert res.page_count == 2
    assert res.is_markdown is False
    assert "physics" in res.text and "units" in res.text


def test_default_backend_is_plain(tiny_pdf):
    assert extract(tiny_pdf).is_markdown is False


def test_unknown_backend_raises(tiny_pdf):
    with pytest.raises(ValueError, match="Unknown source.extractor"):
        extract(tiny_pdf, "nope")


def test_unwrap_sci_tags_strips_super_sub_underline():
    src = "1 Bq = 1 s<sup>-1</sup> and x<sub>i</sub> with <u>note</u>"
    assert unwrap_sci_tags(src) == "1 Bq = 1 s-1 and xi with note"


def test_unwrap_sci_tags_keeps_inner_text():
    assert unwrap_sci_tags("a<sup>2</sup>+b<sub>0</sub>") == "a2+b0"


def test_unwrap_sci_tags_strips_highlight_markup():
    """pymupdf4llm wraps text it reads as highlighted in <mark>, and struck text
    in ~~. Three such tags in a chunk trip the gate's markup_like rule, which
    was measured discarding real prose (a theorem statement in Strogatz) across
    10,678 chunks of the production books corpus."""
    src = "**<mark>Theorem</mark>** <mark>6.8.1</mark>: <mark>closed</mark> curve"
    assert unwrap_sci_tags(src) == "**Theorem** 6.8.1: closed curve"


def test_unwrap_sci_tags_strips_strikethrough_runs():
    src = "~~If~~ ~~a~~ ~~closed~~ curve C surrounds n fixed points"
    assert unwrap_sci_tags(src) == "If a closed curve C surrounds n fixed points"


def test_unwrap_sci_tags_leaves_other_markup_alone():
    """Only the artifact tags are unwrapped. Genuine markup must still reach the
    gate so markup_like keeps its purpose."""
    src = "<div class='x'>body</div> and <span>more</span>"
    assert unwrap_sci_tags(src) == src


def test_unwrap_sci_tags_keeps_tilde_operators():
    """A tilde is a real character in prose and maths (~n, approx). Only the
    doubled strikethrough marker is removed."""
    src = "values ~5 and ~10 differ by ~=5"
    assert unwrap_sci_tags(src) == src


def test_markdown_chunker_packs_small_blocks():
    # 20 tiny markdown blocks: naive splitter -> 20 chunks; packer -> few.
    md = "\n\n".join(f"# Heading {i}\n\nSome prose paragraph number {i}." for i in range(20))
    packed = split_markdown_into_chunks(md, 4000)
    naive = split_into_chunks(md, 4000)
    assert len(packed) < len(naive)
    assert all(len(c) <= 4000 for c in packed)


def test_markdown_chunker_respects_max_chars_and_splits_oversized():
    big = "word " * 2000  # ~10k chars, single block
    chunks = split_markdown_into_chunks(big, 4000)
    assert chunks and all(len(c) <= 4000 for c in chunks)


def test_markdown_chunker_empty():
    assert split_markdown_into_chunks("", 4000) == []


def test_backends_registry_has_three():
    assert set(extractors._BACKENDS) == {"plain", "pymupdf4llm", "docling"}


def test_block_gate_isolates_junk_block_without_tainting_neighbours():
    # Middle block is "junk". Isolate-not-drop: the junk is emitted as its OWN
    # chunk (the approver rejects it later) and is never merged with good prose.
    md = "Good prose one.\n\nJUNKJUNK\n\nGood prose two."
    gate = lambda t: "junk" if "JUNK" in t else None  # noqa: E731
    chunks = split_markdown_into_chunks(md, 4000, block_gate=gate)
    junk = [c for c in chunks if "JUNK" in c]
    good = [c for c in chunks if "JUNK" not in c]
    assert junk == ["JUNKJUNK"]  # isolated, not dropped, not merged
    joined_good = " ".join(good)
    assert "Good prose one." in joined_good and "Good prose two." in joined_good


def test_block_gate_flushes_before_a_merge_would_fail_the_gate():
    # Each block passes alone, but merging two makes the chunk "too long" per the
    # gate -> packer must flush so no emitted chunk is gate-rejected.
    md = "aaaa\n\nbbbb\n\ncccc"
    gate = lambda t: "too_long" if len(t.replace("\n", "")) > 4 else None  # noqa: E731
    chunks = split_markdown_into_chunks(md, 4000, block_gate=gate)
    assert chunks == ["aaaa", "bbbb", "cccc"]
    assert all(gate(c) is None for c in chunks)


def test_no_block_gate_still_packs():
    md = "\n\n".join(f"Para {i}." for i in range(10))
    chunks = split_markdown_into_chunks(md, 4000)
    assert len(chunks) == 1  # all packed, no gate


def test_table_cells_are_recovered_not_dropped_wholesale():
    # A standards-style table: a numeric Item-No cell, a Symbol cell, and a real
    # Definition cell. The gate here rejects digit-dominated / very short cells;
    # the Definition prose must survive rather than the whole table being dropped.
    md = (
        "| **Item No.** | **Symbol** | **Definition** |\n"
        "| --- | --- | --- |\n"
        "| 10-1.1 10-1.2 10-1.3 | Z | number of protons in an atomic nucleus |\n"
    )

    def gate(text):
        digits = sum(c.isdigit() for c in text)
        if text.strip() and digits / max(len(text), 1) > 0.3:
            return "digit_dominated"
        if len(text.split()) < 2:
            return "too_short"
        return None

    chunks = split_markdown_into_chunks(md, 4000, block_gate=gate)
    def_chunks = [c for c in chunks if "number of protons in an atomic nucleus" in c]
    assert def_chunks, "definition cell must be recovered"
    # numeric Item-No cell is isolated (approver rejects it), never merged into
    # the definition chunk.
    assert all("10-1.1" not in c for c in def_chunks)


def test_table_separator_and_header_placeholders_ignored():
    from translate_text import _markdown_table_cells
    block = "| A | Col2 |\n| --- | --- |\n| real text | Col3 |"
    cells = _markdown_table_cells(block)
    assert "real text" in cells
    assert "Col2" not in cells and "Col3" not in cells  # placeholder headers
    assert "---" not in " ".join(cells)  # separator row skipped
