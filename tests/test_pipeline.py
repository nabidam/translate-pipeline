import os
import sys
import types
import copy
import csv
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from models import APIBatch, Base, BatchStatus, Chunk, ChunkStatus, Document, DocumentStatus
from translate_batch import build_custom_id, parse_custom_id, build_batch_line
from translate_text import split_into_chunks
from chunk_cache import cache_path, load_chunk_texts
from pdf_ingester import PdfIngesterWorker, extract_pdf_text, sha256_file
import preprocess_translations as pp
from source_gate import en_dedup_hash
from source_gate import source_gate_reason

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


def test_batch_line_includes_parser_validated_protected_math():
    line = build_batch_line("5", 0, r"The result is \(x = 1\).", "gpt-4o-mini", "prompt")
    payload = json.loads(line["body"]["messages"][1]["content"])
    assert payload["protected_math"] == [r"\(x = 1\)"]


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


def test_markup_filter_keeps_tex_and_math_comparisons():
    cfg = pp.load_config("preprocess_translations.yaml")
    row = pp.canonicalize_row(
        {
            "id": "1:0",
            "en": "For x < 8 and x <111>, use \\frac{a}{b} and \\frac{c}{d}.",
            "fa": "برای x < ۸ و x <۱۱۱، از کسرها استفاده کنید.",
            "domain": "Physics",
        },
        cfg,
    )
    assert pp.reject_artifacts(row, cfg) is None


def test_source_dedup_hash_is_fixed_length_and_normalized():
    assert len(en_dedup_hash("long source " * 100)) == 64
    assert en_dedup_hash("Hello   World") == en_dedup_hash(" hello world ")


def test_duplicate_line_filter_ignores_formula_fragments():
    cfg = pp.load_config("preprocess_translations.yaml")
    formula_lines = "\n".join(["x", "x", "y", "y", "z", "z"])
    row = pp.canonicalize_row(
        {
            "id": "1:0",
            "en": f"The equation is introduced below.\n{formula_lines}",
            "fa": f"معادله در زیر معرفی می‌شود.\n{formula_lines}",
            "domain": "Physics",
        },
        cfg,
    )
    assert pp.reject_repetition(row, cfg) is None


def test_math_policy_keeps_prose_and_exact_tex():
    cfg = pp.load_config("preprocess_translations.yaml")
    row = pp.canonicalize_row(
        {
            "id": "1:0",
            "en": "The measured energy follows \\(E = mc^2\\) in this experiment.",
            "fa": "انرژی اندازه‌گیری‌شده در این آزمایش از \\(E = mc^2\\) پیروی می‌کند.",
            "domain": "Physics",
        },
        cfg,
    )
    assert pp.reject_math_policy(row, cfg) is None
    assert row["math_parse_status"] == "parsed"
    assert row["math_span_count"] == 1
    assert row["math_match_status"] == "matched"


def test_math_policy_rejects_formula_only_and_changed_tex():
    cfg = pp.load_config("preprocess_translations.yaml")
    formula_only = pp.canonicalize_row(
        {"id": "1:0", "en": "\\(E = mc^2\\)", "fa": "\\(E = mc^2\\)", "domain": "Physics"},
        cfg,
    )
    changed = pp.canonicalize_row(
        {
            "id": "1:1",
            "en": "The energy remains \\(E = mc^2\\) for this physical system.",
            "fa": "انرژی برای این سامانه فیزیکی \\(E = mc^3\\) باقی می‌ماند.",
            "domain": "Physics",
        },
        cfg,
    )
    assert pp.reject_math_policy(formula_only, cfg) == "math_only"
    assert pp.reject_math_policy(changed, cfg) == "math_spans_changed"
    assert source_gate_reason(formula_only["en"], cfg) == "math_only"


def test_math_parser_marks_invalid_tex_as_untrusted_without_repairing_it():
    spans, status = pp.parse_math_spans(r"The result is \(x + \frac{1}{\)")
    assert spans == (r"\(x + \frac{1}{\)",)
    assert status == "untrusted"


