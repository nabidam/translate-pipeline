import os
import sys
import types

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from models import Base, Chunk, ChunkStatus, Document, DocumentStatus
from translate_batch import build_custom_id, parse_custom_id, build_batch_line
from translate_text import split_into_chunks
from chunk_cache import cache_path, load_chunk_texts
from pdf_ingester import PdfIngesterWorker, extract_pdf_text, sha256_file

SAMPLE_PDF = (
    "/home/dev/projects/forgpt/codes/2026/files/s2orc/thesis/physics/1342.pdf"
)


class FakeDB:
    """Minimal stand-in for DBManager: sqlite session factory only."""

    def __init__(self):
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self._factory = sessionmaker(bind=self.engine, expire_on_commit=False)

    def get_session(self):
        return self._factory()


class InlineExecutor:
    """Runs submitted work synchronously (no process pool in tests)."""

    def submit(self, fn, *args):
        result = fn(*args)
        fut = types.SimpleNamespace(result=lambda: result)
        return fut

    def shutdown(self):
        pass


@pytest.fixture
def worker(tmp_path):
    db = FakeDB()
    cfg = {"chunks_dir": str(tmp_path / "chunks"), "max_chars": 4000, "split_workers": 1}
    source_cfg = {
        "input_root": str(tmp_path / "pdfs"),
        "min_chars_per_page": 100,
        "domain_dirs": {"physics": "Physics", "mathematics": "Mathematics"},
    }
    os.makedirs(source_cfg["input_root"])
    w = PdfIngesterWorker(db, cfg, source_cfg)
    return w, db, source_cfg


def test_custom_id_round_trip():
    cid = build_custom_id("42", 7)
    assert cid == "42:7"
    assert parse_custom_id(cid) == ("42", 7)


def test_batch_line_shape():
    line = build_batch_line("5", 0, "Hello world.", "gpt-4o-mini", "prompt")
    assert line["custom_id"] == "5:0"
    assert line["body"]["model"] == "gpt-4o-mini"


def test_split_respects_max_chars():
    text = " ".join(["This is a sentence."] * 500)
    chunks = split_into_chunks(text, 200)
    assert chunks
    assert all(len(c) <= 200 for c in chunks)


def test_extract_sample_pdf():
    if not os.path.exists(SAMPLE_PDF):
        pytest.skip("sample PDF not available")
    text, pages = extract_pdf_text(SAMPLE_PDF)
    assert pages > 0
    assert len(text) > 1000


def test_discovery_maps_domains_and_skips_unknown(worker, tmp_path):
    w, _db, source_cfg = worker
    root = source_cfg["input_root"]
    os.makedirs(os.path.join(root, "physics"))
    os.makedirs(os.path.join(root, "unmapped_dir"))
    open(os.path.join(root, "physics", "a.pdf"), "wb").close()
    open(os.path.join(root, "unmapped_dir", "b.pdf"), "wb").close()

    found = list(w.discover_pdfs())
    assert found == [("physics/a.pdf", os.path.join(root, "physics", "a.pdf"), "Physics")]


def test_ingest_real_pdf_and_idempotency(worker):
    if not os.path.exists(SAMPLE_PDF):
        pytest.skip("sample PDF not available")
    w, db, source_cfg = worker
    root = source_cfg["input_root"]
    os.makedirs(os.path.join(root, "physics"))
    import shutil

    shutil.copy(SAMPLE_PDF, os.path.join(root, "physics", "sample.pdf"))

    ex = InlineExecutor()
    assert w.ingest_new_pdfs(executor=ex) == 1
    # Second pass: nothing new.
    assert w.ingest_new_pdfs(executor=ex) == 0

    with db.get_session() as session:
        doc = session.query(Document).one()
        assert doc.status == DocumentStatus.ACTIVE
        assert doc.domain == "Physics"
        assert doc.sha256 == sha256_file(SAMPLE_PDF)
        n_chunks = session.query(Chunk).filter_by(document_id=doc.id).count()
        assert n_chunks > 0
        first = (
            session.query(Chunk)
            .filter_by(document_id=doc.id, chunk_idx=0)
            .one()
        )
        assert first.status == ChunkStatus.PENDING
        assert first.corpus_id == str(doc.id)

        # Chunk cache exists and matches DB chunk count.
        texts = load_chunk_texts(cache_path(w.chunks_dir, doc.id))
        assert len(texts[str(doc.id)]) == n_chunks


def test_scanned_pdf_quarantined(worker, tmp_path):
    w, db, source_cfg = worker
    root = source_cfg["input_root"]
    os.makedirs(os.path.join(root, "mathematics"))
    # Blank one-page PDF: no text layer -> quarantine.
    import pymupdf

    path = os.path.join(root, "mathematics", "blank.pdf")
    doc = pymupdf.open()
    doc.new_page()
    doc.save(path)
    doc.close()

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    with db.get_session() as session:
        d = session.query(Document).one()
        assert d.status == DocumentStatus.QUARANTINED
        assert "no_text_layer" in d.quarantine_reason
        assert session.query(Chunk).count() == 0


def _bad_request(code, message):
    import httpx
    import openai

    resp = httpx.Response(
        400,
        request=httpx.Request("POST", "https://api.openai.com/v1/batches"),
        json={"error": {"code": code, "message": message, "type": "invalid_request_error"}},
    )
    return openai.BadRequestError(message, response=resp, body=resp.json()["error"])


def test_billing_hard_limit_is_account_exhausting():
    from translate_batch import is_daily_limit_error

    exc = _bad_request("billing_hard_limit_reached", "Billing hard limit has been reached")
    assert exc.code == "billing_hard_limit_reached"
    assert is_daily_limit_error(exc)
    # Ordinary 400s still are not account-exhausting.
    assert not is_daily_limit_error(_bad_request("invalid_value", "bad model name"))


def test_extractor_marks_account_exhausted_on_billing_error(worker, monkeypatch):
    """Submission hitting a billing hard limit must exhaust the key and roll back."""
    import datetime
    from worker_extractor import ExtractorWorker
    from translate_accounts import Accounts, AccountPool

    w, db, _source_cfg = worker
    today = datetime.date(2026, 7, 17)

    accounts = Accounts({"KEY_A": object(), "KEY_B": object()}, AccountPool(["KEY_A", "KEY_B"]))
    cfg = {
        "chunks_per_batch_file": 10,
        "batches_dir": str(w.chunks_dir),  # any writable dir
        "chunks_dir": w.chunks_dir,
        "llm": {"model": "gpt-4o-mini"},
        "fail_key": "__TRANSLATION_FAILED__",
    }
    ex = ExtractorWorker(db, cfg, accounts, "prompt")

    # One locked chunk with cache text, then force the upload step to fail
    # with the billing error.
    import types as _types

    chunk = _types.SimpleNamespace(id=1, document_id=1, chunk_idx=0, corpus_id="1")
    monkeypatch.setattr(ex.db, "lock_pending_chunks", lambda **kw: [chunk], raising=False)
    monkeypatch.setattr(
        "worker_extractor.load_chunk_texts", lambda p: {"1": ["Some English text."]}
    )
    rolled_back = []
    monkeypatch.setattr(ex, "_rollback_chunks", lambda chunks: rolled_back.extend(chunks))

    def boom(fn, label, **kw):
        raise _bad_request(
            "billing_hard_limit_reached", "Billing hard limit has been reached"
        )

    monkeypatch.setattr("worker_extractor.with_api_retry", boom)

    assert ex.run_submission_cycle(today) == 0
    assert accounts.pool.available(today) == ["KEY_B"]  # KEY_A exhausted
    assert rolled_back == [chunk]
