"""Tests for the optional OCR fallback (source.ocr) at ingestion.

OCR only changes what happens at the no_text_layer quarantine point: a
scanned PDF may be recovered through the dots.ocr service instead of being
quarantined. Everything downstream (cyrillic gate, splitting, chunk shape,
DB rows) is unchanged, and with OCR disabled the legacy quarantine path is
byte-identical to before.
"""

import json
import os
import sys
import types

import httpx
import pytest
import pymupdf
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pdf_ingester
from extractors import ExtractResult
from models import Base, Chunk, Document, DocumentStatus
from ocr_client import OcrError, ocr_pdf
from pdf_ingester import PdfIngesterWorker

EMPTY_SCAN_TEXT = ""
RU_OCR_TEXT = (
    "Настоящая работа посвящена исследованию математического моделирования "
    "нелинейных динамических систем с распределенными параметрами во времени."
)
EN_OCR_TEXT = (
    "This work is devoted to the study of mathematical modeling of nonlinear "
    "distributed parameter dynamic systems in engineering practice."
)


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


def make_worker(tmp_path, source_over=None, cfg_over=None):
    db = FakeDB()
    cfg = {"chunks_dir": str(tmp_path / "chunks"), "max_chars": 4000, "split_workers": 1}
    if cfg_over:
        cfg.update(cfg_over)
    source_cfg = {
        "input_root": str(tmp_path / "pdfs"),
        "min_chars_per_page": 10,
        "domain_dirs": {"physics": "Physics"},
    }
    source_cfg.update(source_over or {})
    os.makedirs(os.path.join(source_cfg["input_root"], "physics"), exist_ok=True)
    return PdfIngesterWorker(db, cfg, source_cfg), db, source_cfg


def write_pdf(source_cfg, name, body="hello world"):
    path = os.path.join(source_cfg["input_root"], "physics", name)
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), body)
    doc.save(path)
    doc.close()
    return path


def stub_scan(monkeypatch, page_count=10, is_markdown=False):
    """Primary extraction yields no usable text layer (a scan)."""
    calls = []

    def fake(path, backend="plain", options=None):
        calls.append(backend)
        return ExtractResult(text=EMPTY_SCAN_TEXT, page_count=page_count, is_markdown=is_markdown)

    monkeypatch.setattr(pdf_ingester, "extract_document", fake)
    return calls


def stub_ocr(monkeypatch, text=None, error=None, page_count=10):
    calls = []

    def fake(path, base_url=None, timeout_seconds=600.0, **_kw):
        calls.append(base_url)
        if error is not None:
            raise error
        return text, page_count

    monkeypatch.setattr(pdf_ingester, "ocr_pdf", fake)
    return calls


def ocr_cfg(**over):
    cfg = {"enabled": True, "base_url": "http://127.0.0.1:50005"}
    cfg.update(over)
    return cfg


def test_ocr_disabled_by_default_quarantines_scan(tmp_path, monkeypatch):
    w, db, source_cfg = make_worker(tmp_path)
    write_pdf(source_cfg, "scan.pdf")
    stub_scan(monkeypatch)
    ocr_calls = stub_ocr(monkeypatch)

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    assert ocr_calls == []
    with db.get_session() as s:
        doc = s.query(Document).one()
        assert doc.status == DocumentStatus.QUARANTINED
        assert doc.quarantine_reason.startswith("no_text_layer (0 chars over 10 pages)")
        assert s.query(Chunk).count() == 0


def test_ocr_explicitly_disabled_never_calls_service(tmp_path, monkeypatch):
    w, db, source_cfg = make_worker(
        tmp_path, {"ocr": {"enabled": False, "base_url": "http://127.0.0.1:50005"}}
    )
    write_pdf(source_cfg, "scan.pdf")
    stub_scan(monkeypatch)
    ocr_calls = stub_ocr(monkeypatch)

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    assert ocr_calls == []
    with db.get_session() as s:
        assert s.query(Document).one().status == DocumentStatus.QUARANTINED


