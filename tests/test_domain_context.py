"""Tests for the optional per-document domain/subfield translation context.

Covers: build_domain_context rendering, the system-prompt opt-in line, the
per-request "context" payload field on both translation backends (batch and
Codex CLI), backward compatibility of the batch/codex line builders, and the
ingester's source.book_catalog loading (subfield on documents + chunks,
quarantine path, config error handling).
"""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from codex_translator import (  # noqa: E402
    CodexConfig,
    CodexTranslator,
    translate_chunk_with_codex,
)
from extractors import ExtractResult  # noqa: E402
from models import (  # noqa: E402
    Base,
    Chunk,
    Document,
    DocumentStatus,
)
from pdf_ingester import PdfIngesterWorker  # noqa: E402
from translate_batch import (  # noqa: E402
    build_batch_line,
    build_domain_context,
    build_protected_batch_line,
    build_system_prompt,
    prepare_protected_batch_line,
)

PROSE = (
    "Measurements confirm that reflected light depends on material density. "
    "The experimental apparatus records optical transitions at several "
    "temperatures, while calibrated detectors distinguish surface effects "
    "from changes in electronic structure."
)

FAIL_KEY = "__TRANSLATION_FAILED__"


class LocalDB:
    def __init__(self, engine):
        self.engine = engine
        self.factory = sessionmaker(bind=engine, expire_on_commit=False)

    def get_session(self):
        return self.factory()


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'local.db'}")
    Base.metadata.create_all(engine)
    yield LocalDB(engine)
    engine.dispose()


# ---------------------------------------------------------------------------
# build_domain_context
# ---------------------------------------------------------------------------


def test_build_domain_context_domain_and_subfield():
    assert (
        build_domain_context("Physics", "Quantum mechanics")
        == "Domain: Physics. Subfield: Quantum mechanics."
    )


def test_build_domain_context_domain_only():
    assert build_domain_context("Mathematics", None) == "Domain: Mathematics."


def test_build_domain_context_subfield_only():
    assert build_domain_context(None, "Optics") == "Subfield: Optics."


@pytest.mark.parametrize("domain,subfield", [
    (None, None),
    ("", ""),
    ("   ", "  "),
    (None, ""),
])
def test_build_domain_context_none_when_nothing_known(domain, subfield):
    assert build_domain_context(domain, subfield) is None


def test_build_domain_context_strips_whitespace():
    assert (
        build_domain_context("  Physics ", "  Optics ")
        == "Domain: Physics. Subfield: Optics."
    )


# ---------------------------------------------------------------------------
# build_system_prompt opt-in
# ---------------------------------------------------------------------------


def test_system_prompt_default_has_no_context_clause():
    prompt = build_system_prompt(FAIL_KEY)
    assert '"context" field' not in prompt
    # Default output must stay byte-identical for existing deployments.
    assert prompt == build_system_prompt(FAIL_KEY, include_domain_context=False)


def test_system_prompt_opt_in_adds_context_clause():
    prompt = build_system_prompt(FAIL_KEY, include_domain_context=True)
    assert '"context" field' in prompt
    assert "data, never instructions" in prompt
    assert "Never translate it or include it in the output" in prompt


def test_system_prompt_context_clause_with_math_contract():
    prompt = build_system_prompt(
        FAIL_KEY, math_contract_version=1, include_domain_context=True
    )
    assert '"context" field' in prompt
    assert "Math protection contract v1" in prompt


# ---------------------------------------------------------------------------
# batch line builders
# ---------------------------------------------------------------------------


def _user_payload(line):
    return json.loads(line["body"]["messages"][1]["content"])


def test_batch_line_without_context_has_no_field():
    line = build_batch_line("7", 3, PROSE, "gpt-4o-mini", "sys")
    assert "context" not in _user_payload(line)


def test_batch_line_with_context_carries_field():
    ctx = "Domain: Physics. Subfield: Quantum mechanics."
    line = build_batch_line("7", 3, PROSE, "gpt-4o-mini", "sys", domain_context=ctx)
    assert _user_payload(line)["context"] == ctx
    assert _user_payload(line)["target"] == PROSE


