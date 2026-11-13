"""Tests for ingest-time extraction fallback and content-level duplicate skip.

Both live entirely in the INGEST phase (per CONVENTIONS.md stage separation):
they choose what text a document is built from and whether it becomes a
document at all. Neither touches the extractor/syncer submission or polling
cycle, and neither drops chunks -- the keep/reject decision stays with the
approver.
"""

import os
import shutil
import sys
import types

import pytest
import pymupdf
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pdf_ingester
from extractors import ExtractResult
from models import Base, Chunk, Document, DocumentStatus
from pdf_ingester import PdfIngesterWorker

EXPLODED_PAGE = "\n".join("Standards terminology for electrotechnology") * 1
PROSE_PAGE = (
    "This part of IEC 60050 gives the general terms used in electrotechnology. "
    "It is intended to promote the unification of terminology across the field."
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


def exploded_text(word_count=400):
    """Text shaped like PyMuPDF output on a broken standards PDF."""
    return "\n".join("Standards terminology electrotechnology vocabulary" * 8)


def clean_text(word_count=400):
    return "\n\n".join([PROSE_PAGE] * 12)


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


def copy_pdf(source_cfg, src_path, name):
    """Byte-for-byte copy: pymupdf stamps a creation time, so re-generating a
    'same' PDF yields a different sha256. Real duplicates are file copies."""
    dst = os.path.join(source_cfg["input_root"], "physics", name)
    shutil.copy(src_path, dst)
    return dst


def write_pdf(source_cfg, name, body="hello world"):
    path = os.path.join(source_cfg["input_root"], "physics", name)
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), body)
    doc.save(path)
    doc.close()
    return path


def stub_extract(monkeypatch, by_backend):
    """Replace the extractor dispatch with canned per-backend output."""
    calls = []

    def fake(path, backend="plain", options=None):
        calls.append(backend)
        if backend not in by_backend:
            raise RuntimeError(f"backend '{backend}' not importable")
        text, is_markdown = by_backend[backend]
        return ExtractResult(text=text, page_count=10, is_markdown=is_markdown)

    monkeypatch.setattr(pdf_ingester, "extract_document", fake)
    return calls


def test_clean_document_does_not_invoke_fallback(tmp_path, monkeypatch):
    w, db, source_cfg = make_worker(
        tmp_path,
        {"extraction_fallback": {"enabled": True, "max_doc_explosion": 0.5}},
    )
    write_pdf(source_cfg, "clean.pdf")
    calls = stub_extract(
        monkeypatch,
        {"plain": (clean_text(), False), "pymupdf4llm": (clean_text(), True)},
    )

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    assert calls == ["plain"]
    with db.get_session() as s:
        assert s.query(Document).one().status == DocumentStatus.ACTIVE


def test_exploded_document_is_reextracted_with_fallback_backend(tmp_path, monkeypatch):
    w, db, source_cfg = make_worker(
        tmp_path,
        {"extraction_fallback": {"enabled": True, "max_doc_explosion": 0.5}},
    )
    write_pdf(source_cfg, "broken.pdf")
    calls = stub_extract(
        monkeypatch,
        {"plain": (exploded_text(), False), "pymupdf4llm": (clean_text(), True)},
    )

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    assert calls == ["plain", "pymupdf4llm"]
    with db.get_session() as s:
        doc = s.query(Document).one()
        assert doc.status == DocumentStatus.ACTIVE
        assert s.query(Chunk).filter_by(document_id=doc.id).count() > 0


def test_fallback_disabled_keeps_exploded_extraction(tmp_path, monkeypatch):
    w, db, source_cfg = make_worker(
        tmp_path, {"extraction_fallback": {"enabled": False}}
    )
    write_pdf(source_cfg, "broken.pdf")
    calls = stub_extract(
        monkeypatch,
        {"plain": (exploded_text(), False), "pymupdf4llm": (clean_text(), True)},
    )

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    assert calls == ["plain"]
    with db.get_session() as s:
        assert s.query(Document).one().status == DocumentStatus.ACTIVE


def test_document_exploded_under_both_backends_is_quarantined(tmp_path, monkeypatch):
    w, db, source_cfg = make_worker(
        tmp_path,
        {
            "extraction_fallback": {
                "enabled": True,
                "max_doc_explosion": 0.5,
                "quarantine_when_unresolved": True,
            }
        },
    )
    write_pdf(source_cfg, "hopeless.pdf")
    stub_extract(
        monkeypatch,
        {"plain": (exploded_text(), False), "pymupdf4llm": (exploded_text(), True)},
    )

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    with db.get_session() as s:
        doc = s.query(Document).one()
        assert doc.status == DocumentStatus.QUARANTINED
        assert "extraction_exploded" in doc.quarantine_reason
        assert s.query(Chunk).count() == 0


def test_unresolved_document_ingested_when_quarantine_disabled(tmp_path, monkeypatch):
    w, db, source_cfg = make_worker(
        tmp_path,
        {
            "extraction_fallback": {
                "enabled": True,
                "max_doc_explosion": 0.5,
                "quarantine_when_unresolved": False,
            }
        },
    )
    write_pdf(source_cfg, "hopeless.pdf")
    stub_extract(
        monkeypatch,
        {"plain": (exploded_text(), False), "pymupdf4llm": (exploded_text(), True)},
    )

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    with db.get_session() as s:
        assert s.query(Document).one().status == DocumentStatus.ACTIVE