def test_ocr_recovers_scanned_document(tmp_path, monkeypatch):
    w, db, source_cfg = make_worker(tmp_path, {"ocr": ocr_cfg()})
    write_pdf(source_cfg, "scan.pdf")
    stub_scan(monkeypatch)
    ocr_calls = stub_ocr(monkeypatch, text=RU_OCR_TEXT)

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    assert ocr_calls == ["http://127.0.0.1:50005"]
    with db.get_session() as s:
        doc = s.query(Document).one()
        assert doc.status == DocumentStatus.ACTIVE
        assert doc.page_count == 10
        chunks = s.query(Chunk).filter_by(document_id=doc.id).count()
        assert chunks > 0


def test_ocr_text_becomes_chunk_source(tmp_path, monkeypatch):
    """The chunk cache holds the OCR text, not the empty embedded layer."""
    w, db, source_cfg = make_worker(tmp_path, {"ocr": ocr_cfg()})
    write_pdf(source_cfg, "scan.pdf")
    stub_scan(monkeypatch)
    stub_ocr(monkeypatch, text=RU_OCR_TEXT)

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    with db.get_session() as s:
        doc = s.query(Document).one()
    from chunk_cache import cache_path

    cached = json.loads(open(cache_path(str(tmp_path / "chunks"), doc.id)).read())
    assert "".join(cached["chunks"]) and RU_OCR_TEXT[:20] in "".join(cached["chunks"])


def test_ocr_failure_quarantines_with_ocr_failed(tmp_path, monkeypatch):
    w, db, source_cfg = make_worker(tmp_path, {"ocr": ocr_cfg()})
    write_pdf(source_cfg, "scan.pdf")
    stub_scan(monkeypatch)
    stub_ocr(monkeypatch, error=OcrError("stream ended without done line (3 of 400 pages)"))

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    with db.get_session() as s:
        doc = s.query(Document).one()
        assert doc.status == DocumentStatus.QUARANTINED
        assert doc.quarantine_reason.startswith("no_text_layer (0 chars over 10 pages)")
        assert "ocr_failed" in doc.quarantine_reason
        assert s.query(Chunk).count() == 0


def test_ocr_low_text_is_quarantined(tmp_path, monkeypatch):
    """OCR that yields less than min_chars_per_page per page keeps the legacy
    quarantine (with an ocr_low_text note), never ingests junk."""
    w, db, source_cfg = make_worker(tmp_path, {"ocr": ocr_cfg()})
    write_pdf(source_cfg, "scan.pdf")
    stub_scan(monkeypatch)
    # 10 pages * min_chars_per_page(10) = 100; this is under it.
    stub_ocr(monkeypatch, text="несколько слов")

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    with db.get_session() as s:
        doc = s.query(Document).one()
        assert doc.status == DocumentStatus.QUARANTINED
        assert "ocr_low_text" in doc.quarantine_reason
        assert s.query(Chunk).count() == 0


def test_zero_page_pdf_never_sends_to_ocr(tmp_path, monkeypatch):
    w, db, source_cfg = make_worker(tmp_path, {"ocr": ocr_cfg()})
    write_pdf(source_cfg, "empty.pdf")
    stub_scan(monkeypatch, page_count=0)
    ocr_calls = stub_ocr(monkeypatch, text=RU_OCR_TEXT)

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    assert ocr_calls == []
    with db.get_session() as s:
        doc = s.query(Document).one()
        assert doc.status == DocumentStatus.QUARANTINED
        assert doc.quarantine_reason.startswith("no_text_layer")