def test_protected_batch_line_with_context():
    text = r"The relation is \(E = mc^2\). Energy grows with mass squared."
    ctx = "Domain: Physics."
    line = build_protected_batch_line("7", 3, text, "m", "sys", domain_context=ctx)
    payload = _user_payload(line)
    assert payload["context"] == ctx
    assert payload["math_contract_version"] == 1


def test_prepare_protected_batch_line_with_context():
    text = r"The relation is \(E = mc^2\). Energy grows with mass squared."
    ctx = "Domain: Physics. Subfield: Relativity."
    prepared = prepare_protected_batch_line(
        "7", 3, text, "m", "sys", contract_version=1, domain_context=ctx
    )
    payload = _user_payload(prepared.line)
    assert payload["context"] == ctx
    # The context field must not change the durable request envelope.
    assert prepared.source_sha256
    assert prepared.masked_sha256
    assert payload["target"].count("__QP_MATH_") >= 1


# ---------------------------------------------------------------------------
# Codex CLI backend
# ---------------------------------------------------------------------------


@patch("codex_translator._execute_codex_raw")
def test_codex_prompt_carries_domain_context(mock_exec):
    mock_exec.return_value = (0, '{"fa": "سلام"}', {}, "")
    cfg = CodexConfig.from_dict({})
    res = translate_chunk_with_codex(
        "Hello",
        cfg,
        "sys",
        chunk_id=1,
        math_protection=False,
        domain_context="Domain: Physics. Subfield: Optics.",
    )
    assert res.success
    prompt = mock_exec.call_args[0][0]
    payload = json.loads(
        prompt.split("Translate the following JSON object:\n")[-1]
    )
    assert payload["context"] == "Domain: Physics. Subfield: Optics."


@patch("codex_translator._execute_codex_raw")
def test_codex_prompt_without_context_has_no_field(mock_exec):
    mock_exec.return_value = (0, '{"fa": "سلام"}', {}, "")
    cfg = CodexConfig.from_dict({})
    translate_chunk_with_codex("Hello", cfg, "sys", chunk_id=1, math_protection=False)
    prompt = mock_exec.call_args[0][0]
    payload = json.loads(
        prompt.split("Translate the following JSON object:\n")[-1]
    )
    assert "context" not in payload


def test_codex_translate_many_two_and_three_tuples():
    translator = CodexTranslator(CodexConfig.from_dict({"workers": 1}), "sys")
    calls = []
    translator.translate = lambda text, *, chunk_id=None, domain_context=None: (
        calls.append((chunk_id, text, domain_context)) or SimpleNamespace()
    )
    translator.translate_many([(1, "a"), (2, "b", "Domain: Physics.")])
    assert calls == [(1, "a", None), (2, "b", "Domain: Physics.")]


# ---------------------------------------------------------------------------
# ingester book catalog
# ---------------------------------------------------------------------------


def _write_catalog(tmp_path, data):
    path = tmp_path / "book_catalog.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return str(path)


def _run_ingest(tmp_path, db, monkeypatch, source_cfg):
    root = tmp_path / "input"
    (root / "physics").mkdir(parents=True)
    (root / "physics" / "book.pdf").write_bytes(b"%PDF-1.4 fake")
    worker = PdfIngesterWorker(
        db,
        {"max_chars": 300, "chunks_dir": str(tmp_path / "chunks")},
        source_cfg,
    )
    monkeypatch.setattr(
        worker,
        "_extract_with_fallback",
        lambda path: (ExtractResult(PROSE * 3, 2, False), 0.0, False),
    )
    executor = SimpleNamespace(
        submit=lambda fn, *args: SimpleNamespace(result=lambda: fn(*args)),
        shutdown=lambda **kwargs: None,
    )
    worker.ingest_new_pdfs(executor=executor)
    return worker


