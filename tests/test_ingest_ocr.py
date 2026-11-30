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
from ocr_client import OcrError, _page_text, ocr_pdf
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
    # The quality gate defaults to ON when OCR is enabled; the OCR-fallback
    # tests exercise the OCR path in isolation, so opt out explicitly.
    cfg = {
        "enabled": True,
        "base_url": "http://127.0.0.1:50005",
        "quality_gate": {"enabled": False},
    }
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


def test_ocr_pdf_drops_picture_blocks_and_data_urls(tmp_path):
    """Picture layout blocks arrive with a base64 data URL in ``text`` (the
    service returns them even with include_images=false). They must never
    reach the assembled page text: the base64 alphabet is ~80% "Latin", so
    keeping them as text dilutes document-level character ratios (Russian
    books failed the cyrillic gate as foreign_language_document) and
    poisons downstream chunks. Data-URL text is dropped for any category,
    as defense against schema drift."""
    blob = "data:image/png;base64," + "iVBORw0KGgo" * 500
    body = _ndjson(
        {"type": "meta", "filename": "b.pdf", "total_pages": 1},
        {
            "type": "page",
            "page_number": 1,
            "source_width": 100,
            "source_height": 100,
            "ocr_result": [
                {"bbox": [10, 10, 50, 20], "category": "Title", "text": "Титул"},
                {"bbox": [10, 20, 50, 40], "category": "Picture", "text": blob},
                {"bbox": [10, 40, 50, 60], "category": "Table",
                 "text": "<table><tr><td>МАИ</td><td>30</td></tr></table>"},
                {"bbox": [10, 60, 50, 80], "category": "Figure",
                 "text": "data:image/jpeg;base64,AAAA"},
            ],
        },
        {"type": "done", "completed_pages": 1},
    )
    transport, _ = _mock_transport(body)
    path = tmp_path / "b.pdf"
    _write_pdf(path)

    text, pages = ocr_pdf(str(path), "http://127.0.0.1:50005", transport=transport)
    assert pages == 1
    assert "data:" not in text and "base64" not in text
    # Reading order of the kept blocks is untouched.
    assert text == "Титул\n<table><tr><td>МАИ</td><td>30</td></tr></table>"

    # Raw-string passthrough and bare-string blocks are data-URL-filtered too.
    assert _page_text(["plain", "data:image/png;base64,AAAA"]) == "plain"


def test_ingest_ocr_picture_blobs_cannot_fake_foreign_language(tmp_path, monkeypatch):
    """Incident regression (2026-11-25): dots.ocr inline Picture blocks
    (base64 data URLs in ``text``) dominated the assembled OCR text of
    image-heavy Russian scans, so the doc-level cyrillic gate quarantined
    them as foreign_language_document before any chunk was created. The
    client now drops those blocks, so the real OCR text reaches the gate."""
    w, db, source_cfg = make_worker(
        tmp_path,
        {"min_doc_cyrillic_ratio": 0.15, "ocr": ocr_cfg()},
        cfg_over={"source_language": "ru"},
    )
    write_pdf(source_cfg, "scan_ru_img.pdf")
    stub_scan(monkeypatch)
    blob = "data:image/png;base64," + "iVBORw0KGgo" * 2000  # ~24 KB of base64
    lines = [{"type": "meta", "filename": "scan_ru_img.pdf", "total_pages": 10}]
    for i in range(1, 11):
        lines.append(
            {
                "type": "page",
                "page_number": i,
                "source_width": 1,
                "source_height": 1,
                "ocr_result": [
                    {"bbox": [0, 0, 1, 1], "category": "Text", "text": RU_OCR_TEXT},
                    {"bbox": [0, 1, 1, 2], "category": "Picture", "text": blob},
                ],
            }
        )
    lines.append({"type": "done", "completed_pages": 10})
    _real_ocr_with_transport(
        monkeypatch, _mock_transport(_ndjson(*lines))[0]
    )

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    with db.get_session() as s:
        doc = s.query(Document).one()
        assert doc.status == DocumentStatus.ACTIVE
        chunks = s.query(Chunk).all()
        assert chunks
        assert not any(
            c.fa_text and "base64" in c.fa_text for c in chunks
        )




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


