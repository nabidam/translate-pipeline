"""Tests for the non-batch ``normal`` chat-completions backend."""

import json
import os
import sys
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from chunk_cache import cache_path
from models import Base, Chunk, ChunkStatus, Document
from normal_translator import (
    NormalConfig,
    NormalTranslator,
    build_normal_request,
    translate_normal_request,
)
from translate_accounts import AccountPool, Accounts
from translate_batch import build_batch_line, prepare_protected_batch_line
from worker_extractor import ExtractorWorker


class FakeCompletions:
    def __init__(self, fn):
        self._fn = fn
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        content = self._fn(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
            usage=SimpleNamespace(
                prompt_tokens=10,
                completion_tokens=5,
                total_tokens=15,
            ),
        )


def _client(fn):
    return SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions(fn)))


def _fa_from_target(kwargs):
    payload = json.loads(kwargs["messages"][1]["content"])
    return json.dumps({"fa": f"ترجمه: {payload['target']}"}, ensure_ascii=False)


def test_normal_request_matches_plain_batch_line():
    request = build_normal_request(
        7,
        "5",
        3,
        "Hello world.",
        "test-model",
        "system prompt",
        math_protection=False,
    )
    expected = build_batch_line(
        "5", 3, "Hello world.", "test-model", "system prompt"
    )
    assert request.line == expected
    assert request.protection_mode == "plain"
    assert request.manifest is None


def test_normal_request_matches_protected_batch_line():
    source = r"The relation is \(E = mc^2\)."
    request = build_normal_request(
        7,
        "5",
        3,
        source,
        "test-model",
        "system prompt",
        math_protection=True,
    )
    expected = prepare_protected_batch_line(
        "5", 3, source, "test-model", "system prompt"
    )
    assert request.line == expected.line
    assert request.protection_mode == "protected"
    assert request.manifest is not None


def test_translate_sends_exact_batch_body_and_restores_math():
    source = r"The relation is \(E = mc^2\)."
    request = build_normal_request(
        7,
        "5",
        3,
        source,
        "test-model",
        "system prompt",
        math_protection=True,
    )
    placeholder = next(
        span.placeholder for span in request.manifest.spans
    )

    def respond(kwargs):
        return json.dumps({"fa": f"رابطه {placeholder} است."}, ensure_ascii=False)

    client = _client(respond)
    result = translate_normal_request(client, request)

    assert result.success
    assert result.fa_text == r"رابطه \(E = mc^2\) است."
    assert client.chat.completions.calls == [request.line["body"]]


def test_translate_accepts_inline_reorder_only_when_requested():
    source = r"Le rapport est $a$ et $b$ ici."
    opt_in = build_normal_request(
        7,
        "5",
        3,
        source,
        "test-model",
        "system prompt",
        math_protection=True,
        allow_reorder=True,
    )
    assert opt_in.allow_reorder is True
    first, second = (span.placeholder for span in opt_in.manifest.spans)

    def respond(kwargs):
        return json.dumps({"fa": f"نسبت {second} و {first} است."}, ensure_ascii=False)

    client = _client(respond)
    result = translate_normal_request(client, opt_in)
    assert result.success
    assert result.fa_text == "نسبت $b$ و $a$ است."

    strict = build_normal_request(
        7,
        "5",
        3,
        source,
        "test-model",
        "system prompt",
        math_protection=True,
    )
    strict_result = translate_normal_request(_client(respond), strict)
    assert not strict_result.success
    assert strict_result.error_reason == "placeholder_reordered"


def test_translate_rejects_corrupted_placeholder():
    source = r"The relation is \(E = mc^2\)."
    request = build_normal_request(
        7,
        "5",
        3,
        source,
        "test-model",
        "system prompt",
        math_protection=True,
    )
    client = _client(lambda kwargs: '{"fa": "رابطه __CORRUPT__ است."}')
    result = translate_normal_request(client, request)

    assert not result.success
    assert result.error_reason == "placeholder_missing"


