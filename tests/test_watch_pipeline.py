import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from models import APIBatch, Base, BatchStatus, Chunk, ChunkStatus, Document, DocumentStatus
from scripts.watch_pipeline import PipelineMetricsCollector, make_dashboard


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
