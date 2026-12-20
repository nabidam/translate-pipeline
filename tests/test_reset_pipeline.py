"""Tests for the reset tool's guards and scoping.

NOTE: unlike the rest of this suite these were written after the script, so each
one below was verified to FAIL against a deliberately broken version of the
function it covers before being kept.

The safety-critical behavior is the in-flight batch guard: resetting while a
provider batch is live orphans work that has already been paid for.
"""

import os
import sys

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

from models import APIBatch, Base, BatchStatus, Chunk, Document, DocumentStatus
from reset_pipeline import (
    archive_outputs,
    cache_files,
    live_batches,
    output_csvs,
    summarize,
)


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)()


def add_document(session, domain="Physics", n_chunks=3):
    doc = Document(rel_path=f"{domain}/{id(object())}.pdf", sha256="x" * 64, domain=domain,
                   status=DocumentStatus.ACTIVE)
    session.add(doc)
    session.flush()
    for idx in range(n_chunks):
        session.add(Chunk(document_id=doc.id, chunk_idx=idx, domain=domain))
    session.commit()
    return doc


def add_batch(session, status):
    batch = APIBatch(api_batch_id=f"b-{status.value}-{id(object())}",
                     env_key="OPENAI_API_KEY_1", status=status)
    session.add(batch)
    session.commit()
    return batch


def test_live_batches_reports_in_progress(session):
    add_batch(session, BatchStatus.IN_PROGRESS)
    assert len(live_batches(session)) == 1


def test_live_batches_reports_validating_and_finalizing(session):
    add_batch(session, BatchStatus.VALIDATING)
    add_batch(session, BatchStatus.FINALIZING)
    assert len(live_batches(session)) == 2


def test_completed_and_failed_batches_are_not_live(session):
    add_batch(session, BatchStatus.COMPLETED)
    add_batch(session, BatchStatus.FAILED)
    add_batch(session, BatchStatus.CANCELLED)
    add_batch(session, BatchStatus.EXPIRED)
    assert live_batches(session) == []


def test_summarize_counts_everything_when_unscoped(session):
    add_document(session, "Physics", 3)
    add_document(session, "Mathematics", 2)
    stats = summarize(session, domain=None)
    assert stats["documents"] == 2
    assert stats["chunks"] == 5


def test_summarize_scopes_to_one_domain(session):
    physics = add_document(session, "Physics", 3)
    add_document(session, "Mathematics", 2)
    stats = summarize(session, domain="Physics")
    assert stats["documents"] == 1
    assert stats["chunks"] == 3
    assert stats["document_ids"] == [physics.id]


def test_cache_files_scoped_to_domain_lists_only_those_documents(tmp_path):
    for doc_id in (1, 2, 3):
        (tmp_path / f"doc_{doc_id}.chunks.jsonl").write_text("{}", encoding="utf-8")
    found = cache_files(str(tmp_path), [1, 3], domain="Physics")
    assert sorted(os.path.basename(p) for p in found) == [
        "doc_1.chunks.jsonl",
        "doc_3.chunks.jsonl",
    ]


def test_cache_files_unscoped_lists_every_cache_file(tmp_path):
    for doc_id in (1, 2, 3):
        (tmp_path / f"doc_{doc_id}.chunks.jsonl").write_text("{}", encoding="utf-8")
    (tmp_path / "unrelated.txt").write_text("x", encoding="utf-8")
    found = cache_files(str(tmp_path), [], domain=None)
    assert len(found) == 3


def test_cache_files_skips_missing_files_when_scoped(tmp_path):
    (tmp_path / "doc_1.chunks.jsonl").write_text("{}", encoding="utf-8")
    assert len(cache_files(str(tmp_path), [1, 2, 3], domain="Physics")) == 1


def test_output_csvs_uses_the_configured_paths():
    cfg = {"postprocess": {"export_path": "raw.csv", "preprocessed_path": "served.csv"}}
    assert output_csvs(cfg) == ["raw.csv", "served.csv"]


def test_output_csvs_falls_back_to_the_pipeline_defaults():
    assert output_csvs({}) == [
        "final_translations.csv",
        "preprocessed_translations.csv",
    ]


def test_archive_outputs_moves_non_empty_files(tmp_path):
    served = tmp_path / "preprocessed_translations.csv"
    served.write_text("id,en,fa\n1:0,x,y\n", encoding="utf-8")
    moved, skipped = archive_outputs(
        [str(served), str(tmp_path / "final_translations.csv")],
        str(tmp_path / "backup"),
        stamp="2026-12-20T120000Z",
    )
    assert [src for src, _ in moved] == [str(served)]
    assert not served.exists()
    destination = tmp_path / "backup/2026-12-20T120000Z_pre_reset_outputs"
    assert (destination / "preprocessed_translations.csv").read_text(
        encoding="utf-8"
    ) == "id,en,fa\n1:0,x,y\n"
    assert skipped == [str(tmp_path / "final_translations.csv")]


def test_archive_outputs_leaves_an_empty_file_in_place(tmp_path):
    empty = tmp_path / "preprocessed_translations.csv"
    empty.write_bytes(b"")
    moved, skipped = archive_outputs([str(empty)], str(tmp_path / "backup"))
    assert moved == []
    assert skipped == [str(empty)]
    assert empty.exists()


def test_archive_outputs_refuses_to_overwrite_an_archive(tmp_path):
    served = tmp_path / "preprocessed_translations.csv"
    served.write_text("id\n1:0\n", encoding="utf-8")
    backup = tmp_path / "backup"
    archive_outputs([str(served)], str(backup), stamp="2026-12-20T120000Z")
    served.write_text("id\n1:0\n", encoding="utf-8")
    with pytest.raises(FileExistsError):
        archive_outputs([str(served)], str(backup), stamp="2026-12-20T120000Z")
    assert served.exists()