def test_translate_many_preserves_order_with_workers():
    translator = NormalTranslator(
        _client(_fa_from_target),
        NormalConfig(workers=3, batch_size=10),
    )
    requests = [
        build_normal_request(
            i,
            str(i),
            0,
            f"text_{i}",
            "test-model",
            "system prompt",
            math_protection=False,
        )
        for i in range(5)
    ]
    results = translator.translate_many(requests)

    assert [r.chunk_id for r in results] == list(range(5))
    assert [r.fa_text for r in results] == [f"ترجمه: text_{i}" for i in range(5)]


def test_normal_config_parses_extra_body():
    config = NormalConfig.from_dict(
        {"workers": "3", "extra_body": {"reasoning_effort": "none"}}
    )

    assert config.workers == 3
    assert config.extra_body == {"reasoning_effort": "none"}


def test_normal_config_ignores_non_mapping_extra_body():
    assert NormalConfig.from_dict({"extra_body": "none"}).extra_body == {}
    assert NormalConfig.from_dict({}).extra_body == {}


def test_extra_body_is_forwarded_without_touching_body():
    request = build_normal_request(
        7,
        "5",
        3,
        "Hello world.",
        "test-model",
        "system prompt",
        math_protection=False,
    )
    client = _client(_fa_from_target)

    result = translate_normal_request(
        client, request, extra_body={"reasoning_effort": "none"}
    )

    assert result.success
    sent = client.chat.completions.calls[0]
    assert sent["extra_body"] == {"reasoning_effort": "none"}
    # Base fields still come from the exact batch-line body.
    assert sent["model"] == request.line["body"]["model"]
    assert sent["messages"] == request.line["body"]["messages"]


def test_translator_sends_configured_extra_body():
    client = _client(_fa_from_target)
    translator = NormalTranslator(
        client,
        NormalConfig(workers=1, extra_body={"reasoning_effort": "none"}),
    )
    request = build_normal_request(
        7,
        "5",
        3,
        "Hello world.",
        "test-model",
        "system prompt",
        math_protection=False,
    )

    result = translator.translate(request)

    assert result.success
    assert client.chat.completions.calls[0]["extra_body"] == {
        "reasoning_effort": "none"
    }


class FakeDB:
    def __init__(self):
        self.engine = create_engine("sqlite://")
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


def test_extractor_normal_cycle_success(tmp_path):
    db = FakeDB()
    chunks_dir = str(tmp_path / "chunks")
    os.makedirs(chunks_dir, exist_ok=True)

    today = datetime.now(UTC).date()
    with db.get_session() as session:
        session.add(
            Document(id=1, rel_path="physics/doc1.pdf", sha256="abc", domain="Physics")
        )
        session.add_all(
            [
                Chunk(
                    id=101,
                    document_id=1,
                    chunk_idx=0,
                    domain="Physics",
                    status=ChunkStatus.PENDING,
                    approved=True,
                ),
                Chunk(
                    id=102,
                    document_id=1,
                    chunk_idx=1,
                    domain="Physics",
                    status=ChunkStatus.PENDING,
                    approved=True,
                ),
            ]
        )
        session.commit()

    with open(cache_path(chunks_dir, 1), "w", encoding="utf-8") as f:
        f.write(
            json.dumps(
                {"corpus_id": "1", "chunks": ["First sentence.", "Second sentence."]}
            )
            + "\n"
        )

    cfg = {
        "backend": "normal",
        "chunks_dir": chunks_dir,
        "batches_dir": str(tmp_path / "batches"),
        "fail_key": "__TRANSLATION_FAILED__",
        "chunks_per_batch_file": 10,
        "max_chunk_retries": 3,
        "math_protection": {"enabled": False, "contract_version": 1},
        "llm": {"model": "test-model", "disabled_keys": []},
        "normal": {"workers": 2, "batch_size": 10},
        "postprocess": {"enabled": False},
    }
    accounts = Accounts(
        {"acct0": _client(_fa_from_target)},
        AccountPool(["acct0"]),
    )
    worker = ExtractorWorker(db, cfg, accounts, "system prompt")
    processed = worker.run_submission_cycle(today)

    assert processed == 2
    with db.get_session() as session:
        first = session.get(Chunk, 101)
        second = session.get(Chunk, 102)
        assert first.status == ChunkStatus.DONE
        assert first.fa_text == "ترجمه: First sentence."
        assert second.status == ChunkStatus.DONE
        assert second.fa_text == "ترجمه: Second sentence."

    audit_files = os.listdir(str(tmp_path / "batches"))
    assert len(audit_files) == 1
    assert audit_files[0].startswith("normal_")
    with open(
        os.path.join(str(tmp_path / "batches"), audit_files[0]), encoding="utf-8"
    ) as f:
        first_line = json.loads(f.readline())
    assert first_line["body"]["model"] == "test-model"