def test_postprocessor_refuses_to_append_math_metadata_to_legacy_clean_csv(tmp_path):
    from translation_postprocess import TranslationPostprocessor

    path = tmp_path / "preprocessed.csv"
    path.write_text("id,en,fa,domain\n", encoding="utf-8")
    postprocessor = TranslationPostprocessor({"postprocess": {}})
    with pytest.raises(ValueError, match="Rebuild this CSV"):
        postprocessor._append_rows(
            str(path),
            [{"id": "1:0", "en": "a", "fa": "ب", "domain": "Physics"}],
            pp.OUTPUT_COLUMNS,
        )


def test_postprocessor_append_is_idempotent_per_chunk_id(tmp_path):
    from translation_postprocess import RAW_FIELDS, TranslationPostprocessor

    path = tmp_path / "translations.csv"
    postprocessor = TranslationPostprocessor({"postprocess": {}})
    first = {"id": "1:0", "en": "same source", "fa": "ترجمه", "domain": "Physics"}
    same_id = {"id": "1:0", "en": "changed source", "fa": "ترجمه دیگر", "domain": "Physics"}
    different_id = {"id": "2:0", "en": "same source", "fa": "ترجمه", "domain": "Materials Science"}

    assert postprocessor._append_rows(str(path), [first], RAW_FIELDS) == [first]
    assert postprocessor._append_rows(str(path), [same_id, different_id], RAW_FIELDS) == [different_id]
    with path.open(newline="", encoding="utf-8-sig") as source:
        assert [row["id"] for row in csv.DictReader(source)] == ["1:0", "2:0"]


def test_postprocessor_warns_when_ids_are_dropped_as_already_present(tmp_path, caplog):
    """A restarted corpus loses rows silently unless the drop is loud.

    Measured on the zh_papers backfill: `received=500 | appended=82`, because
    every new row shared its id with a row left over from the pre-reset corpus.
    """
    import logging

    from translation_postprocess import RAW_FIELDS, TranslationPostprocessor

    path = tmp_path / "translations.csv"
    postprocessor = TranslationPostprocessor({"postprocess": {}})
    stale = {"id": "1:0", "en": "old corpus", "fa": "قدیمی", "domain": "Physics"}
    fresh = {"id": "2:0", "en": "new corpus", "fa": "جدید", "domain": "Physics"}
    assert postprocessor._append_rows(str(path), [stale], RAW_FIELDS) == [stale]

    with caplog.at_level(logging.WARNING, logger="translation_postprocess"):
        assert postprocessor._append_rows(str(path), [stale], RAW_FIELDS) == []

    assert any(
        "dropped 1 row(s) whose id already exists" in record.message
        for record in caplog.records
    )


def test_reapproval_dry_run_selects_only_chunks_passing_current_gate(tmp_path):
    from reapprove_rejected_chunks import find_candidates, reapprove

    db = FakeDB()
    with db.get_session() as session:
        document = Document(rel_path="physics/a.pdf", sha256="a", domain="Physics")
        session.add(document)
        session.flush()
        session.add_all(
            [
                Chunk(
                    document_id=document.id,
                    chunk_idx=0,
                    domain="Physics",
                    status=ChunkStatus.PENDING,
                    approved=False,
                ),
                Chunk(
                    document_id=document.id,
                    chunk_idx=1,
                    domain="Physics",
                    status=ChunkStatus.PENDING,
                    approved=False,
                ),
            ]
        )
        session.commit()
        document_id = document.id

    (tmp_path / f"doc_{document_id}.chunks.jsonl").write_text(
        json.dumps(
            {"corpus_id": str(document_id), "chunks": ["Useful scientific prose.", r"\(x = 1\)"]}
        )
        + "\n",
        encoding="utf-8",
    )
    ids, counts, _ = find_candidates(
        db, str(tmp_path), pp.load_config("preprocess_translations.yaml")
    )
    assert len(ids) == 1
    assert counts["passes_current_gate"] == 1
    assert counts["math_only"] == 1
    assert reapprove(db, ids) == 1
    with db.get_session() as session:
        approvals = [chunk.approved for chunk in session.query(Chunk).order_by(Chunk.chunk_idx)]
    assert approvals == [None, False]