def test_clean_document_never_touches_ocr(tmp_path, monkeypatch):
    """Born-digital PDFs above the threshold are unaffected by OCR config."""
    w, db, source_cfg = make_worker(tmp_path, {"ocr": ocr_cfg()})
    write_pdf(source_cfg, "clean.pdf")
    prose = "This part of IEC 60050 gives the general terms used in electrotechnology. " * 10
    monkeypatch.setattr(
        pdf_ingester,
        "extract_document",
        lambda path, backend="plain", options=None: ExtractResult(
            text=prose, page_count=10, is_markdown=False
        ),
    )
    ocr_calls = stub_ocr(monkeypatch, text=RU_OCR_TEXT)

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    assert ocr_calls == []
    with db.get_session() as s:
        assert s.query(Document).one().status == DocumentStatus.ACTIVE


def test_ocr_text_uses_plain_split_with_markdown_backend(tmp_path, monkeypatch):
    """Books runs extractor=pymupdf4llm (markdown). OCR text is plain text and
    must take the plain (pysbd) split path, never the markdown packer."""
    w, db, source_cfg = make_worker(
        tmp_path,
        {"extractor": "pymupdf4llm", "ocr": ocr_cfg()},
    )
    write_pdf(source_cfg, "scan.pdf")
    stub_scan(monkeypatch, is_markdown=True)
    stub_ocr(monkeypatch, text=RU_OCR_TEXT)

    def boom(*_a, **_k):
        raise AssertionError("markdown packer must not run on OCR text")

    monkeypatch.setattr(pdf_ingester, "split_markdown_into_chunks", boom)

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    with db.get_session() as s:
        assert s.query(Document).one().status == DocumentStatus.ACTIVE


def test_ocr_russian_text_passes_cyrillic_gate(tmp_path, monkeypatch):
    w, db, source_cfg = make_worker(
        tmp_path,
        {"min_doc_cyrillic_ratio": 0.15, "ocr": ocr_cfg()},
        cfg_over={"source_language": "ru"},
    )
    write_pdf(source_cfg, "scan_ru.pdf")
    stub_scan(monkeypatch)
    stub_ocr(monkeypatch, text=RU_OCR_TEXT)

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    with db.get_session() as s:
        assert s.query(Document).one().status == DocumentStatus.ACTIVE


def test_ocr_english_text_quarantined_in_ru_pipeline(tmp_path, monkeypatch):
    """The cyrillic gate applies to OCR text like any other extracted text."""
    w, db, source_cfg = make_worker(
        tmp_path,
        {"min_doc_cyrillic_ratio": 0.15, "ocr": ocr_cfg()},
        cfg_over={"source_language": "ru"},
    )
    write_pdf(source_cfg, "scan_en.pdf")
    stub_scan(monkeypatch)
    stub_ocr(monkeypatch, text=EN_OCR_TEXT)

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    with db.get_session() as s:
        doc = s.query(Document).one()
        assert doc.status == DocumentStatus.QUARANTINED
        assert "foreign_language_document" in doc.quarantine_reason


def test_ocr_enabled_without_base_url_fails_startup(tmp_path):
    with pytest.raises(ValueError, match="base_url"):
        make_worker(tmp_path, {"ocr": {"enabled": True}})


# ---------------------------------------------------------------------------
# ocr_client: NDJSON stream parsing against a mock transport
# ---------------------------------------------------------------------------


def _ndjson(*lines):
    return "\n".join(json.dumps(line, ensure_ascii=False) for line in lines).encode()


def _mock_transport(body: bytes, status: int = 200):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["request"] = request
        return httpx.Response(status, content=body)

    return httpx.MockTransport(handler), seen


def _write_pdf(path):
    doc = pymupdf.open()
    doc.new_page()
    doc.save(str(path))
    doc.close()


