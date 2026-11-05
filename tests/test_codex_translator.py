import os
import sys
import json
import pytest
from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from codex_translator import (
    CodexConfig,
    CodexTranslationResult,
    CodexTranslator,
    map_reasoning_effort,
    translate_chunk_with_codex,
    DEFAULT_PROXY,
    DEFAULT_MODEL,
)
from math_protection import mask, restore


def test_map_reasoning_effort():
    assert map_reasoning_effort("off") == "none"
    assert map_reasoning_effort("none") == "none"
    assert map_reasoning_effort("0") == "none"
    assert map_reasoning_effort("false") == "none"
    assert map_reasoning_effort("disabled") == "none"
    assert map_reasoning_effort(None) == "none"
    assert map_reasoning_effort("") == "none"
    assert map_reasoning_effort("low") == "low"
    assert map_reasoning_effort("minimal") == "minimal"
    assert map_reasoning_effort("medium") == "medium"
    assert map_reasoning_effort("high") == "high"
    assert map_reasoning_effort("xhigh") == "xhigh"
    assert map_reasoning_effort("max") == "max"
    # Unrecognized falls back to low
    assert map_reasoning_effort("ultra_super") == "low"


def test_codex_config_defaults_and_custom():
    cfg = CodexConfig.from_dict({})
    assert cfg.model == DEFAULT_MODEL
    assert cfg.reasoning_effort == "low"
    assert cfg.proxy == DEFAULT_PROXY
    assert cfg.bin_path == "codex"
    assert cfg.timeout == 120.0
    assert cfg.max_retries == 3
    assert cfg.workers == 2
    assert cfg.batch_size == 50

    custom = CodexConfig.from_dict({
        "model": "gpt-6-luna",
        "reasoning_effort": "off",
        "proxy": "http://127.0.0.1:10808",
        "bin_path": "/usr/bin/codex",
        "timeout": 60,
        "max_retries": 2,
        "workers": 4,
        "batch_size": 25,
    })
    assert custom.model == "gpt-6-luna"
    assert custom.reasoning_effort == "off"
    assert custom.proxy == "http://127.0.0.1:10808"
    assert custom.bin_path == "/usr/bin/codex"
    assert custom.timeout == 60.0
    assert custom.max_retries == 2
    assert custom.workers == 4
    assert custom.batch_size == 25


def test_translate_chunk_empty_source():
    cfg = CodexConfig.from_dict({})
    res = translate_chunk_with_codex("", cfg, "prompt")
    assert not res.success
    assert res.error_reason == "empty_source"


@patch("codex_translator._execute_codex_raw")
def test_translate_chunk_with_math_protection_success(mock_exec):
    raw_source = r"The relation is \(E = mc^2\)."
    mask_res = mask(raw_source)
    placeholder = mask_res.manifest.spans[0].placeholder
    simulated_fa = f'{{"fa": "رابطه برابر است با {placeholder}."}}'
    mock_exec.return_value = (0, simulated_fa, {"prompt": 100, "completion": 20, "reasoning": 0}, "")

    cfg = CodexConfig.from_dict({"reasoning_effort": "low"})
    res = translate_chunk_with_codex(
        raw_source,
        cfg,
        "system prompt",
        chunk_id="chunk_1",
        math_protection=True,
    )
    assert res.success
    assert res.chunk_id == "chunk_1"
    assert res.fa_text == r"رابطه برابر است با \(E = mc^2\)."
    assert res.protection_mode == "protected"
    assert res.tokens["prompt"] == 100


@patch("codex_translator._execute_codex_raw")
def test_translate_chunk_retries_on_nonzero_exit(mock_exec):
    mock_exec.side_effect = [
        (1, None, {}, "temporary gateway failure"),
        (0, '{"fa": "سلام دنیا"}', {"prompt": 50, "completion": 10, "reasoning": 0}, ""),
    ]
    cfg = CodexConfig.from_dict({"max_retries": 2})
    res = translate_chunk_with_codex(
        "Hello world",
        cfg,
        "system prompt",
        chunk_id="chunk_2",
        math_protection=False,
    )
    assert res.success
    assert res.fa_text == "سلام دنیا"
    assert mock_exec.call_count == 2


@patch("codex_translator._execute_codex_raw")
def test_translate_chunk_exhausts_retries_on_fatal_failure(mock_exec):
    mock_exec.return_value = (1, None, {}, "persistent error")
    cfg = CodexConfig.from_dict({"max_retries": 2})
    res = translate_chunk_with_codex(
        "Hello world",
        cfg,
        "system prompt",
        chunk_id="chunk_fail",
        math_protection=False,
    )
    assert not res.success
    assert "codex_exit_1" in res.error_reason
    assert mock_exec.call_count == 2


