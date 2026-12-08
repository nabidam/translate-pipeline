import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from models import APIBatch, Base, BatchStatus, Chunk, ChunkStatus, Document, DocumentStatus
from scripts.watch_pipeline import (
    PipelineMetricsCollector,
    make_dashboard,
    read_translation_cycles,
    read_translation_history,
    summarize_translation_rates,
)


class FakeWatchDB:
    def __init__(self):
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self._factory = sessionmaker(bind=self.engine, expire_on_commit=False)

    def get_session(self):
        return self._factory()


def test_watch_pipeline_metrics_and_dashboard():
    db = FakeWatchDB()
    with db.get_session() as session:
        doc1 = Document(
            rel_path="physics/doc1.pdf",
            sha256="sha1",
            domain="Physics",
            status=DocumentStatus.ACTIVE,
            page_count=10,
        )
        doc2 = Document(
            rel_path="physics/doc2.pdf",
            sha256="sha2",
            domain="Physics",
            status=DocumentStatus.QUARANTINED,
            quarantine_reason="no_text_layer (0 chars)",
            page_count=2,
        )
        session.add_all([doc1, doc2])
        session.flush()

        batch = APIBatch(
            api_batch_id="batch_001",
            env_key="KEY_1",
            status=BatchStatus.COMPLETED,
        )
        session.add(batch)
        session.flush()

        chunks = [
            Chunk(document_id=doc1.id, chunk_idx=0, domain="Physics", status=ChunkStatus.DONE, approved=True),
            Chunk(document_id=doc1.id, chunk_idx=1, domain="Physics", status=ChunkStatus.PENDING, approved=False),
            Chunk(document_id=doc1.id, chunk_idx=2, domain="Physics", status=ChunkStatus.PENDING, approved=None),
        ]
        session.add_all(chunks)
        session.commit()

    collector = PipelineMetricsCollector(db)
    data = collector.fetch_all()

    assert data["chunks"]["total"] == 3
    assert data["chunks"]["approved"] == 1
    assert data["chunks"]["rejected"] == 1
    assert data["chunks"]["pending_eval"] == 1
    assert data["docs"]["total"] == 2
    assert data["docs"]["active"] == 1
    assert data["docs"]["quarantined"] == 1

    dashboard = make_dashboard(data)
    assert dashboard is not None


def test_translation_cycle_rates(tmp_path):
    log = tmp_path / "quick_pipeline.log"
    log.write_text(
        "\n".join(
            [
                "2026-12-08 10:00:00 | INFO | translate_main | [2]: Extracting and submitting cycle...",
                "2026-12-08 10:50:00 | INFO | worker_extractor | Normal translation cycle finished: 500 chunks completed/reused.",
                "2026-12-08 11:00:00 | INFO | translate_main | [2]: Extracting and submitting cycle...",
                "2026-12-08 12:00:00 | INFO | worker_extractor | Normal translation cycle finished: 400 chunks completed/reused.",
                "2026-12-08 12:05:00 | INFO | translate_main | [2]: Extracting and submitting cycle...",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    cycles, in_progress = read_translation_cycles(log)
    assert len(cycles) == 2
    assert cycles[0]["chunks"] == 500
    assert cycles[1]["chunks"] == 400
    assert in_progress is not None
    assert in_progress.strftime("%H:%M:%S") == "12:05:00"

    summary = summarize_translation_rates(cycles, window_seconds=4 * 3600)
    assert summary["last_cycle_chunks"] == 400
    assert summary["last_cycle_seconds"] == 3600
    assert summary["recent_per_sec"] == pytest.approx(400 / 3600)
    assert summary["window_chunks"] == 900
    assert summary["window_cycles"] == 2
    assert summary["window_per_sec"] == pytest.approx(900 / 6600)
    assert summary["last_ts"].strftime("%H:%M:%S") == "12:00:00"


def test_translation_history_log_delta_fallback(tmp_path):
    log = tmp_path / "quick_pipeline.log"
    log.write_text(
        "\n".join(
            [
                "2026-12-08 10:00:00 | INFO | x | STATS | chunks: pending=0 "
                "submitting=0 submitted=0 done=0 failed=0 | approval: x",
                "2026-12-08 10:30:00 | INFO | x | STATS | chunks: pending=0 "
                "submitting=0 submitted=0 done=100 failed=0 | approval: x",
                "2026-12-08 11:00:00 | INFO | x | STATS | chunks: pending=0 "
                "submitting=0 submitted=0 done=200 failed=0 | approval: x",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    points = read_translation_history(log)
    assert [p[1] for p in points] == [0, 100, 200]

    summary = summarize_translation_rates([], 3600, fallback_points=points)
    assert summary["recent_per_sec"] == pytest.approx(100 / 1800)
    assert summary["window_per_sec"] == pytest.approx(200 / 3600)
    assert summary["last_ts"].strftime("%H:%M:%S") == "11:00:00"

    # A 30-minute window starts at the last point at or before the cutoff.
    narrow = summarize_translation_rates([], 30 * 60, fallback_points=points)
    assert narrow["window_per_sec"] == pytest.approx(200 / 3600)