def test_ocr_pdf_assembles_pages_in_reading_order(tmp_path):
    body = _ndjson(
        {"type": "meta", "filename": "b.pdf", "total_pages": 2},
        {
            "type": "page",
            "page_number": 1,
            "source_width": 100,
            "source_height": 100,
            "ocr_result": [
                {"bbox": [10, 50, 50, 60], "category": "Text", "text": "left-below"},
                {"bbox": [10, 10, 50, 20], "category": "Title", "text": "title"},
                {"bbox": [60, 50, 90, 60], "category": "Text", "text": "right-below"},
                {"bbox": [10, 70, 50, 80], "category": "Formula", "text": "$$E=mc^2$$"},
            ],
        },
        {
            "type": "page",
            "page_number": 2,
            "source_width": 100,
            "source_height": 100,
            "ocr_result": "raw model text page",
        },
        {"type": "done", "completed_pages": 2},
    )
    transport, seen = _mock_transport(body)
    path = tmp_path / "b.pdf"
    _write_pdf(path)

    text, pages = ocr_pdf(
        str(path), "http://127.0.0.1:50005", transport=transport
    )
    assert pages == 2
    assert text == "title\nleft-below\nright-below\n$$E=mc^2$$\n\nraw model text page"
    assert seen["request"].url.params["include_images"] == "false"
    assert b'name="file"' in seen["request"].content
    assert seen["request"].url.path == "/ocr/stream"


def test_ocr_pdf_stream_error_line(tmp_path):
    body = _ndjson(
        {"type": "meta", "filename": "b.pdf", "total_pages": 2},
        {"type": "page", "page_number": 1, "source_width": 1, "source_height": 1,
         "ocr_result": []},
        {"type": "error", "detail": "dots.ocr inference failed", "request_id": "r1"},
    )
    transport, _ = _mock_transport(body)
    path = tmp_path / "b.pdf"
    _write_pdf(path)

    with pytest.raises(OcrError, match="dots.ocr inference failed"):
        ocr_pdf(str(path), "http://127.0.0.1:50005", transport=transport)


def test_ocr_pdf_truncated_stream(tmp_path):
    body = _ndjson(
        {"type": "meta", "filename": "b.pdf", "total_pages": 3},
        {"type": "page", "page_number": 1, "source_width": 1, "source_height": 1,
         "ocr_result": [{"bbox": [0, 0, 1, 1], "text": "one"}]},
    )
    transport, _ = _mock_transport(body)
    path = tmp_path / "b.pdf"
    _write_pdf(path)

    with pytest.raises(OcrError, match="without done line"):
        ocr_pdf(str(path), "http://127.0.0.1:50005", transport=transport)


def test_ocr_pdf_http_error(tmp_path):
    body = b'{"detail": "Only image files and PDFs are supported"}'
    transport, _ = _mock_transport(body, status=400)
    path = tmp_path / "b.pdf"
    _write_pdf(path)

    with pytest.raises(OcrError, match="HTTP 400"):
        ocr_pdf(str(path), "http://127.0.0.1:50005", transport=transport)


def test_ocr_pdf_page_count_mismatch(tmp_path):
    body = _ndjson(
        {"type": "meta", "filename": "b.pdf", "total_pages": 2},
        {"type": "page", "page_number": 1, "source_width": 1, "source_height": 1,
         "ocr_result": [{"bbox": [0, 0, 1, 1], "text": "one"}]},
        {"type": "done", "completed_pages": 1},
    )
    transport, _ = _mock_transport(body)
    path = tmp_path / "b.pdf"
    _write_pdf(path)

    with pytest.raises(OcrError, match="1 of 2 pages"):
        ocr_pdf(str(path), "http://127.0.0.1:50005", transport=transport)


def test_ocr_pdf_done_count_mismatch(tmp_path):
    body = _ndjson(
        {"type": "meta", "filename": "b.pdf", "total_pages": 1},
        {"type": "page", "page_number": 1, "source_width": 1, "source_height": 1,
         "ocr_result": [{"bbox": [0, 0, 1, 1], "text": "one"}]},
        {"type": "done", "completed_pages": 3},
    )
    transport, _ = _mock_transport(body)
    path = tmp_path / "b.pdf"
    _write_pdf(path)

    with pytest.raises(OcrError, match="done line"):
        ocr_pdf(str(path), "http://127.0.0.1:50005", transport=transport)