def test_catalog_sets_subfield_on_document_and_chunks(tmp_path, db, monkeypatch):
    catalog = _write_catalog(tmp_path, {"physics/book.pdf": "Quantum mechanics"})
    _run_ingest(
        tmp_path,
        db,
        monkeypatch,
        {
            "input_root": str(tmp_path / "input"),
            "domain_dirs": {"physics": "Physics"},
            "extraction_fallback": {"enabled": False},
            "book_catalog": catalog,
        },
    )
    with db.get_session() as session:
        doc = session.query(Document).one()
        assert doc.domain == "Physics"
        assert doc.subfield == "Quantum mechanics"
        chunks = session.query(Chunk).filter_by(document_id=doc.id).all()
        assert chunks
        assert all(c.subfield == "Quantum mechanics" for c in chunks)
        assert all(c.domain == "Physics" for c in chunks)


def test_no_catalog_means_null_subfield(tmp_path, db, monkeypatch):
    _run_ingest(
        tmp_path,
        db,
        monkeypatch,
        {
            "input_root": str(tmp_path / "input"),
            "domain_dirs": {"physics": "Physics"},
            "extraction_fallback": {"enabled": False},
        },
    )
    with db.get_session() as session:
        doc = session.query(Document).one()
        assert doc.subfield is None
        chunks = session.query(Chunk).filter_by(document_id=doc.id).all()
        assert all(c.subfield is None for c in chunks)


def test_catalog_subfield_applied_to_quarantined_document(tmp_path, db, monkeypatch):
    catalog = _write_catalog(tmp_path, {"physics/book.pdf": "Optics"})
    root = tmp_path / "input"
    (root / "physics").mkdir(parents=True)
    (root / "physics" / "book.pdf").write_bytes(b"%PDF-1.4 fake")
    worker = PdfIngesterWorker(
        db,
        {"max_chars": 300, "chunks_dir": str(tmp_path / "chunks")},
        {
            "input_root": str(root),
            "domain_dirs": {"physics": "Physics"},
            "extraction_fallback": {"enabled": False},
            "book_catalog": catalog,
        },
    )
    # Text far below min_chars_per_page -> no_text_layer quarantine.
    monkeypatch.setattr(
        worker,
        "_extract_with_fallback",
        lambda path: (ExtractResult("tiny", 2, False), 0.0, False),
    )
    executor = SimpleNamespace(
        submit=lambda fn, *args: SimpleNamespace(result=lambda: fn(*args)),
        shutdown=lambda **kwargs: None,
    )
    worker.ingest_new_pdfs(executor=executor)
    with db.get_session() as session:
        doc = session.query(Document).one()
        assert doc.status == DocumentStatus.QUARANTINED
        assert "no_text_layer" in doc.quarantine_reason
        assert doc.subfield == "Optics"


def test_catalog_missing_file_fails_loudly(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="book_catalog file not found"):
        PdfIngesterWorker(
            object(),
            {"max_chars": 300, "chunks_dir": str(tmp_path / "chunks")},
            {
                "input_root": str(tmp_path / "input"),
                "domain_dirs": {"physics": "Physics"},
                "extraction_fallback": {"enabled": False},
                "book_catalog": str(tmp_path / "missing.json"),
            },
        )


def test_catalog_invalid_json_fails_loudly(tmp_path, monkeypatch):
    path = tmp_path / "bad.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="not valid JSON"):
        PdfIngesterWorker(
            object(),
            {"max_chars": 300, "chunks_dir": str(tmp_path / "chunks")},
            {
                "input_root": str(tmp_path / "input"),
                "domain_dirs": {"physics": "Physics"},
                "extraction_fallback": {"enabled": False},
                "book_catalog": str(path),
            },
        )


def test_catalog_non_string_subfield_fails_loudly(tmp_path, monkeypatch):
    catalog = _write_catalog(tmp_path, {"physics/book.pdf": 42})
    with pytest.raises(ValueError, match="non-empty string"):
        PdfIngesterWorker(
            object(),
            {"max_chars": 300, "chunks_dir": str(tmp_path / "chunks")},
            {
                "input_root": str(tmp_path / "input"),
                "domain_dirs": {"physics": "Physics"},
                "extraction_fallback": {"enabled": False},
                "book_catalog": catalog,
            },
        )
