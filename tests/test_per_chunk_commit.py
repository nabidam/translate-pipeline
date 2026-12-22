"""Per-result commits: one slow request must not hold the whole batch.

Measured on `fr_papers_pipeline` (2026-12-22): a 500-chunk cycle committed 16
chunks in an hour while 15 workers sat idle, because `translate_many()` returned
one list and the only write happened after the slowest request. These tests pin
the two halves of the fix: `on_result` fires in completion order, and the DB is
written per result, so a hung request costs its own row and nothing else.
"""

import json
import os
import threading
import time
from datetime import UTC, datetime

from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from chunk_cache import cache_path
from models import Base, Chunk, ChunkStatus, Document
from normal_translator import (
    NormalConfig,
    NormalRequest,
    NormalTranslationResult,
    NormalTranslator,
)
from translate_accounts import AccountPool, Accounts
from worker_extractor import ExtractorWorker


class NullClient:
    """Stands in for the OpenAI client; the patched translate never uses it."""


def _request(chunk_id):
    return NormalRequest(
        chunk_id=chunk_id,
        source_text=f"text {chunk_id}",
        line={"custom_id": str(chunk_id), "body": {}},
        protection_mode="plain",
        manifest=None,
    )


def _ok(chunk_id):
    return NormalTranslationResult(
        chunk_id=chunk_id,
        source_text=f"text {chunk_id}",
        success=True,
        fa_text=f"fa {chunk_id}",
    )


def test_on_result_fires_as_each_request_completes():
    """A slow first request must not delay the others' callbacks."""
    translator = NormalTranslator(NullClient(), NormalConfig(workers=4))
    release = threading.Event()
    seen = []
    seen_lock = threading.Lock()

    def fake_translate(request):
        if request.chunk_id == 1:
            release.wait(timeout=10)
        return _ok(request.chunk_id)

    def on_result(result):
        with seen_lock:
            seen.append(result.chunk_id)

    translator.translate = fake_translate
    worker = threading.Thread(
        target=translator.translate_many,
        args=([_request(i) for i in range(1, 5)], on_result),
    )
    worker.start()
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with seen_lock:
                if len(seen) >= 3:
                    break
            time.sleep(0.01)
        with seen_lock:
            committed_while_hung = list(seen)
    finally:
        release.set()
        worker.join(timeout=10)

    assert not worker.is_alive()
    assert sorted(committed_while_hung) == [2, 3, 4]


def test_translate_many_still_returns_input_order():
    translator = NormalTranslator(NullClient(), NormalConfig(workers=4))
    translator.translate = lambda request: (
        time.sleep(0.02 * (5 - request.chunk_id)) or _ok(request.chunk_id)
    )

    results = translator.translate_many([_request(i) for i in range(1, 5)])

    assert [r.chunk_id for r in results] == [1, 2, 3, 4]


def test_on_result_is_called_for_the_single_request_path():
    translator = NormalTranslator(NullClient(), NormalConfig(workers=1))
    translator.translate = lambda request: _ok(request.chunk_id)
    seen = []

    translator.translate_many([_request(9)], on_result=seen.append)

    assert [r.chunk_id for r in seen] == [9]


class FileDB:
    """File-backed SQLite so another thread sees committed rows.

    `sqlite://` (in-memory) hands each thread its own database, which would hide
    exactly the property under test.
    """

    def __init__(self, path):
        self.engine = create_engine(
            f"sqlite:///{path}", poolclass=NullPool, connect_args={"timeout": 15}
        )
        Base.metadata.create_all(self.engine)
        self._factory = sessionmaker(bind=self.engine, expire_on_commit=False)

    def get_session(self):
        return self._factory()

    def lock_pending_chunks(self, limit=10, excluded_domains=None):
        with self.get_session() as session:
            chunks = (
                session.query(Chunk)
                .filter(Chunk.status == ChunkStatus.PENDING, Chunk.approved.is_(True))
                .limit(limit)
                .all()
            )
            for c in chunks:
                c.status = ChunkStatus.SUBMITTING
            session.commit()
            return chunks


def _seed(tmp_path, count):
    chunks_dir = str(tmp_path / "chunks")
    os.makedirs(chunks_dir, exist_ok=True)
    db = FileDB(tmp_path / "hang.db")
    with db.get_session() as session:
        session.add(
            Document(id=1, rel_path="physics/doc1.pdf", sha256="abc", domain="Physics")
        )
        session.add_all(
            [
                Chunk(
                    id=100 + i,
                    document_id=1,
                    chunk_idx=i,
                    domain="Physics",
                    status=ChunkStatus.PENDING,
                    approved=True,
                )
                for i in range(count)
            ]
        )
        session.commit()
    with open(cache_path(chunks_dir, 1), "w", encoding="utf-8") as f:
        f.write(
            json.dumps(
                {
                    "corpus_id": "1",
                    "chunks": [f"Text number {i}." for i in range(count)],
                }
            )
            + "\n"
        )
    cfg = {
        "backend": "normal",
        "chunks_dir": chunks_dir,
        "batches_dir": str(tmp_path / "batches"),
        "fail_key": "__TRANSLATION_FAILED__",
        "max_chunk_retries": 3,
        "math_protection": {"enabled": False, "contract_version": 1},
        "llm": {"model": "test-model", "disabled_keys": []},
        "normal": {"workers": 4, "batch_size": 20},
        "postprocess": {"enabled": False},
    }
    accounts = Accounts({"acct0": NullClient()}, AccountPool(["acct0"]))
    return db, ExtractorWorker(db, cfg, accounts, "system prompt")


