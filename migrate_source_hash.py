"""Add/backfill ``chunks.source_hash`` for source-level translation reuse.

Run once against an existing database before starting the updated daemon:
``uv run python migrate_source_hash.py``.
"""

import os

from sqlalchemy import inspect, text
from dotenv import load_dotenv

from chunk_cache import cache_path, load_chunk_texts
from db_manager import DBManager
from source_gate import en_dedup_hash


def migrate(db, chunks_dir):
    inspector = inspect(db.engine)
    columns = {column["name"] for column in inspector.get_columns("chunks")}
    with db.get_session() as session:
        if "source_hash" not in columns:
            session.execute(text("ALTER TABLE chunks ADD COLUMN source_hash VARCHAR(64)"))
        session.execute(
            text("CREATE INDEX IF NOT EXISTS ix_chunks_source_hash ON chunks (source_hash)")
        )
        session.commit()

    from models import Chunk

    updated = 0
    with db.get_session() as session:
        document_ids = [row[0] for row in session.query(Chunk.document_id).distinct()]
        for document_id in document_ids:
            texts = load_chunk_texts(cache_path(chunks_dir, document_id)).get(str(document_id), [])
            chunks = session.query(Chunk).filter(
                Chunk.document_id == document_id, Chunk.source_hash.is_(None)
            )
            for chunk in chunks:
                if chunk.chunk_idx < len(texts):
                    chunk.source_hash = en_dedup_hash(texts[chunk.chunk_idx])
                    updated += 1
        session.commit()
    return updated


if __name__ == "__main__":
    load_dotenv()
    db = DBManager(os.environ["POSTGRES_URL"])
    print(f"Backfilled {migrate(db, 'translate_chunks'):,} chunk source hashes.")
