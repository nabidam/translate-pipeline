import csv
import json
import sys
from pathlib import Path

import pymupdf
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import preprocess_translations as preprocess
from models import Base, Chunk, ChunkStatus, Document, DocumentStatus
from scripts.investigate_pdf_flow import (
    annotate_pdf,
    build_document_record,
    load_csv_ids,
    replay_postprocess,
    select_document_sample,
    select_documents,
)


def _write_pdf(path: Path, lines: list[str]) -> None:
    document = pymupdf.open()
    page = document.new_page()
    page.insert_textbox(
        pymupdf.Rect(72, 72, 520, 700),
        "\n\n".join(lines),
        fontsize=12,
        fontname="helv",
    )
    document.save(path)
    document.close()


def _write_csv(path: Path, rows: list[dict[str, str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as destination:
        writer = csv.DictWriter(destination, fieldnames=["id", "en", "fa", "domain"])
        writer.writeheader()
        writer.writerows(rows)


def test_casebook_replays_outcomes_and_annotates_confident_pdf_matches(tmp_path):
    source_root = tmp_path / "pdfs"
    pdf_path = source_root / "physics" / "sample.pdf"
    pdf_path.parent.mkdir(parents=True)
    sources = [
        "This sentence contains useful scientific prose for a reader.",
        "https://one.example https://two.example https://three.example",
        "The translated output for this sentence was accidentally copied from English.",
    ]
    _write_pdf(pdf_path, sources)

    chunks_dir = tmp_path / "chunks"
    chunks_dir.mkdir()
    (chunks_dir / "doc_1.chunks.jsonl").write_text(
        json.dumps({"corpus_id": "1", "chunks": sources}) + "\n", encoding="utf-8"
    )
    raw_csv = tmp_path / "raw.csv"
    _write_csv(
        raw_csv,
        [
            {"id": "1:0", "en": sources[0], "fa": "این جمله دارای متن علمی مفید است.", "domain": "Physics"},
            {"id": "1:2", "en": sources[2], "fa": sources[2], "domain": "Physics"},
        ],
    )
    clean_csv = tmp_path / "clean.csv"
    _write_csv(
        clean_csv,
        [{"id": "1:0", "en": sources[0], "fa": "این جمله دارای متن علمی مفید است.", "domain": "Physics"}],
    )
    preprocess_cfg = preprocess.load_config("preprocess_translations.yaml")
    outcomes = replay_postprocess(raw_csv, preprocess_cfg, {"1:0", "1:2"})
    assert outcomes["1:0"] is None
    assert outcomes["1:2"] == "low_persian_script_signal"

    document = Document(
        id=1,
        rel_path="physics/sample.pdf",
        sha256="a" * 64,
        domain="Physics",
        status=DocumentStatus.ACTIVE,
        page_count=1,
    )
    rows = [
        {"id": 10, "chunk_idx": 0, "domain": "Physics", "status": "done", "approved": True, "attempts": 0,
         "fa": "این جمله دارای متن علمی مفید است.", "request_status": "accepted", "request_reason": None, "request_no": 1},
        {"id": 11, "chunk_idx": 1, "domain": "Physics", "status": "pending", "approved": False, "attempts": 0,
         "fa": "", "request_status": None, "request_reason": None, "request_no": None},
        {"id": 12, "chunk_idx": 2, "domain": "Physics", "status": "done", "approved": True, "attempts": 0,
         "fa": sources[2], "request_status": "accepted", "request_reason": None, "request_no": 1},
    ]
    record = build_document_record(
        document, rows, sources, source_root, outcomes, load_csv_ids(clean_csv), preprocess_cfg,
        True, False, False,
    )

    assert [chunk["state"] for chunk in record["chunks"]] == [
        "clean", "source_rejected", "postprocess_rejected",
    ]
    assert record["chunks"][1]["source_gate_reason"] == "too_many_urls"
    assert all(chunk["location"]["confidence"] >= 0.70 for chunk in record["chunks"])

    annotated = tmp_path / "annotated.pdf"
    highlighted, unmatched = annotate_pdf(pdf_path, annotated, record["chunks"])
    assert (highlighted, unmatched) == (3, 0)
    with pymupdf.open(annotated) as result:
        assert result[0].first_annot is not None


def test_document_sampler_uses_active_documents_with_chunks_without_duplicates(tmp_path):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)

    class FakeDB:
        def get_session(self):
            return factory()

    with factory() as session:
        empty = Document(
            rel_path="physics/empty.pdf", sha256="b" * 64, domain="Physics",
            status=DocumentStatus.ACTIVE,
        )
        sampled = Document(
            rel_path="physics/sample.pdf", sha256="c" * 64, domain="Physics",
            status=DocumentStatus.ACTIVE,
        )
        unavailable = Document(
            rel_path="physics/unavailable.pdf", sha256="d" * 64, domain="Physics",
            status=DocumentStatus.COMPLETED,
        )
        session.add_all([empty, sampled, unavailable])
        session.flush()
        session.add_all(
            [
                Chunk(document_id=sampled.id, chunk_idx=0, domain="Physics", status=ChunkStatus.PENDING),
                Chunk(document_id=sampled.id, chunk_idx=1, domain="Physics", status=ChunkStatus.PENDING),
                Chunk(document_id=unavailable.id, chunk_idx=0, domain="Physics", status=ChunkStatus.PENDING),
            ]
        )
        session.commit()
        sampled_id = sampled.id

    selected = select_documents(FakeDB(), 5, seed=None)
    assert {document.rel_path for document in selected} == {
        "physics/sample.pdf", "physics/unavailable.pdf"
    }

    source_root = tmp_path / "pdfs"
    source_pdf = source_root / "physics" / "sample.pdf"
    source_pdf.parent.mkdir(parents=True)
    source_pdf.touch()
    chunks_dir = tmp_path / "chunks"
    chunks_dir.mkdir()
    (chunks_dir / f"doc_{sampled_id}.chunks.jsonl").touch()
    asset_backed = select_documents(FakeDB(), 5, seed=None, source_root=source_root, chunks_dir=chunks_dir)
    assert [document.rel_path for document in asset_backed] == ["physics/sample.pdf"]
    sample = select_document_sample(FakeDB(), 5, seed=None, source_root=source_root, chunks_dir=chunks_dir)
    assert sample.candidates == 2
    assert sample.missing_pdf == sample.missing_cache == 0
    assert sample.missing_both == 1