def test_missing_fallback_backend_keeps_primary_extraction(tmp_path, monkeypatch):
    """A missing optional dependency must not abort ingestion."""
    w, db, source_cfg = make_worker(
        tmp_path,
        {"extraction_fallback": {"enabled": True, "max_doc_explosion": 0.5}},
    )
    write_pdf(source_cfg, "broken.pdf")
    stub_extract(monkeypatch, {"plain": (exploded_text(), False)})

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    with db.get_session() as s:
        doc = s.query(Document).one()
        assert doc.status == DocumentStatus.ACTIVE
        assert s.query(Chunk).filter_by(document_id=doc.id).count() > 0


def test_fallback_backend_is_configurable(tmp_path, monkeypatch):
    w, db, source_cfg = make_worker(
        tmp_path,
        {
            "extraction_fallback": {
                "enabled": True,
                "max_doc_explosion": 0.5,
                "backend": "docling",
            }
        },
    )
    write_pdf(source_cfg, "broken.pdf")
    calls = stub_extract(
        monkeypatch,
        {"plain": (exploded_text(), False), "docling": (clean_text(), True)},
    )

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    assert calls == ["plain", "docling"]


def test_duplicate_sha256_is_quarantined_without_chunks(tmp_path, monkeypatch):
    w, db, source_cfg = make_worker(tmp_path)
    original = write_pdf(source_cfg, "original.pdf", body="identical body")
    copy_pdf(source_cfg, original, "copy.pdf")
    stub_extract(monkeypatch, {"plain": (clean_text(), False)})

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 2
    with db.get_session() as s:
        active = s.query(Document).filter_by(status=DocumentStatus.ACTIVE).all()
        dupes = s.query(Document).filter_by(status=DocumentStatus.QUARANTINED).all()
        assert len(active) == 1
        assert len(dupes) == 1
        assert "duplicate_sha256" in dupes[0].quarantine_reason
        assert str(active[0].id) in dupes[0].quarantine_reason
        assert s.query(Chunk).filter_by(document_id=dupes[0].id).count() == 0


def test_duplicate_detection_can_be_disabled(tmp_path, monkeypatch):
    w, db, source_cfg = make_worker(
        tmp_path, {"duplicate_detection": {"enabled": False}}
    )
    original = write_pdf(source_cfg, "original.pdf", body="identical body")
    copy_pdf(source_cfg, original, "copy.pdf")
    stub_extract(monkeypatch, {"plain": (clean_text(), False)})

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 2
    with db.get_session() as s:
        assert s.query(Document).filter_by(status=DocumentStatus.ACTIVE).count() == 2


def test_quarantined_duplicate_does_not_shadow_a_later_distinct_file(
    tmp_path, monkeypatch
):
    """Dedup compares against ACTIVE documents only, never quarantine records."""
    w, db, source_cfg = make_worker(tmp_path)
    original = write_pdf(source_cfg, "original.pdf", body="identical body")
    copy_pdf(source_cfg, original, "copy.pdf")
    stub_extract(monkeypatch, {"plain": (clean_text(), False)})
    w.ingest_new_pdfs(executor=InlineExecutor())

    write_pdf(source_cfg, "distinct.pdf", body="totally different body")
    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    with db.get_session() as s:
        assert s.query(Document).filter_by(status=DocumentStatus.ACTIVE).count() == 2


def test_english_pdf_quarantined_when_source_language_is_russian(tmp_path, monkeypatch):
    """When source_language is Russian, an English PDF is quarantined at ingestion."""
    w, db, source_cfg = make_worker(
        tmp_path,
        source_over={"min_doc_cyrillic_ratio": 0.15},
        cfg_over={"source_language": "ru"},
    )
    english_body = (
        "Comparative study of thin film coatings deposited on steel substrate. "
        "The impedance spectroscopy results show that corrosion protection is enhanced."
    )
    write_pdf(source_cfg, "english_paper.pdf", body=english_body)
    stub_extract(monkeypatch, {"plain": (english_body, False)})

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    with db.get_session() as s:
        quarantined = s.query(Document).filter_by(status=DocumentStatus.QUARANTINED).all()
        assert len(quarantined) == 1
        assert "foreign_language_document" in quarantined[0].quarantine_reason
        assert s.query(Chunk).filter_by(document_id=quarantined[0].id).count() == 0
        assert s.query(Document).filter_by(status=DocumentStatus.ACTIVE).count() == 0


def test_russian_pdf_accepted_when_source_language_is_russian(tmp_path, monkeypatch):
    """When source_language is Russian, a Cyrillic-bearing PDF is ingested as ACTIVE."""
    w, db, source_cfg = make_worker(
        tmp_path,
        source_over={"min_doc_cyrillic_ratio": 0.15},
        cfg_over={"source_language": "ru"},
    )
    russian_body = (
        "Настоящая работа посвящена исследованию влияния величины дозы предварительного облучения "
        "на спектрально-кинетические параметры уранового зеленого свечения в кристаллах LiF."
    )
    write_pdf(source_cfg, "russian_paper.pdf", body=russian_body)
    stub_extract(monkeypatch, {"plain": (russian_body, False)})

    assert w.ingest_new_pdfs(executor=InlineExecutor()) == 1
    with db.get_session() as s:
        active = s.query(Document).filter_by(status=DocumentStatus.ACTIVE).all()
        assert len(active) == 1
        assert s.query(Chunk).filter_by(document_id=active[0].id).count() > 0
        assert s.query(Document).filter_by(status=DocumentStatus.QUARANTINED).count() == 0