def test_ocr_pdf_connect_error_raises_ocr_error(tmp_path):
    """A connection refusal (no response headers at all) is an OcrError,
    not a raw httpx exception."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    path = tmp_path / "b.pdf"
    _write_pdf(path)

    with pytest.raises(OcrError, match="connection refused"):
        ocr_pdf(str(path), "http://127.0.0.1:50005",
                transport=httpx.MockTransport(handler))


def test_ocr_pdf_stream_read_error_raises_ocr_error(tmp_path):
    """A read failure mid-stream (after page results arrived) is an
    OcrError with the cause chained; no partial text is returned."""

    def handler(request: httpx.Request) -> httpx.Response:
        def stream():
            yield _ndjson(
                {"type": "meta", "filename": "b.pdf", "total_pages": 2},
                {"type": "page", "page_number": 1, "source_width": 1,
                 "source_height": 1,
                 "ocr_result": [{"bbox": [0, 0, 1, 1], "text": "one"}]},
            )
            raise httpx.ReadError("read timeout on stream")

        return httpx.Response(200, content=stream())

    path = tmp_path / "b.pdf"
    _write_pdf(path)

    with pytest.raises(OcrError, match="read timeout on stream") as excinfo:
        ocr_pdf(str(path), "http://127.0.0.1:50005",
                transport=httpx.MockTransport(handler))
    assert isinstance(excinfo.value.__cause__, httpx.ReadError)


def _real_ocr_with_transport(monkeypatch, transport):
    """The REAL ocr_pdf against a mock transport (only the socket is
    faked), so the ingester's OCR path runs its real client code."""

    def fake(path, base_url=None, timeout_seconds=600.0, **_kw):
        return ocr_pdf(path, base_url, timeout_seconds, transport=transport)

    monkeypatch.setattr(pdf_ingester, "ocr_pdf", fake)
    return fake