def _done_ids(db):
    with db.get_session() as session:
        return {
            c.id for c in session.query(Chunk).filter(Chunk.status == ChunkStatus.DONE)
        }


def test_one_hung_request_does_not_hold_the_batch(tmp_path, monkeypatch):
    """Acceptance for Phase 6 T2: >=95% of the batch lands while one hangs."""
    hung_id, total = 102, 8
    db, worker = _seed(tmp_path, total)
    release = threading.Event()

    def fake_translate(client, request, **kwargs):
        if request.chunk_id == hung_id:
            release.wait(timeout=10)
        return _ok(request.chunk_id)

    monkeypatch.setattr("normal_translator.translate_normal_request", fake_translate)

    cycle = threading.Thread(
        target=worker.run_submission_cycle, args=(datetime.now(UTC).date(),)
    )
    cycle.start()
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                done = _done_ids(db)
            except OperationalError:  # sqlite write lock held by the committer
                done = set()
            if len(done) >= total - 1:
                break
            time.sleep(0.02)
        committed_while_hung = _done_ids(db)
        still_running = cycle.is_alive()
    finally:
        release.set()
        cycle.join(timeout=15)

    assert not cycle.is_alive()
    # The hung chunk is the only one witheld; the other 7 are in the DB.
    assert len(committed_while_hung) >= int(0.95 * total) - 1
    assert hung_id not in committed_while_hung
    assert still_running, "cycle should still be blocked on the hung request"
    assert _done_ids(db) == {100 + i for i in range(total)}


def test_duplicate_satisfied_by_an_earlier_commit_is_not_recommitted(tmp_path):
    """Idempotency: a duplicate already DONE must not be exported again."""
    from types import SimpleNamespace

    from worker_extractor import en_dedup_hash

    db, worker = _seed(tmp_path, 1)
    source = "Text number 0."
    with db.get_session() as session:
        session.get(Chunk, 100).status = ChunkStatus.SUBMITTING
        session.add(
            Chunk(
                id=200,
                document_id=1,
                chunk_idx=99,
                domain="Physics",
                status=ChunkStatus.DONE,
                approved=True,
                fa_text="fa already",
                source_hash=en_dedup_hash(source),
            )
        )
        session.commit()

    canonical = SimpleNamespace(id=100, document_id=1, chunk_idx=0, domain="Physics")
    duplicate = SimpleNamespace(id=200, document_id=1, chunk_idx=99, domain="Physics")
    sources = {100: source, 200: source}

    export_records = worker._commit_chunk_results(
        chunks=[canonical],
        source_by_chunk_id=sources,
        waiting_by_hash=worker._build_waiting_index(sources, [duplicate]),
        results_by_id={100: _ok(100)},
        label="Normal",
    )

    assert [row["id"] for row in export_records] == ["1:0"]
    with db.get_session() as session:
        assert session.get(Chunk, 200).fa_text == "fa already"
        assert session.get(Chunk, 100).status == ChunkStatus.DONE


def test_per_result_and_batch_commit_agree(tmp_path):
    """Same rows and same exports whether committed in one go or one at a time."""
    db, worker = _seed(tmp_path, 4)
    chunk_stubs = []
    with db.get_session() as session:
        chunk_stubs = session.query(Chunk).order_by(Chunk.id).all()
        for stub in chunk_stubs:
            stub.status = ChunkStatus.SUBMITTING
        session.commit()
    sources = {stub.id: f"Text number {stub.chunk_idx}." for stub in chunk_stubs}

    batch_records = worker._commit_chunk_results(
        chunks=chunk_stubs,
        source_by_chunk_id=sources,
        waiting_by_hash=worker._build_waiting_index(sources, []),
        results_by_id={stub.id: _ok(stub.id) for stub in chunk_stubs},
        label="Normal",
    )
    batch_rows = sorted(row["id"] for row in batch_records)

    single_records = []
    for stub in chunk_stubs:
        with db.get_session() as session:
            fresh = session.get(Chunk, stub.id)
            fresh.status = ChunkStatus.SUBMITTING
            fresh.fa_text = None
            session.commit()
    for stub in chunk_stubs:
        worker._commit_chunk_results(
            chunks=[stub],
            source_by_chunk_id=sources,
            waiting_by_hash=worker._build_waiting_index(sources, []),
            results_by_id={stub.id: _ok(stub.id)},
            label="Normal",
            export_records=single_records,
        )

    assert sorted(row["id"] for row in single_records) == batch_rows
    assert len(batch_rows) == 4
