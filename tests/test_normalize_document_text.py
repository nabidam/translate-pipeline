"""Ingestion normalization (roadmap phase 1).

The export cleaner used to be the only place the hard-wrapped PDF text was
reflowed, which meant the chunker, the source gate and the translator all saw
line-wrapped text. `normalize_document_text` moves the same normalization to
ingestion. These tests pin the three promises the phase makes:

1. a heading, list item, caption, table block or page number keeps its break;
2. every TeX span and URL survives byte-identically;
3. running it twice changes nothing, so `canonicalize_row`'s reflow at export
   cannot alter ingestion output again.
"""

import json
import os
import random
import sys
import types

import pytest
import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pdf_ingester
import preprocess_translations as pp
from extractors import ExtractResult
from models import Base
from pdf_ingester import PdfIngesterWorker
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

CFG = yaml.safe_load(open("preprocess_translations.yaml", encoding="utf-8"))

WRAPPED_ZH = (
    "这是一段被PDF硬换行打断的中文文本,每行都在句子中间\n"
    "断开,所以需要重新连接起来。第二句话也一样,\n"
    "它也在中间被打断。"
)
NORMALIZED_ZH = (
    "这是一段被PDF硬换行打断的中文文本,每行都在句子中间"
    "断开,所以需要重新连接起来。第二句话也一样,"
    "它也在中间被打断。"
)


def normalize(text, cfg=None, **kwargs):
    return pp.normalize_document_text(text, cfg or CFG, **kwargs)


def test_joins_hard_wrapping_before_chunking():
    assert normalize(WRAPPED_ZH).text == NORMALIZED_ZH


def test_double_normalization_is_a_no_op():
    once = normalize(WRAPPED_ZH)
    assert normalize(once.text).text == once.text


def test_fixpoint_survives_a_literal_created_by_width_folding():
    # The real document that broke idempotency: a table-like block keeps its
    # line breaks because most lines are short, and it contains a URL written
    # with a full-width colon. Folding the colon makes the URL a literal, which
    # splits the block; the prose prefix is then no longer table-like and gets
    # joined. One pass is not a fixpoint, so the normalizer has to run to one.
    prose = [
        "是在中国国家高新技术研究和发展项目“十一五”",
        "和“十二五”863 计划及“十三五”国家重点研发",
        "计划的支持下，经十余年努力研发而生成的多种",
        "高级陆表特征参数的卫星数据产品。作为首套具",
        "有中国自主知识产权的全球陆表卫星产品，研发",
    ]
    url_line = "局的AVHRR 长期数据记录（LTDR） （https：//ltdr."
    short = ["12.5", "3.2", "1.1", "4.7", "8.9", "2.3"]
    text = "\n".join(prose + [url_line] + short)

    once = normalize(text).text
    assert once == normalize(once).text
    assert "计划的支持下,经十余年努力研发而生成的多种高级陆表特征参数" in once
    # The table-like tail keeps its cell-per-line shape.
    assert "\n12.5\n3.2\n1.1\n4.7\n8.9\n2.3" in once
    assert "https://ltdr." in once


def test_structural_breaks_are_preserved():
    text = (
        "正文第一段足够长,应该被连接成一行\n"
        "继续写完这个句子。\n"
        "\n"
        "## 2 方法\n"
        "\n"
        "• 第一条列表项\n"
        "\n"
        "图3 实验结果对比\n"
        "\n"
        "| 列一 | 列二 |\n"
        "| a | b |\n"
        "| c | d |\n"
        "\n"
        "———\n"
        "\n"
        "第 12 页\n"
    )
    out = normalize(text).text
    assert "正文第一段足够长,应该被连接成一行继续写完这个句子。" in out
    lines = out.splitlines()
    assert "## 2 方法" in lines
    assert "• 第一条列表项" in lines
    assert "图3 实验结果对比" in lines
    assert "| 列一 | 列二 |" in lines
    # A rule line and a printed page number are page furniture: the export
    # classifier removes them at ingestion too (roadmap phase 1, extended scope).
    assert "———" not in lines
    assert "第 12 页" not in lines


def test_table_block_with_one_cell_per_line_is_not_joined():
    text = (
        "Name | Value\n"
        "alpha | 1\n"
        "beta | 2\n"
        "gamma | 3\n"
        "delta | 4\n"
    )
    # `normalize_text` trims the outer whitespace of every page; the lines and
    # their breaks are what the table test is about.
    assert normalize(text).text == text.rstrip("\n")


