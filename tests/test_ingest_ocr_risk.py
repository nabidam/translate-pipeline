"""Phase 3: OCR `risk` mode at ingestion.

The mode is an addition to `thin_text`, not a replacement. A structurally
broken *digital* document may be sent to OCR, but a document that already has
usable digital text must never be quarantined because OCR or its quality gate
failed: the failure is a vote for the digital arm. Shadow mode runs the same
trigger and OCR arm but keeps digital.
"""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pdf_ingester
from extractors import ExtractResult
from models import Chunk, Document, DocumentStatus
from ocr_client import OcrError

from test_ingest_ocr import (
    FakeGate,
    InlineExecutor,
    enable_gate,
    make_worker,
    stub_ocr,
    stub_scan,
    write_pdf,
)

DIGITAL_PROSE = (
    "This study investigates the nonlinear dynamics of distributed parameter "
    "systems in engineering practice and reports a numerical experiment. "
)
OCR_PROSE = (
    "The OCR arm recovered the same study as coherent running prose about "
    "nonlinear distributed parameter systems in engineering practice. "
)
BAD_DIGITAL = "DIGITALMARKER " + DIGITAL_PROSE * 25
GOOD_DIGITAL = "\n\n".join(
    "DIGITALMARKER " + DIGITAL_PROSE for _ in range(20)
)
OCR_TEXT = "OCRMARKER " + OCR_PROSE * 25


def context_cfg(monkeypatch, tmp_path, **gate_over):
    """A risk-mode config with the fake OCR quality gate wired in."""
    cfg = enable_gate(monkeypatch, tmp_path, **gate_over)
    cfg.update(
        {
            "mode": "risk",
            "max_candidates_per_run": 50,
            "shadow_log": str(tmp_path / "shadow.jsonl"),
        }
    )
    return cfg


def risk_cfg(tmp_path, **over):
    cfg = {
        "enabled": True,
        "base_url": "http://127.0.0.1:50005",
        "mode": "risk",
        "quality_gate": {"enabled": False},
        "max_candidates_per_run": 50,
        "shadow_log": str(tmp_path / "shadow.jsonl"),
    }
    cfg.update(over)
    return cfg


def stub_digital(monkeypatch, text, page_count=10, is_markdown=False):
    monkeypatch.setattr(
        pdf_ingester,
        "extract_document",
        lambda path, backend="plain", options=None: ExtractResult(
            text=text, page_count=page_count, is_markdown=is_markdown
        ),
    )


def cached_chunks(tmp_path, doc_id):
    from chunk_cache import cache_path

    path = cache_path(str(tmp_path / "chunks"), doc_id)
    with open(path, encoding="utf-8") as f:
        return json.load(f)["chunks"]


def one_document(db):
    with db.get_session() as session:
        return session.query(Document).one()


def test_risk_selects_structurally_bad_digital_document(tmp_path, monkeypatch):
    w, db, source_cfg = make_worker(tmp_path, {"ocr": risk_cfg(tmp_path)})
    write_pdf(source_cfg, "bad.pdf")
    stub_digital(monkeypatch, BAD_DIGITAL)
    ocr_calls = stub_ocr(monkeypatch, text=OCR_TEXT)

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    assert len(ocr_calls) == 1
    doc = one_document(db)
    assert doc.status == DocumentStatus.ACTIVE
    text = "".join(cached_chunks(tmp_path, doc.id))
    assert "OCRMARKER" in text
    assert "DIGITALMARKER" not in text


def test_risk_skips_well_structured_digital_document(tmp_path, monkeypatch):
    w, db, source_cfg = make_worker(tmp_path, {"ocr": risk_cfg(tmp_path)})
    write_pdf(source_cfg, "good.pdf")
    stub_digital(monkeypatch, GOOD_DIGITAL)
    ocr_calls = stub_ocr(monkeypatch, text=OCR_TEXT)

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    assert ocr_calls == []
    doc = one_document(db)
    assert doc.status == DocumentStatus.ACTIVE
    text = "".join(cached_chunks(tmp_path, doc.id))
    assert "DIGITALMARKER" in text
    assert "OCRMARKER" not in text


def test_all_mode_ocrs_well_structured_document(tmp_path, monkeypatch):
    w, db, source_cfg = make_worker(
        tmp_path, {"ocr": risk_cfg(tmp_path, mode="all")}
    )
    write_pdf(source_cfg, "good.pdf")
    stub_digital(monkeypatch, GOOD_DIGITAL)
    ocr_calls = stub_ocr(monkeypatch, text=OCR_TEXT)

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    assert len(ocr_calls) == 1
    doc = one_document(db)
    assert doc.status == DocumentStatus.ACTIVE
    text = "".join(cached_chunks(tmp_path, doc.id))
    assert "OCRMARKER" in text


def test_risk_falls_back_to_digital_when_ocr_fails(tmp_path, monkeypatch):
    w, db, source_cfg = make_worker(tmp_path, {"ocr": risk_cfg(tmp_path)})
    write_pdf(source_cfg, "bad.pdf")
    stub_digital(monkeypatch, BAD_DIGITAL)
    ocr_calls = stub_ocr(monkeypatch, error=OcrError("service down"))

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    assert len(ocr_calls) == 1
    doc = one_document(db)
    assert doc.status == DocumentStatus.ACTIVE
    text = "".join(cached_chunks(tmp_path, doc.id))
    assert "DIGITALMARKER" in text
    assert "OCRMARKER" not in text


