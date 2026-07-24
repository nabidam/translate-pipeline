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