@patch("codex_translator._execute_codex_raw")
def test_translate_chunk_rejects_corrupted_math_placeholder(mock_exec):
    raw_source = r"The relation is \(E = mc^2\)."
    # Corrupt the placeholder (e.g. drop it or alter it)
    mock_exec.return_value = (0, '{"fa": "رابطه برابر است با __CORRUPT__"}', {}, "")

    cfg = CodexConfig.from_dict({})
    res = translate_chunk_with_codex(
        raw_source,
        cfg,
        "system prompt",
        chunk_id="chunk_corrupt",
        math_protection=True,
    )
    assert not res.success
    assert res.error_reason == "placeholder_missing"


@patch("codex_translator._execute_codex_raw")
def test_translate_chunk_handles_fail_key(mock_exec):
    mock_exec.return_value = (0, '{"fa": "__TRANSLATION_FAILED__"}', {}, "")
    cfg = CodexConfig.from_dict({})
    res = translate_chunk_with_codex(
        "random noise",
        cfg,
        "system prompt",
        chunk_id="chunk_fail_key",
        fail_key="__TRANSLATION_FAILED__",
    )
    assert not res.success
    assert res.error_reason == "provider_output_invalid"


@patch("codex_translator._execute_codex_raw")
def test_codex_translator_translate_many_order_preserved(mock_exec):
    def fake_exec(prompt, config, **kwargs):
        # Extract target text from prompt
        payload_start = prompt.rfind('{"target":')
        target = "output"
        if payload_start != -1:
            try:
                data = json.loads(prompt[payload_start:])
                target = data.get("target", "output")
            except Exception:
                pass
        return 0, json.dumps({"fa": f"fa_{target}"}), {"prompt": 10, "completion": 5}, ""

    mock_exec.side_effect = fake_exec
    cfg = CodexConfig.from_dict({"workers": 2})
    translator = CodexTranslator(cfg, "system prompt", math_protection=False)

    items = [(f"id_{i}", f"text_{i}") for i in range(5)]
    results = translator.translate_many(items)

    assert len(results) == 5
    for i in range(5):
        assert results[i].chunk_id == f"id_{i}"
        assert results[i].fa_text == f"fa_text_{i}"
        assert results[i].success


from datetime import datetime, timezone
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from models import Base, Chunk, ChunkStatus, Document, DocumentStatus
from chunk_cache import cache_path
from translate_accounts import Accounts, AccountPool
from worker_extractor import ExtractorWorker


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


@patch("codex_translator._execute_codex_raw")
def test_extractor_worker_codex_cycle_success(mock_exec, tmp_path):
    def fake_exec(prompt, config, **kwargs):
        payload_start = prompt.rfind('{"target":')
        target = "output"
        if payload_start != -1:
            try:
                data = json.loads(prompt[payload_start:])
                target = data.get("target", "output")
            except Exception:
                pass
        return 0, json.dumps({"fa": f"ترجمه: {target}"}), {"prompt": 20, "completion": 10, "reasoning": 0}, ""

    mock_exec.side_effect = fake_exec

    db = FakeDB()
    chunks_dir = str(tmp_path / "chunks")
    os.makedirs(chunks_dir, exist_ok=True)

    today = datetime.now(timezone.utc).date()
    with db.get_session() as session:
        doc = Document(id=1, rel_path="physics/doc1.pdf", sha256="abc", domain="Physics")
        session.add(doc)
        session.flush()

        c1 = Chunk(id=101, document_id=1, chunk_idx=0, domain="Physics", status=ChunkStatus.PENDING, approved=True)
        c2 = Chunk(id=102, document_id=1, chunk_idx=1, domain="Physics", status=ChunkStatus.PENDING, approved=True)
        session.add_all([c1, c2])
        session.commit()

    cache_file = cache_path(chunks_dir, 1)
    with open(cache_file, "w", encoding="utf-8") as f:
        f.write(json.dumps({"corpus_id": "1", "chunks": ["First sentence.", "Second sentence."]}) + "\n")

    cfg = {
        "backend": "codex",
        "chunks_dir": chunks_dir,
        "batches_dir": str(tmp_path / "batches"),
        "fail_key": "__TRANSLATION_FAILED__",
        "max_chars": 4000,
        "chunks_per_batch_file": 10,
        "math_protection": {"enabled": False, "contract_version": 1},
        "codex": {
            "model": "gpt-6-luna",
            "reasoning_effort": "low",
            "batch_size": 10,
            "workers": 2,
        },
    }

    accounts = Accounts({}, AccountPool([]))
    worker = ExtractorWorker(db, cfg, accounts, "system prompt")
    processed = worker.run_submission_cycle(today)

    assert processed == 2
    with db.get_session() as session:
        db_c1 = session.get(Chunk, 101)
        db_c2 = session.get(Chunk, 102)
        assert db_c1.status == ChunkStatus.DONE
        assert db_c1.fa_text == "ترجمه: First sentence."
        assert db_c2.status == ChunkStatus.DONE
        assert db_c2.fa_text == "ترجمه: Second sentence."