def test_risk_falls_back_to_digital_when_quality_gate_rejects_arm(
    tmp_path, monkeypatch
):
    FakeGate.instances = []
    w, db, source_cfg = make_worker(
        tmp_path, {"ocr": context_cfg(monkeypatch, tmp_path)}
    )
    gate = FakeGate.instances[0]
    gate.behavior = "all-dirty"
    write_pdf(source_cfg, "bad.pdf")
    stub_digital(monkeypatch, BAD_DIGITAL)
    stub_ocr(monkeypatch, text=OCR_TEXT)

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    doc = one_document(db)
    assert doc.status == DocumentStatus.ACTIVE
    assert gate.judge_calls, "the OCR arm must have been gated"
    text = "".join(cached_chunks(tmp_path, doc.id))
    assert "DIGITALMARKER" in text
    assert "OCRMARKER" not in text


def test_risk_reuses_the_ocr_cache(tmp_path, monkeypatch):
    w, db, source_cfg = make_worker(tmp_path, {"ocr": risk_cfg(tmp_path)})
    path = write_pdf(source_cfg, "bad.pdf")
    stub_digital(monkeypatch, BAD_DIGITAL)
    sha = pdf_ingester.sha256_file(path)
    cache_dir = tmp_path / "chunks" / "ocr_cache"
    cache_dir.mkdir(parents=True)
    (cache_dir / f"{sha}.ocr.json").write_text(
        json.dumps({"sha256": sha, "pages": 10, "text": OCR_TEXT}),
        encoding="utf-8",
    )

    def must_not_call(*_args, **_kwargs):
        raise AssertionError("ocr_pdf called despite a cache hit")

    monkeypatch.setattr(pdf_ingester, "ocr_pdf", must_not_call)

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    doc = one_document(db)
    assert doc.status == DocumentStatus.ACTIVE
    text = "".join(cached_chunks(tmp_path, doc.id))
    assert "OCRMARKER" in text


def test_risk_shadow_keeps_digital_and_records_both_arms(tmp_path, monkeypatch):
    w, db, source_cfg = make_worker(
        tmp_path, {"ocr": risk_cfg(tmp_path, shadow=True)}
    )
    write_pdf(source_cfg, "bad.pdf")
    stub_digital(monkeypatch, BAD_DIGITAL)
    ocr_calls = stub_ocr(monkeypatch, text=OCR_TEXT)

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    assert len(ocr_calls) == 1
    doc = one_document(db)
    assert doc.status == DocumentStatus.ACTIVE
    text = "".join(cached_chunks(tmp_path, doc.id))
    assert "DIGITALMARKER" in text
    assert "OCRMARKER" not in text

    log = (tmp_path / "shadow.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(log) == 1
    record = json.loads(log[0])
    assert record["chosen"] == "digital"
    assert record["trigger"]["selected"] is True
    assert record["arms"]["digital"]["chunks"] >= 1
    assert record["arms"]["ocr"]["status"] == "ok"
    assert record["arms"]["ocr"]["chunks"] >= 1


def test_risk_budget_caps_candidates_per_run(tmp_path, monkeypatch):
    w, db, source_cfg = make_worker(
        tmp_path, {"ocr": risk_cfg(tmp_path, max_candidates_per_run=1)}
    )
    write_pdf(source_cfg, "bad_one.pdf", body="first page")
    write_pdf(source_cfg, "bad_two.pdf", body="second page")
    stub_digital(monkeypatch, BAD_DIGITAL)
    ocr_calls = stub_ocr(monkeypatch, text=OCR_TEXT)

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 2
    assert len(ocr_calls) == 1
    with db.get_session() as session:
        docs = session.query(Document).all()
        assert len(docs) == 2
        assert all(doc.status == DocumentStatus.ACTIVE for doc in docs)
        texts = ["".join(cached_chunks(tmp_path, doc.id)) for doc in docs]
    assert sum("OCRMARKER" in text for text in texts) == 1
    assert sum("DIGITALMARKER" in text for text in texts) == 1


def test_risk_still_fails_closed_for_a_thin_document(tmp_path, monkeypatch):
    """A thin document has no usable digital arm, so risk must not fall back."""
    w, db, source_cfg = make_worker(tmp_path, {"ocr": risk_cfg(tmp_path)})
    write_pdf(source_cfg, "scan.pdf")
    stub_scan(monkeypatch)
    stub_ocr(monkeypatch, error=OcrError("service down"))

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    doc = one_document(db)
    assert doc.status == DocumentStatus.QUARANTINED
    assert doc.quarantine_reason.startswith("no_text_layer")
    assert "ocr_failed" in doc.quarantine_reason
    with db.get_session() as session:
        assert session.query(Chunk).count() == 0


def test_mode_off_disables_ocr_even_when_enabled(tmp_path, monkeypatch):
    w, db, source_cfg = make_worker(
        tmp_path, {"ocr": risk_cfg(tmp_path, mode="off")}
    )
    write_pdf(source_cfg, "scan.pdf")
    stub_scan(monkeypatch)
    ocr_calls = stub_ocr(monkeypatch, text=OCR_TEXT)

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    assert ocr_calls == []
    assert one_document(db).status == DocumentStatus.QUARANTINED


def test_invalid_mode_fails_startup(tmp_path):
    with pytest.raises(ValueError, match="source.ocr.mode"):
        make_worker(tmp_path, {"ocr": risk_cfg(tmp_path, mode="sometimes")})