@patch("normal_translator.translate_normal_request")
def test_extractor_normal_cycle_retries_failed_chunk(mock_translate, tmp_path):
    from normal_translator import NormalTranslationResult

    mock_translate.return_value = NormalTranslationResult(
        chunk_id=101,
        success=False,
        error_reason="provider_output_invalid",
    )
    db = FakeDB()
    chunks_dir = str(tmp_path / "chunks")
    os.makedirs(chunks_dir, exist_ok=True)
    with db.get_session() as session:
        session.add(
            Document(id=1, rel_path="physics/doc1.pdf", sha256="abc", domain="Physics")
        )
        session.add(
            Chunk(
                id=101,
                document_id=1,
                chunk_idx=0,
                domain="Physics",
                status=ChunkStatus.PENDING,
                approved=True,
            )
        )
        session.commit()
    with open(cache_path(chunks_dir, 1), "w", encoding="utf-8") as f:
        f.write(json.dumps({"corpus_id": "1", "chunks": ["Text."]}) + "\n")

    cfg = {
        "backend": "normal",
        "chunks_dir": chunks_dir,
        "batches_dir": str(tmp_path / "batches"),
        "fail_key": "__TRANSLATION_FAILED__",
        "max_chunk_retries": 3,
        "math_protection": {"enabled": False, "contract_version": 1},
        "llm": {"model": "test-model", "disabled_keys": []},
        "normal": {"workers": 1, "batch_size": 10},
        "postprocess": {"enabled": False},
    }
    worker = ExtractorWorker(
        db,
        cfg,
        Accounts({"acct0": _client(lambda kwargs: "{}")}, AccountPool(["acct0"])),
        "system prompt",
    )
    worker.run_submission_cycle(datetime.now(UTC).date())

    with db.get_session() as session:
        chunk = session.get(Chunk, 101)
        assert chunk.status == ChunkStatus.PENDING
        assert chunk.attempts == 1


@patch("worker_extractor.NormalTranslator.translate_many", return_value=[])
def test_extractor_normal_cycle_missing_result_is_a_failed_attempt(
    mock_translate, tmp_path
):
    db = FakeDB()
    chunks_dir = str(tmp_path / "chunks")
    os.makedirs(chunks_dir, exist_ok=True)
    with db.get_session() as session:
        session.add(
            Document(id=1, rel_path="physics/doc1.pdf", sha256="abc", domain="Physics")
        )
        session.add(
            Chunk(
                id=101,
                document_id=1,
                chunk_idx=0,
                domain="Physics",
                status=ChunkStatus.PENDING,
                approved=True,
            )
        )
        session.commit()
    with open(cache_path(chunks_dir, 1), "w", encoding="utf-8") as f:
        f.write(json.dumps({"corpus_id": "1", "chunks": ["Text."]}) + "\n")

    cfg = {
        "backend": "normal",
        "chunks_dir": chunks_dir,
        "batches_dir": str(tmp_path / "batches"),
        "fail_key": "__TRANSLATION_FAILED__",
        "max_chunk_retries": 3,
        "math_protection": {"enabled": False, "contract_version": 1},
        "llm": {"model": "test-model", "disabled_keys": []},
        "normal": {"workers": 1, "batch_size": 10},
        "postprocess": {"enabled": False},
    }
    worker = ExtractorWorker(
        db,
        cfg,
        Accounts({"acct0": _client(lambda kwargs: "{}")}, AccountPool(["acct0"])),
        "system prompt",
    )
    worker.run_submission_cycle(datetime.now(UTC).date())

    mock_translate.assert_called_once()
    with db.get_session() as session:
        chunk = session.get(Chunk, 101)
        assert chunk.status == ChunkStatus.PENDING
        assert chunk.attempts == 1