def test_preprocess_writes_math_audit_columns(tmp_path):
    source = tmp_path / "translations.csv"
    source.write_text(
        "id,en,fa,domain\n"
        "1:0,The result is \\(x = 1\\) today.,نتیجه امروز \\(x = 1\\) است.,Physics\n",
        encoding="utf-8",
    )
    cfg = copy.deepcopy(pp.load_config("preprocess_translations.yaml"))
    cfg["output"] = {
        "directory": str(tmp_path),
        "prefix": "cleaned",
        "report_prefix": "report",
        "timestamp_format": "%Y%m%d%H%M%S",
    }
    cfg["logging"]["progress"]["enabled"] = False
    output_path, _, _ = pp.preprocess(str(source), cfg)
    with open(output_path, newline="", encoding="utf-8") as cleaned:
        rows = list(csv.DictReader(cleaned))
    assert rows[0]["math_parse_status"] == "parsed"
    assert rows[0]["math_span_count"] == "1"
    assert rows[0]["math_match_status"] == "matched"
    assert (tmp_path / os.path.basename(output_path)).read_bytes().startswith(b"\xef\xbb\xbf")


def test_pending_duplicate_waits_for_inflight_source_hash():
    db = FakeDB()
    with db.get_session() as session:
        document = Document(rel_path="physics/a.pdf", sha256="a", domain="Physics")
        session.add(document)
        session.flush()
        session.add_all(
            [
                Chunk(
                    document_id=document.id,
                    chunk_idx=0,
                    domain="Physics",
                    source_hash="same-source",
                    approved=True,
                    status=ChunkStatus.SUBMITTED,
                ),
                Chunk(
                    document_id=document.id,
                    chunk_idx=1,
                    domain="Physics",
                    source_hash="same-source",
                    approved=True,
                    status=ChunkStatus.PENDING,
                ),
            ]
        )
        session.commit()

    from db_manager import DBManager

    assert DBManager.lock_pending_chunks(db, limit=10) == []


def test_lock_pending_chunks_waits_for_approval_without_returning_none():
    from db_manager import DBManager

    db = FakeDB()
    with db.get_session() as session:
        document = Document(
            rel_path="physics/wait.pdf", sha256="wait", domain="Physics"
        )
        session.add(document)
        session.flush()
        session.add_all(
            [
                Chunk(
                    document_id=document.id,
                    chunk_idx=0,
                    domain="Physics",
                    approved=True,
                    status=ChunkStatus.PENDING,
                ),
                Chunk(
                    document_id=document.id,
                    chunk_idx=1,
                    domain="Physics",
                    approved=None,
                    status=ChunkStatus.PENDING,
                ),
            ]
        )
        session.commit()

    assert DBManager.lock_pending_chunks(db, limit=10) == []

    with db.get_session() as session:
        chunks = session.query(Chunk).order_by(Chunk.chunk_idx).all()
        assert [chunk.status for chunk in chunks] == [
            ChunkStatus.PENDING,
            ChunkStatus.PENDING,
        ]


def test_lock_pending_chunks_selects_one_canonical_request_per_source_hash():
    from db_manager import DBManager

    db = FakeDB()
    with db.get_session() as session:
        document = Document(rel_path="physics/b.pdf", sha256="canonical", domain="Physics")
        session.add(document)
        session.flush()
        session.add_all(
            [
                Chunk(
                    document_id=document.id,
                    chunk_idx=index,
                    domain="Physics",
                    source_hash="duplicate" if index < 2 else "unique",
                    approved=True,
                    status=ChunkStatus.PENDING,
                )
                for index in range(3)
            ]
        )
        session.commit()

    locked = DBManager.lock_pending_chunks(db, limit=10)
    assert [chunk.chunk_idx for chunk in locked] == [0, 2]
    with db.get_session() as session:
        duplicate = session.query(Chunk).filter_by(chunk_idx=1).one()
        assert duplicate.status == ChunkStatus.PENDING