def test_math_and_urls_are_byte_identical():
    text = (
        "The energy relation\n"
        "$E = mc^2$ holds for every\n"
        "particle, see https://example.com/a?b=c&d=e for details.\n"
        "A displayed equation stays alone:\n"
        "$$\n"
        "\\int_0^1 x^2 dx = \\tfrac{1}{3}\n"
        "$$\n"
    )
    out = normalize(text).text
    for literal in ("$E = mc^2$", "https://example.com/a?b=c&d=e", "\\int_0^1 x^2 dx = \\tfrac{1}{3}"):
        assert out.count(literal) == 1
    assert pp.MATH_SPAN_RE.findall(out) == pp.MATH_SPAN_RE.findall(text)


def test_page_boundaries_are_recomputed_and_never_joined():
    page_one = "第一页的第一行在句子中间被打断,\n断开,这里继续写完。"
    page_two = "第二页的第一行也在句子中间被打断,\n断开,这里继续写完。"
    raw = page_one + "\n\n" + page_two
    result = normalize(raw, page_starts=(0, len(page_one) + 2))

    expected = (
        "第一页的第一行在句子中间被打断,断开,这里继续写完。"
        "\n\n"
        "第二页的第一行也在句子中间被打断,断开,这里继续写完。"
    )
    assert result.text == expected
    assert result.page_starts == (
        0,
        len("第一页的第一行在句子中间被打断,断开,这里继续写完。") + 2,
    )
    assert result.metrics["pages"] == 2
    assert result.metrics["paragraphs_per_page"] == 1.0


def test_markdown_pages_are_not_mis_sliced():
    # pymupdf4llm joins pages with an empty string, so there is no boundary to
    # slice after normalization; the document is normalized whole and offsets
    # are dropped rather than left pointing at pre-normalization positions.
    result = normalize("# 标题\n正文\n", page_starts=(0, 4), page_joiner="")
    assert result.page_starts == ()
    assert result.metrics["pages"] is None


def test_export_cleaner_is_a_no_op_on_ingestion_output():
    # `canonicalize_row` keeps its reflow call (Phase 1 work item 4); double
    # reflow must not alter ingestion output or export rewrites it again.
    text = normalize(WRAPPED_ZH + "\n\n$E = mc^2$ 解释了质能关系。\n").text
    row = pp.canonicalize_row(
        {"id": "1:1", "en": text, "fa": "توضیح", "domain": "Physics"}, CFG
    )
    assert row["en"] == text


def test_long_normalized_paragraph_chunks_stop_at_sentence_end():
    # The splitter already prefers sentence boundaries in the Chinese path; the
    # measurement in the roadmap decides whether a cap cut still needs work.
    from translate_text import split_into_chunks

    text = normalize(("这是一个用于验证分块的完整句子。" * 400)).text
    pieces = split_into_chunks(text, max_chars=200, source_language="zh")
    assert len(pieces) > 1
    assert all(piece.endswith("。") for piece in pieces)


def test_metrics_record_the_compression():
    result = normalize(WRAPPED_ZH)
    metrics = result.metrics
    assert metrics["raw_chars"] == len(WRAPPED_ZH)
    assert metrics["normalized_chars"] == len(NORMALIZED_ZH)
    assert metrics["chars_removed"] == len(WRAPPED_ZH) - len(NORMALIZED_ZH)
    assert metrics["paragraphs"] == 1