def test_ingest_ocr_connect_refusal_quarantines_retriable(tmp_path, monkeypatch):
    """A connection refusal during OCR quarantines with the no_text_layer
    prefix (the default re-ingest selection retries it once the service is
    back), not as an unexpected_ingest_error."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    w, db, source_cfg = make_worker(tmp_path, {"ocr": ocr_cfg()})
    write_pdf(source_cfg, "scan.pdf")
    stub_scan(monkeypatch)
    _real_ocr_with_transport(monkeypatch, httpx.MockTransport(handler))

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    with db.get_session() as s:
        doc = s.query(Document).one()
        assert doc.status == DocumentStatus.QUARANTINED
        assert doc.quarantine_reason.startswith("no_text_layer (0 chars over 10 pages)")
        assert doc.quarantine_reason.split(" ")[0] == "no_text_layer"
        assert "ocr_failed" in doc.quarantine_reason
        assert "connection refused" in doc.quarantine_reason
        assert s.query(Chunk).count() == 0
    # No OCR cache entry was persisted for a failed pass.
    assert not os.path.isdir(w.ocr_cache_dir) or not any(
        n.endswith(".ocr.json") for n in os.listdir(w.ocr_cache_dir)
    )


def test_ingest_ocr_mid_stream_failure_rejects_whole_pass(tmp_path, monkeypatch):
    """A stream failure after one or more page results rejects the entire
    OCR pass: the document quarantines with the retriable prefix and no
    partial OCR text is persisted as a successful cache entry."""

    def handler(request: httpx.Request) -> httpx.Response:
        def stream():
            yield _ndjson(
                {"type": "meta", "filename": "scan.pdf", "total_pages": 2},
                {"type": "page", "page_number": 1, "source_width": 1,
                 "source_height": 1,
                 "ocr_result": [{"bbox": [0, 0, 1, 1], "text": "one"}]},
            )
            raise httpx.ReadError("read timeout on stream")

        return httpx.Response(200, content=stream())

    w, db, source_cfg = make_worker(tmp_path, {"ocr": ocr_cfg()})
    write_pdf(source_cfg, "scan.pdf")
    stub_scan(monkeypatch)
    _real_ocr_with_transport(monkeypatch, httpx.MockTransport(handler))

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    with db.get_session() as s:
        doc = s.query(Document).one()
        assert doc.status == DocumentStatus.QUARANTINED
        assert doc.quarantine_reason.startswith("no_text_layer")
        assert "ocr_failed" in doc.quarantine_reason
        assert s.query(Chunk).count() == 0
    assert not os.path.isdir(w.ocr_cache_dir) or not any(
        n.endswith(".ocr.json") for n in os.listdir(w.ocr_cache_dir)
    )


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


# ---------------------------------------------------------------------------
# OCR quality gate (source.ocr.quality_gate): worker-level wiring
# ---------------------------------------------------------------------------

LONG_RU_TEXT = (
    "Настоящая работа посвящена исследованию математического моделирования "
    "нелинейных динамических систем с распределенными параметрами во времени. "
    "Полученные результаты имеют как теоретическое, так и практическое значение."
)


class FakeGate:
    """Stand-in for OcrQualityGate recording gate calls. ``behavior`` selects
    the verdict profile: all-clean / first-dirty / all-dirty / error.
    Exposes both the legacy ``judge_chunks`` shape and the current
    ``process_chunks`` shape (records with full text + status)."""

    instances = []

    def __init__(self, llm_cfg, workers=8, reject_log="ocr_gate_rejects.jsonl", **kwargs):
        self.llm_cfg = llm_cfg
        self.workers = workers
        self.reject_log = reject_log
        self.model = llm_cfg.get("model", "gemma4")
        self.kwargs = kwargs
        self.mode = kwargs.get("mode", "reject")
        # Endpoint attributes the startup banner reads.
        self.judge2 = None
        self.repairer = None
        self.verifier = None
        self.judge_calls = []
        self.behavior = "all-clean"
        FakeGate.instances.append(self)

    def store_file(self, sha):
        return None

    @property
    def description(self):
        return f"{self.mode}:{self.model}"

    def judge_chunks(self, rel_path, chunks):
        self.judge_calls.append((rel_path, len(chunks)))
        if self.behavior == "error":
            return None, [], "judge call failed: connection refused"
        if self.behavior == "all-dirty":
            rejected = [
                {"chunk_idx": i, "text": t,
                 "verdict": {"clean": False, "issues": ["x"], "summary": "s"}}
                for i, t in enumerate(chunks)
            ]
            return [], rejected, None
        if self.behavior == "first-dirty":
            rejected = [
                {"chunk_idx": 0, "text": chunks[0],
                 "verdict": {"clean": False, "issues": ["x"], "summary": "s"}}
            ]
            return list(chunks[1:]), rejected, None
        return list(chunks), [], None

    def process_chunks(self, rel_path, doc_sha, chunks):
        kept, rejected, err = self.judge_chunks(rel_path, chunks)
        if err is not None:
            return None, [], err
        by_idx = {r["chunk_idx"]: r for r in rejected}
        records = []
        for i, t in enumerate(chunks):
            if i in by_idx:
                records.append(
                    {
                        "chunk_idx": i,
                        "text": t,
                        "status": "rejected",
                        "reject_reason": "judge_dirty",
                        "final_text": None,
                        "repaired_text": None,
                        "judges": {"judge": by_idx[i]["verdict"]},
                        "verify": None,
                    }
                )
            else:
                records.append(
                    {
                        "chunk_idx": i,
                        "text": t,
                        "status": "kept",
                        "reject_reason": None,
                        "final_text": t,
                        "repaired_text": None,
                        "judges": {"judge": {"clean": True, "issues": [], "summary": "s"}},
                        "verify": None,
                    }
                )
        return kept, records, None


def enable_gate(monkeypatch, tmp_path, **gate_over):
    """Build an ocr config with the quality gate on, swapping in FakeGate."""
    gcfg = {
        "enabled": True,
        "config": "local_gemma",
        "workers": 2,
        "reject_log": str(tmp_path / "rej.jsonl"),
    }
    gcfg.update(gate_over)
    monkeypatch.setattr(
        PdfIngesterWorker,
        "_load_llm_section",
        lambda self, name: {
            "base_url": "http://127.0.0.1:40002/v1",
            "model": "gemma4",
            "api_key_env": "K",
        },
    )
    monkeypatch.setattr(pdf_ingester, "OcrQualityGate", FakeGate)
    return ocr_cfg(quality_gate=gcfg)


def test_quality_gate_drop_semantics(tmp_path, monkeypatch):
    """FakeGate mirrors OcrQualityGate's contract: dirty chunks come back in
    ``rejected`` with their original index, clean ones in order."""
    FakeGate.instances = []
    w, db, source_cfg = make_worker(
        tmp_path,
        {"ocr": enable_gate(monkeypatch, tmp_path)},
    )
    gate = FakeGate.instances[0]
    kept, rejected, err = gate.judge_chunks("physics/scan.pdf", ["a", "b", "c", "d"])
    assert err is None
    assert kept == ["a", "b", "c", "d"]
    assert rejected == []
    gate.behavior = "first-dirty"
    kept, rejected, err = gate.judge_chunks("physics/scan.pdf", ["a", "b", "c", "d"])
    assert err is None
    assert kept == ["b", "c", "d"]
    assert [r["chunk_idx"] for r in rejected] == [0]


def test_quality_gate_keeps_only_clean_chunks_in_db(tmp_path, monkeypatch):
    FakeGate.instances = []
    w, db, source_cfg = make_worker(
        tmp_path,
        {"ocr": enable_gate(monkeypatch, tmp_path)},
        cfg_over={"max_chars": 200},
    )
    write_pdf(source_cfg, "scan.pdf")
    stub_scan(monkeypatch)
    stub_ocr(monkeypatch, text=LONG_RU_TEXT * 20)
    FakeGate.instances[0].behavior = "first-dirty"

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    pre_gate_chunks = FakeGate.instances[0].judge_calls[0][1]
    with db.get_session() as s:
        doc = s.query(Document).one()
        assert doc.status == DocumentStatus.ACTIVE
        chunks = s.query(Chunk).filter_by(document_id=doc.id).count()
        assert chunks == pre_gate_chunks - 1


def test_quality_gate_all_rejected_quarantines(tmp_path, monkeypatch):
    FakeGate.instances = []
    w, db, source_cfg = make_worker(
        tmp_path,
        {"ocr": enable_gate(monkeypatch, tmp_path)},
    )
    write_pdf(source_cfg, "scan.pdf")
    stub_scan(monkeypatch)
    stub_ocr(monkeypatch, text=RU_OCR_TEXT)
    FakeGate.instances[0].behavior = "all-dirty"

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    with db.get_session() as s:
        doc = s.query(Document).one()
        assert doc.status == DocumentStatus.QUARANTINED
        assert doc.quarantine_reason == "ocr_quality_gate_rejected_all"
        assert s.query(Chunk).count() == 0


def test_quality_gate_unavailable_quarantines(tmp_path, monkeypatch):
    FakeGate.instances = []
    w, db, source_cfg = make_worker(
        tmp_path,
        {"ocr": enable_gate(monkeypatch, tmp_path)},
    )
    write_pdf(source_cfg, "scan.pdf")
    stub_scan(monkeypatch)
    stub_ocr(monkeypatch, text=RU_OCR_TEXT)
    FakeGate.instances[0].behavior = "error"

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    with db.get_session() as s:
        doc = s.query(Document).one()
        assert doc.status == DocumentStatus.QUARANTINED
        assert doc.quarantine_reason.startswith("ocr_quality_gate_unavailable")
        assert "connection refused" in doc.quarantine_reason
        assert s.query(Chunk).count() == 0


def test_quality_gate_min_clean_ratio_quarantines(tmp_path, monkeypatch):
    FakeGate.instances = []
    w, db, source_cfg = make_worker(
        tmp_path,
        {"ocr": enable_gate(monkeypatch, tmp_path, min_clean_ratio=0.99)},
        cfg_over={"max_chars": 200},
    )
    write_pdf(source_cfg, "scan.pdf")
    stub_scan(monkeypatch)
    stub_ocr(monkeypatch, text=LONG_RU_TEXT * 20)
    FakeGate.instances[0].behavior = "first-dirty"

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    with db.get_session() as s:
        doc = s.query(Document).one()
        assert doc.status == DocumentStatus.QUARANTINED
        assert "ocr_quality_gate (clean ratio" in doc.quarantine_reason


def test_quality_gate_requires_ocr_enabled(tmp_path, monkeypatch):
    gcfg = {"enabled": True, "config": "local_gemma"}
    with pytest.raises(ValueError, match="source.ocr.enabled"):
        make_worker(tmp_path, {"ocr": {"enabled": False, "quality_gate": gcfg}})


def test_gate_on_by_default_when_ocr_enabled(tmp_path, monkeypatch):
    """No quality_gate block at all: the gate defaults to ON with the
    minimal safe shape — Gemma4 alone, reject mode, no judge2/repair."""
    FakeGate.instances = []
    monkeypatch.setattr(
        PdfIngesterWorker,
        "_load_llm_section",
        lambda self, name: {"base_url": "http://x", "model": name, "api_key_env": "K"},
    )
    monkeypatch.setattr(pdf_ingester, "OcrQualityGate", FakeGate)
    make_worker(
        tmp_path,
        {"ocr": {"enabled": True, "base_url": "http://127.0.0.1:50005"}},
    )
    assert len(FakeGate.instances) == 1
    gate = FakeGate.instances[0]
    assert gate.mode == "reject"
    assert gate.model == "local_gemma"
    assert gate.kwargs["judge2_cfg"] is None
    assert gate.kwargs["repair_cfg"] is None
    assert gate.kwargs["verify_cfg"] is None


def test_gate_off_by_default_without_ocr(tmp_path):
    """No source.ocr block: no gate (there is no OCR'd text to vet)."""
    w, db, source_cfg = make_worker(tmp_path)
    assert w.ocr_gate_enabled is False
    assert w.ocr_gate is None


def test_gate_explicitly_disabled_with_ocr_on(tmp_path, monkeypatch):
    FakeGate.instances = []
    monkeypatch.setattr(
        PdfIngesterWorker,
        "_load_llm_section",
        lambda self, name: {"base_url": "http://x", "model": name, "api_key_env": "K"},
    )
    monkeypatch.setattr(pdf_ingester, "OcrQualityGate", FakeGate)
    make_worker(
        tmp_path,
        {
            "ocr": {
                "enabled": True,
                "base_url": "http://127.0.0.1:50005",
                "quality_gate": {"enabled": False},
            }
        },
    )
    assert FakeGate.instances == []


def test_quality_gate_skips_born_digital_documents(tmp_path, monkeypatch):
    FakeGate.instances = []
    w, db, source_cfg = make_worker(
        tmp_path,
        {"ocr": enable_gate(monkeypatch, tmp_path)},
    )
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
    assert FakeGate.instances[0].judge_calls == []
    with db.get_session() as s:
        assert s.query(Document).one().status == DocumentStatus.ACTIVE


def test_ocr_extract_caches_by_sha(tmp_path, monkeypatch):
    w, db, source_cfg = make_worker(
        tmp_path,
        {"ocr": ocr_cfg(cache_dir=str(tmp_path / "ocr_cache"))},
    )
    path = write_pdf(source_cfg, "scan.pdf")
    calls = stub_ocr(monkeypatch, text=RU_OCR_TEXT, page_count=10)

    first = w._ocr_extract(path, "abc123")
    second = w._ocr_extract(path, "abc123")

    assert first == (RU_OCR_TEXT, 10)
    assert second == first
    assert calls == ["http://127.0.0.1:50005"]  # service hit exactly once
    cache_file = tmp_path / "ocr_cache" / "abc123.ocr.json"
    cached = json.loads(cache_file.read_text())
    assert cached["sha256"] == "abc123"
    assert cached["text"] == RU_OCR_TEXT


def test_ocr_extract_corrupt_cache_reruns_ocr(tmp_path, monkeypatch):
    w, db, source_cfg = make_worker(
        tmp_path,
        {"ocr": ocr_cfg(cache_dir=str(tmp_path / "ocr_cache"))},
    )
    path = write_pdf(source_cfg, "scan.pdf")
    calls = stub_ocr(monkeypatch, text=RU_OCR_TEXT, page_count=10)
    cache_dir = tmp_path / "ocr_cache"
    cache_dir.mkdir()
    (cache_dir / "abc123.ocr.json").write_text("{not json")

    text, pages = w._ocr_extract(path, "abc123")

    assert (text, pages) == (RU_OCR_TEXT, 10)
    assert calls == ["http://127.0.0.1:50005"]


# ---------------------------------------------------------------------------
# Quality-gate mode / model wiring (repair mode + second judge + store)
# ---------------------------------------------------------------------------

def test_gate_repair_mode_wiring(tmp_path, monkeypatch):
    FakeGate.instances = []
    seen = []

    def fake_load(self, name):
        seen.append(name)
        return {"base_url": f"http://x/{name}", "model": name, "api_key_env": "K"}

    monkeypatch.setattr(PdfIngesterWorker, "_load_llm_section", fake_load)
    monkeypatch.setattr(pdf_ingester, "OcrQualityGate", FakeGate)
    gcfg = {
        "enabled": True,
        "mode": "repair",
        "config": "local_gemma",
        "judge2_config": "local_deepseek",
        "repair_config": "local_qwen",
        "verify_config": "local_gemma",
        "workers": 1,
        "reject_log": str(tmp_path / "rej.jsonl"),
        "store_dir": str(tmp_path / "store"),
    }
    make_worker(tmp_path, {"ocr": ocr_cfg(quality_gate=gcfg)})
    gate = FakeGate.instances[0]
    assert gate.kwargs["mode"] == "repair"
    assert gate.kwargs["judge2_cfg"]["model"] == "local_deepseek"
    assert gate.kwargs["repair_cfg"]["model"] == "local_qwen"
    assert gate.kwargs["verify_cfg"]["model"] == "local_gemma"
    assert gate.kwargs["store_dir"] == str(tmp_path / "store")
    assert set(seen) == {"local_gemma", "local_deepseek", "local_qwen"}


def test_gate_repair_mode_verify_defaults_to_repairer_and_store_to_chunks_dir(
    tmp_path, monkeypatch
):
    FakeGate.instances = []
    monkeypatch.setattr(
        PdfIngesterWorker,
        "_load_llm_section",
        lambda self, name: {"base_url": "http://x", "model": name, "api_key_env": "K"},
    )
    monkeypatch.setattr(pdf_ingester, "OcrQualityGate", FakeGate)
    gcfg = {
        "enabled": True,
        "mode": "repair",
        "config": "local_gemma",
        "repair_config": "local_qwen",
        "workers": 1,
        "reject_log": str(tmp_path / "rej.jsonl"),
    }
    make_worker(tmp_path, {"ocr": ocr_cfg(quality_gate=gcfg)})
    gate = FakeGate.instances[0]
    # verify_config omitted -> same section as the repairer.
    assert gate.kwargs["verify_cfg"]["model"] == "local_qwen"
    # store_dir omitted -> <chunks_dir>/ocr_store.
    assert gate.kwargs["store_dir"] == os.path.join(
        str(tmp_path / "chunks"), "ocr_store"
    )


def test_gate_reject_mode_has_no_repairer(tmp_path, monkeypatch):
    FakeGate.instances = []
    monkeypatch.setattr(
        PdfIngesterWorker,
        "_load_llm_section",
        lambda self, name: {"base_url": "http://x", "model": name, "api_key_env": "K"},
    )
    monkeypatch.setattr(pdf_ingester, "OcrQualityGate", FakeGate)
    gcfg = {"enabled": True, "mode": "reject", "config": "local_gemma",
            "workers": 1, "reject_log": str(tmp_path / "rej.jsonl")}
    make_worker(tmp_path, {"ocr": ocr_cfg(quality_gate=gcfg)})
    gate = FakeGate.instances[0]
    assert gate.kwargs["mode"] == "reject"
    assert gate.kwargs["repair_cfg"] is None
    assert gate.kwargs["verify_cfg"] is None
    assert gate.kwargs["judge2_cfg"] is None


def test_gate_invalid_mode_fails_startup(tmp_path, monkeypatch):
    monkeypatch.setattr(
        PdfIngesterWorker,
        "_load_llm_section",
        lambda self, name: {"base_url": "http://x", "model": name, "api_key_env": "K"},
    )
    monkeypatch.setattr(pdf_ingester, "OcrQualityGate", FakeGate)
    gcfg = {"enabled": True, "mode": "fix", "config": "local_gemma",
            "workers": 1, "reject_log": str(tmp_path / "rej.jsonl")}
    with pytest.raises(ValueError, match="mode"):
        make_worker(tmp_path, {"ocr": ocr_cfg(quality_gate=gcfg)})


def test_gate_store_written_during_ingest(tmp_path, monkeypatch):
    """End-to-end with the REAL gate (fake LLM client): an OCR'd document
    ingested through the gate leaves a per-document store holding every
    chunk's full original OCR text — kept and rejected alike."""
    from test_ocr_quality_gate import FakeCompletions2

    import ocr_quality_gate

    def handler(model, system, user):
        # The first chunk (deterministic: the split starts at the text
        # beginning) is dirty, the rest clean.
        dirty = "Настоящая работа" in user[:60]
        return json.dumps(
            {"clean": not dirty, "issues": ["x"] if dirty else [], "summary": "s"}
        )

    fake = types.SimpleNamespace(
        chat=types.SimpleNamespace(completions=FakeCompletions2(handler))
    )
    monkeypatch.setattr(ocr_quality_gate, "_make_client_for_env", lambda c, e: fake)
    monkeypatch.setattr(
        PdfIngesterWorker,
        "_load_llm_section",
        lambda self, name: {"base_url": "http://x", "model": name, "api_key_env": "K"},
    )
    gcfg = {
        "enabled": True,
        "mode": "reject",
        "config": "local_gemma",
        "workers": 1,
        "reject_log": str(tmp_path / "rej.jsonl"),
    }
    w, db, source_cfg = make_worker(
        tmp_path,
        {"ocr": ocr_cfg(quality_gate=gcfg)},
        cfg_over={"max_chars": 200},
    )
    path = write_pdf(source_cfg, "scan.pdf")
    stub_scan(monkeypatch)
    stub_ocr(monkeypatch, text=LONG_RU_TEXT * 20)

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    sha = pdf_ingester.sha256_file(path)
    store_file = tmp_path / "chunks" / "ocr_store" / f"{sha}.jsonl"
    assert store_file.exists()
    lines = [json.loads(line) for line in store_file.read_text().splitlines()]
    with db.get_session() as s:
        n_db = s.query(Chunk).count()
    # Every pre-gate chunk is in the store; only the kept ones in the DB.
    # (The repeated text yields 40 chunks, half of which start with the
    # dirty-needle sentence.)
    rejected = [line for line in lines if line["status"] == "rejected"]
    assert len(lines) == n_db + len(rejected)
    assert len(rejected) == 20
    assert all(line["reject_reason"] == "judge_dirty" for line in rejected)
    assert all(line["final_text"] is None for line in rejected)
    assert {line["status"] for line in lines} == {"kept", "rejected"}
    # Full original text persisted (not a 200-char head).
    assert all(len(line["text"]) > 0 for line in lines)
    assert all("Настоящая работа" in line["text"][:60] for line in rejected)


def test_gate_malformed_verdict_salvaged_keeps_chunk(tmp_path, monkeypatch):
    """2026-12-01 rollout pattern: a degenerate judge response on one chunk
    (loop inside the issues array) still carries the clean flag — the chunk
    is KEPT on the salvaged judgment: no rejection, no quarantine, the
    salvage noted in the store record."""
    from test_ocr_quality_gate import FakeCompletions2

    import ocr_quality_gate

    def handler(model, system, user):
        if "БЛОК2" in user:
            return '{"clean": true, "issues": ["repetition '  # never closes
        return json.dumps({"clean": True, "issues": [], "summary": "s"})

    fake = types.SimpleNamespace(
        chat=types.SimpleNamespace(completions=FakeCompletions2(handler))
    )
    monkeypatch.setattr(ocr_quality_gate, "_make_client_for_env", lambda c, e: fake)
    monkeypatch.setattr(
        PdfIngesterWorker,
        "_load_llm_section",
        lambda self, name: {"base_url": "http://x", "model": name, "api_key_env": "K"},
    )
    gcfg = {
        "enabled": True,
        "mode": "reject",
        "config": "local_gemma",
        "workers": 1,
        "reject_log": str(tmp_path / "rej.jsonl"),
        "store_dir": str(tmp_path / "store"),
    }
    w, db, source_cfg = make_worker(
        tmp_path,
        {"ocr": ocr_cfg(quality_gate=gcfg)},
        cfg_over={"max_chars": 200},
    )
    path = write_pdf(source_cfg, "scan_gate.pdf")
    stub_scan(monkeypatch)
    sentence = (
        "В разделе рассматриваются основные принципы построения цифровых "
        "вычислительных систем и их структурных элементов. "
    )
    text = "\n".join(f"БЛОК{i}. " + sentence * 4 for i in (1, 2, 3))
    stub_ocr(monkeypatch, text=text)

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    with db.get_session() as s:
        doc = s.query(Document).one()
        assert doc.status == DocumentStatus.ACTIVE
        n_db = s.query(Chunk).filter_by(document_id=doc.id).count()
    assert n_db > 0
    sha = pdf_ingester.sha256_file(path)
    store_file = tmp_path / "store" / f"{sha}.jsonl"
    lines = [json.loads(line) for line in store_file.read_text().splitlines()]
    # Every chunk kept, including the one whose verdict was malformed.
    assert n_db == len(lines)
    assert all(line["status"] == "kept" for line in lines)
    salv = [line for line in lines if "БЛОК2" in line["text"]]
    assert len(salv) == 1
    assert "salvaged" in salv[0]["judges"]["judge"]["summary"]
    assert salv[0]["judges"]["judge"]["clean"] is True
    assert not (tmp_path / "rej.jsonl").exists()


def test_gate_unparseable_verdict_rejects_chunk_keeps_doc(tmp_path, monkeypatch):
    """A judge response with NO recoverable clean flag on one chunk (garbage
    from the first byte) rejects only that chunk; the document still ingests
    its remaining chunks."""
    from test_ocr_quality_gate import FakeCompletions2

    import ocr_quality_gate

    def handler(model, system, user):
        if "БЛОК2" in user:
            return "looplooploop non-json without any verdict"
        return json.dumps({"clean": True, "issues": [], "summary": "s"})

    fake = types.SimpleNamespace(
        chat=types.SimpleNamespace(completions=FakeCompletions2(handler))
    )
    monkeypatch.setattr(ocr_quality_gate, "_make_client_for_env", lambda c, e: fake)
    monkeypatch.setattr(
        PdfIngesterWorker,
        "_load_llm_section",
        lambda self, name: {"base_url": "http://x", "model": name, "api_key_env": "K"},
    )
    gcfg = {
        "enabled": True,
        "mode": "reject",
        "config": "local_gemma",
        "workers": 1,
        "reject_log": str(tmp_path / "rej.jsonl"),
        "store_dir": str(tmp_path / "store"),
    }
    w, db, source_cfg = make_worker(
        tmp_path,
        {"ocr": ocr_cfg(quality_gate=gcfg)},
        cfg_over={"max_chars": 200},
    )
    path = write_pdf(source_cfg, "scan_gate.pdf")
    stub_scan(monkeypatch)
    sentence = (
        "В разделе рассматриваются основные принципы построения цифровых "
        "вычислительных систем и их структурных элементов. "
    )
    text = "\n".join(f"БЛОК{i}. " + sentence * 4 for i in (1, 2, 3))
    stub_ocr(monkeypatch, text=text)

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    with db.get_session() as s:
        doc = s.query(Document).one()
        assert doc.status == DocumentStatus.ACTIVE
        n_db = s.query(Chunk).filter_by(document_id=doc.id).count()
    assert n_db > 0
    sha = pdf_ingester.sha256_file(path)
    store_file = tmp_path / "store" / f"{sha}.jsonl"
    lines = [json.loads(line) for line in store_file.read_text().splitlines()]
    rejected = [line for line in lines if line["status"] == "rejected"]
    assert len(rejected) == 1
    assert rejected[0]["reject_reason"] == "judge_unparseable"
    assert "БЛОК2" in rejected[0]["text"]
    assert "unparseable" in rejected[0]["judges"]["judge"]["summary"]
    assert n_db == len(lines) - len(rejected)
    rej = [json.loads(line) for line in (tmp_path / "rej.jsonl").read_text().splitlines()]
    assert len(rej) == 1
    assert rej[0]["reason"] == "judge_unparseable"


def test_gate_all_unparseable_verdicts_quarantines(tmp_path, monkeypatch):
    """A judge degenerate on EVERY chunk (no recoverable verdict on any) is
    effectively down: the document is quarantined fail-closed, no chunks
    enter the corpus."""
    from test_ocr_quality_gate import FakeCompletions2

    import ocr_quality_gate

    def handler(model, system, user):
        return "looplooploop non-json without any verdict"

    fake = types.SimpleNamespace(
        chat=types.SimpleNamespace(completions=FakeCompletions2(handler))
    )
    monkeypatch.setattr(ocr_quality_gate, "_make_client_for_env", lambda c, e: fake)
    monkeypatch.setattr(
        PdfIngesterWorker,
        "_load_llm_section",
        lambda self, name: {"base_url": "http://x", "model": name, "api_key_env": "K"},
    )
    gcfg = {
        "enabled": True,
        "mode": "reject",
        "config": "local_gemma",
        "workers": 1,
        "reject_log": str(tmp_path / "rej.jsonl"),
        "store_dir": str(tmp_path / "store"),
    }
    w, db, source_cfg = make_worker(
        tmp_path,
        {"ocr": ocr_cfg(quality_gate=gcfg)},
        cfg_over={"max_chars": 200},
    )
    write_pdf(source_cfg, "scan_gate.pdf")
    stub_scan(monkeypatch)
    sentence = (
        "В разделе рассматриваются основные принципы построения цифровых "
        "вычислительных систем и их структурных элементов. "
    )
    text = "\n".join(f"БЛОК{i}. " + sentence * 4 for i in (1, 2, 3))
    stub_ocr(monkeypatch, text=text)

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    with db.get_session() as s:
        doc = s.query(Document).one()
        assert doc.status == DocumentStatus.QUARANTINED
        assert doc.quarantine_reason.startswith("ocr_quality_gate_unavailable")
        assert "unparseable on all" in doc.quarantine_reason
        assert s.query(Chunk).count() == 0