def test_completed_reuse_is_applied_before_request_slots_are_locked(tmp_path):
    from worker_extractor import ExtractorWorker
    from db_manager import DBManager

    db = FakeDB()
    with db.get_session() as session:
        document = Document(rel_path="physics/c.pdf", sha256="reuse", domain="Physics")
        session.add(document)
        session.flush()
        session.add_all(
            [
                Chunk(
                    document_id=document.id,
                    chunk_idx=0,
                    domain="Physics",
                    source_hash=en_dedup_hash("already translated"),
                    approved=True,
                    status=ChunkStatus.DONE,
                    fa_text="ترجمه موجود",
                ),
                Chunk(
                    document_id=document.id,
                    chunk_idx=1,
                    domain="Physics",
                    source_hash=en_dedup_hash("already translated"),
                    approved=True,
                    status=ChunkStatus.PENDING,
                ),
                Chunk(
                    document_id=document.id,
                    chunk_idx=2,
                    domain="Physics",
                    source_hash=en_dedup_hash("first new request"),
                    approved=True,
                    status=ChunkStatus.PENDING,
                ),
                Chunk(
                    document_id=document.id,
                    chunk_idx=3,
                    domain="Physics",
                    source_hash=en_dedup_hash("second new request"),
                    approved=True,
                    status=ChunkStatus.PENDING,
                ),
            ]
        )
        session.commit()
        document_id = document.id

    chunks_dir = tmp_path / "chunks"
    chunks_dir.mkdir()
    (chunks_dir / f"doc_{document_id}.chunks.jsonl").write_text(
        json.dumps(
            {
                "corpus_id": str(document_id),
                "chunks": [
                    "already translated",
                    "already translated",
                    "first new request",
                    "second new request",
                ],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    worker = ExtractorWorker(
        db,
        {
            "chunks_dir": str(chunks_dir),
            "chunks_per_batch_file": 2,
            "fail_key": "__TRANSLATION_FAILED__",
            "postprocess": {"enabled": False},
        },
        accounts=None,
        system_prompt="prompt",
    )

    assert worker._apply_completed_reuses(limit=2, excluded_domains=set()) == 1
    assert [chunk.chunk_idx for chunk in DBManager.lock_pending_chunks(db, limit=2)] == [2, 3]


def test_syncer_fans_out_canonical_translation_to_waiting_duplicate(monkeypatch, tmp_path):
    from worker_syncer import SyncerWorker

    db = FakeDB()
    with db.get_session() as session:
        document = Document(rel_path="physics/a.pdf", sha256="a", domain="Physics")
        session.add(document)
        session.flush()
        batch = APIBatch(api_batch_id="api-batch", env_key="KEY", status=BatchStatus.COMPLETED)
        session.add(batch)
        session.flush()
        canonical = Chunk(
            document_id=document.id,
            chunk_idx=0,
            domain="Physics",
            source_hash="same-source",
            approved=True,
            status=ChunkStatus.SUBMITTED,
            batch_id=batch.id,
        )
        waiting = Chunk(
            document_id=document.id,
            chunk_idx=1,
            domain="Physics",
            source_hash="same-source",
            approved=True,
            status=ChunkStatus.PENDING,
        )
        session.add_all([canonical, waiting])
        session.commit()
        batch_id = batch.id

    # The legacy math check compares the translation against the raw source, so
    # the chunk cache has to exist; without it the syncable translation is
    # rejected as ``legacy_raw_math_mismatch``. Point the worker at a temp cache
    # instead of the working directory's ``translate_chunks/``.
    chunks_dir = tmp_path / "chunks"
    chunks_dir.mkdir()
    (chunks_dir / "doc_1.chunks.jsonl").write_text(
        json.dumps({"corpus_id": "1", "chunks": ["Source sentence."] * 2}) + "\n",
        encoding="utf-8",
    )
    worker = SyncerWorker(
        db,
        {"fail_key": "__TRANSLATION_FAILED__", "chunks_dir": str(chunks_dir)},
        accounts=None,
    )
    monkeypatch.setattr(worker, "_export_records_for_done_chunks", lambda *_: [])
    output = {
        "custom_id": "1:0",
        "response": {"body": {"choices": [{"message": {"content": '{"fa":"ترجمه"}'}}]}},
    }
    client = types.SimpleNamespace(
        files=types.SimpleNamespace(content=lambda _file_id: types.SimpleNamespace(text=__import__("json").dumps(output)))
    )
    with db.get_session() as session:
        batch = session.get(APIBatch, batch_id)
        batch.output_file_id = "output"
        worker._download_and_apply_results(session, client, batch)
        session.commit()

    with db.get_session() as session:
        chunks = session.query(Chunk).order_by(Chunk.chunk_idx).all()
        assert [chunk.status for chunk in chunks] == [ChunkStatus.DONE, ChunkStatus.DONE]
        assert [chunk.fa_text for chunk in chunks] == ["ترجمه", "ترجمه"]


def _fill_journey_db(tmp_path, sources, hashes):
    """Builds a real DBManager over sqlite with one document of PENDING chunks."""
    from sqlalchemy import create_engine as _create_engine
    from db_manager import DBManager

    engine = _create_engine(f"sqlite:///{tmp_path / 'fill.db'}")
    Base.metadata.create_all(engine)
    db = DBManager.__new__(DBManager)
    db.engine = engine
    db.SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)
    with db.get_session() as session:
        document = Document(
            rel_path="physics/fill.pdf", sha256="f" * 64, domain="Physics"
        )
        session.add(document)
        session.flush()
        for idx, source_hash in enumerate(hashes):
            session.add(
                Chunk(
                    document_id=document.id,
                    chunk_idx=idx,
                    domain="Physics",
                    approved=True,
                    status=ChunkStatus.PENDING,
                    attempts=0,
                    source_hash=source_hash,
                )
            )
        session.commit()
        document_id = document.id

    chunks_dir = tmp_path / "chunks"
    chunks_dir.mkdir()
    (chunks_dir / f"doc_{document_id}.chunks.jsonl").write_text(
        json.dumps({"corpus_id": str(document_id), "chunks": sources}, ensure_ascii=False)
        + "\n",
        encoding="utf-8",
    )
    return db, document_id, chunks_dir


def test_submission_refills_slots_dropped_before_upload(tmp_path):
    """Rows dropped after locking must be replaced so the file stays full."""
    import datetime

    from tests.fakes import FakeOpenAIMessageBatch
    from translate_accounts import Accounts
    from worker_extractor import ExtractorWorker

    sources = ["", "Beta prose.", "Gamma prose.", "Delta prose."]
    db, _document_id, chunks_dir = _fill_journey_db(
        tmp_path,
        sources,
        [None] + [en_dedup_hash(text) for text in sources[1:]],
    )
    batches_dir = tmp_path / "batches"
    batches_dir.mkdir()
    fake = FakeOpenAIMessageBatch()
    worker = ExtractorWorker(
        db,
        {
            "chunks_per_batch_file": 2,
            "batches_dir": str(batches_dir),
            "chunks_dir": str(chunks_dir),
            "llm": {"model": "gpt-4o-mini"},
            "fail_key": "__TRANSLATION_FAILED__",
            "postprocess": {"enabled": False},
        },
        Accounts.single(fake, env="TEST_KEY"),
        "prompt",
    )

    # Chunk 0 has no source text and is dropped after being locked. Without a
    # refill the file would carry a single request instead of the configured 2.
    assert worker.run_submission_cycle(datetime.date(2026, 7, 18)) == 2

    input_file = next(
        record for record in fake._files.values() if record["kind"] == "input"
    )
    assert len(input_file["lines"]) == 2
    with db.get_session() as session:
        chunks = session.query(Chunk).order_by(Chunk.chunk_idx).all()
        assert [chunk.status for chunk in chunks] == [
            ChunkStatus.FAILED,
            ChunkStatus.SUBMITTED,
            ChunkStatus.SUBMITTED,
            ChunkStatus.PENDING,
        ]


def test_submission_refills_slots_dropped_by_cache_hits(tmp_path):
    """Reuse hits found after locking free a slot that must be re-locked."""
    import datetime

    from tests.fakes import FakeOpenAIMessageBatch
    from translate_accounts import Accounts
    from worker_extractor import ExtractorWorker

    sources = ["Shared prose.", "Beta prose.", "Gamma prose.", "Delta prose."]
    db, _document_id, chunks_dir = _fill_journey_db(
        tmp_path, sources, [en_dedup_hash(text) for text in sources]
    )
    # A completed row in another document makes chunk 0 a reuse hit. The reuse
    # pre-pass is disabled here so the hit surfaces inside the locking loop.
    with db.get_session() as session:
        other = Document(rel_path="physics/other.pdf", sha256="e" * 64, domain="Physics")
        session.add(other)
        session.flush()
        session.add(
            Chunk(
                document_id=other.id,
                chunk_idx=0,
                domain="Physics",
                approved=True,
                status=ChunkStatus.DONE,
                fa_text="نثر مشترک.",
                source_hash=en_dedup_hash("Shared prose."),
            )
        )
        session.commit()

    batches_dir = tmp_path / "batches"
    batches_dir.mkdir()
    fake = FakeOpenAIMessageBatch()
    worker = ExtractorWorker(
        db,
        {
            "chunks_per_batch_file": 2,
            "batches_dir": str(batches_dir),
            "chunks_dir": str(chunks_dir),
            "llm": {"model": "gpt-4o-mini"},
            "fail_key": "__TRANSLATION_FAILED__",
            "postprocess": {"enabled": False},
        },
        Accounts.single(fake, env="TEST_KEY"),
        "prompt",
    )
    worker._apply_completed_reuses = lambda **_kwargs: 0

    assert worker.run_submission_cycle(datetime.date(2026, 7, 18)) == 2

    input_file = next(
        record for record in fake._files.values() if record["kind"] == "input"
    )
    assert len(input_file["lines"]) == 2


def test_split_into_chunks_survives_c0_numbered_list_corruption():
    noisy_paragraph = "Here is some lead text that runs for a while to exceed max_chars.\n" + (
        "Item \x1d78. Some important text following item. "
        "Item \x1c8. Another piece of text. "
        "Item \x1e3. Final piece of text. "
    ) * 30
    chunks = split_into_chunks(noisy_paragraph, 300)
    assert len(chunks) > 1
    assert any("Item" in c for c in chunks)


def test_pdf_ingester_quarantines_on_unexpected_split_error(tmp_path):
    pdf = tmp_path / "corrupt_split.pdf"
    pdf.write_bytes(b"%PDF-1.4 mock")

    db = FakeDB()
    worker = PdfIngesterWorker(
        db,
        {"max_chars": 3000, "chunks_dir": str(tmp_path / "chunks")},
        {"input_root": str(tmp_path), "domain_dirs": {"physics": "Physics"}},
    )

    from extractors import ExtractResult
    worker._extract_with_fallback = lambda p: (ExtractResult("A" * 500, 2, False), 0.0, False)

    class BrokenExecutor:
        def submit(self, fn, *args):
            raise RuntimeError("unexpected splitting explosion")

    worker._ingest_one("physics/corrupt_split.pdf", str(pdf), "Physics", BrokenExecutor())

    with db.get_session() as session:
        doc = session.query(Document).filter_by(rel_path="physics/corrupt_split.pdf").one()
        assert doc.status == DocumentStatus.QUARANTINED
        assert "split_error" in doc.quarantine_reason