def test_idempotent_on_one_hundred_documents():
    rng = random.Random(20261219)
    pieces = [
        "这是一段很长的中文句子,它被PDF的栏宽硬换行在句子中间打断。",
        "## 3 结果",
        "• 列表项一",
        "图7 误差随时间的变化",
        "$\\alpha + \\beta = \\gamma$",
        "https://example.org/paper/123",
        "| 样本 | 均值 |",
        "| A | 1.5 |",
        "———",
    ]
    docs = []
    for _ in range(100):
        lines = []
        for piece in rng.sample(pieces, k=rng.randint(1, len(pieces))):
            if piece.startswith(("##", "•", "图", "$", "http", "|", "—")):
                lines.append(piece)
                continue
            cut = max(1, len(piece) // 2)
            lines.append(piece[:cut])
            lines.append(piece[cut:])
        docs.append("\n".join(lines) + "\n")

    for doc in docs:
        once = normalize(doc)
        assert normalize(once.text).text == once.text


class FakeDB:
    def __init__(self):
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self._factory = sessionmaker(bind=self.engine, expire_on_commit=False)

    def get_session(self):
        return self._factory()


class InlineExecutor:
    def submit(self, fn, *args):
        return types.SimpleNamespace(result=lambda: fn(*args))

    def shutdown(self):
        pass


def _write_config(tmp_path):
    path = tmp_path / "preprocess.yaml"
    path.write_text(yaml.safe_dump(CFG), encoding="utf-8")
    return str(path)


def _make_worker(tmp_path, normalize_cfg):
    cfg = {
        "chunks_dir": str(tmp_path / "chunks"),
        "max_chars": 4000,
        "split_workers": 1,
        "source_language": "zh",
    }
    source_cfg = {
        "input_root": str(tmp_path / "pdfs"),
        "min_chars_per_page": 10,
        "domain_dirs": {"physics": "Physics"},
        "normalize": normalize_cfg,
    }
    os.makedirs(os.path.join(source_cfg["input_root"], "physics"), exist_ok=True)
    return PdfIngesterWorker(FakeDB(), cfg, source_cfg)


def _stub_extraction(monkeypatch, text, page_count=1):
    monkeypatch.setattr(
        pdf_ingester,
        "extract_document",
        lambda *a, **k: ExtractResult(
            text=text, page_count=page_count, is_markdown=False, page_starts=(0,)
        ),
    )


def _chunk_text(tmp_path, monkeypatch, normalize_cfg, text):
    _stub_extraction(monkeypatch, text)
    worker = _make_worker(tmp_path, normalize_cfg)
    pdf_path = tmp_path / "pdfs" / "physics" / "doc.pdf"
    pdf_path.write_bytes(b"not read by the stubbed extractor")
    worker._ingest_one("physics/doc.pdf", str(pdf_path), "Physics", InlineExecutor())
    cache = tmp_path / "chunks" / "doc_1.chunks.jsonl"
    return [chunk for chunk in json.loads(cache.read_text())["chunks"]]


def test_flag_off_by_default_keeps_wrapped_text(tmp_path, monkeypatch):
    # The default worker config has no `normalize` key at all.
    _stub_extraction(monkeypatch, WRAPPED_ZH)
    worker = _make_worker(tmp_path, {})
    assert worker.normalize_enabled is False
    pdf_path = tmp_path / "pdfs" / "physics" / "doc.pdf"
    pdf_path.write_bytes(b"x")
    worker._ingest_one("physics/doc.pdf", str(pdf_path), "Physics", InlineExecutor())
    chunks = json.loads((tmp_path / "chunks" / "doc_1.chunks.jsonl").read_text())["chunks"]
    assert "\n" in chunks[0]


def test_flag_on_normalizes_before_chunking_and_logs_metrics(tmp_path, monkeypatch):
    log = tmp_path / "normalize.jsonl"
    chunks = _chunk_text(
        tmp_path,
        monkeypatch,
        {"enabled": True, "config": _write_config(tmp_path), "metrics_log": str(log)},
        WRAPPED_ZH,
    )
    assert chunks == [NORMALIZED_ZH]

    record = json.loads(log.read_text().splitlines()[-1])
    assert record["rel_path"] == "physics/doc.pdf"
    assert record["chunks"] == 1
    assert record["chunks_at_cap"] == 0
    assert record["normalized_chars"] == len(NORMALIZED_ZH)
    assert record["raw_chars"] == len(WRAPPED_ZH)
    assert record["ocr_used"] is False


def test_enabled_without_a_config_fails_loudly(tmp_path):
    source_cfg = {
        "input_root": str(tmp_path / "pdfs"),
        "min_chars_per_page": 10,
        "domain_dirs": {"physics": "Physics"},
        "normalize": {"enabled": True, "config": str(tmp_path / "missing.yaml")},
    }
    cfg = {"chunks_dir": str(tmp_path / "chunks"), "max_chars": 4000, "split_workers": 1}
    with pytest.raises(ValueError, match="source.normalize.enabled"):
        PdfIngesterWorker(FakeDB(), cfg, source_cfg)