def test_normal_cycle_releases_chunks_stranded_in_submitting(tmp_path):
    """A row a previous cycle left in SUBMITTING must not be stranded forever.

    Regression for zh_books_pipeline 2026-12-14: a cycle logged "finished" while
    500 approved rows stayed SUBMITTING, and every later cycle settled only its
    own set, so those chunks were never translated (lock_pending_chunks only
    picks PENDING).
    """
    db = FakeDB()
    chunks_dir = str(tmp_path / "chunks")
    os.makedirs(chunks_dir, exist_ok=True)
    with db.get_session() as session:
        session.add(
            Document(id=1, rel_path="physics/doc1.pdf", sha256="abc", domain="Physics")
        )
        session.add_all(
            [
                Chunk(
                    id=101,
                    document_id=1,
                    chunk_idx=0,
                    domain="Physics",
                    status=ChunkStatus.SUBMITTING,
                    approved=True,
                ),
                Chunk(
                    id=102,
                    document_id=1,
                    chunk_idx=1,
                    domain="Physics",
                    status=ChunkStatus.PENDING,
                    approved=True,
                ),
            ]
        )
        session.commit()

    with open(cache_path(chunks_dir, 1), "w", encoding="utf-8") as f:
        f.write(
            json.dumps(
                {"corpus_id": "1", "chunks": ["First sentence.", "Second sentence."]}
            )
            + "\n"
        )

    cfg = {
        "backend": "normal",
        "chunks_dir": chunks_dir,
        "batches_dir": str(tmp_path / "batches"),
        "fail_key": "__TRANSLATION_FAILED__",
        "chunks_per_batch_file": 10,
        "max_chunk_retries": 3,
        "math_protection": {"enabled": False, "contract_version": 1},
        "llm": {"model": "test-model", "disabled_keys": []},
        "normal": {"workers": 2, "batch_size": 10},
        "postprocess": {"enabled": False},
    }
    worker = ExtractorWorker(
        db,
        cfg,
        Accounts({"acct0": _client(_fa_from_target)}, AccountPool(["acct0"])),
        "system prompt",
    )

    processed = worker.run_submission_cycle(datetime.now(UTC).date())

    assert processed == 2
    with db.get_session() as session:
        stranded = session.get(Chunk, 101)
        assert stranded.status == ChunkStatus.DONE
        assert stranded.fa_text == "ترجمه: First sentence."
        assert session.get(Chunk, 102).status == ChunkStatus.DONE


def test_release_abandoned_locks_is_idempotent(tmp_path):
    db = FakeDB()
    with db.get_session() as session:
        session.add(
            Document(id=1, rel_path="physics/doc1.pdf", sha256="abc", domain="Physics")
        )
        session.add(
            Chunk(
                id=201,
                document_id=1,
                chunk_idx=0,
                domain="Physics",
                status=ChunkStatus.SUBMITTING,
                approved=True,
            )
        )
        session.commit()

    worker = ExtractorWorker(db, {"backend": "normal"}, None, "prompt")
    worker._release_abandoned_locks("Normal")
    worker._release_abandoned_locks("Normal")

    with db.get_session() as session:
        assert session.get(Chunk, 201).status == ChunkStatus.PENDING
