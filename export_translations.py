"""Export translated chunks from PostgreSQL to CSV: id,en,fa,domain.

PostgreSQL is the durable store (done chunks are never deleted), so a single
streaming DB pass rebuilds the full CSV at any time. English text comes from
the per-document chunk cache; domain from the documents table. id is
"{document_id}:{chunk_idx}".
"""

import argparse
import csv
import os
from collections import Counter

import yaml
from dotenv import load_dotenv

from db_manager import DBManager
from models import Chunk, ChunkStatus, Document
from chunk_cache import cache_path, load_chunk_texts


def load_config(config_path="config.yaml"):
    with open(config_path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def export(writer, db, chunks_dir, fail_key, stats, batch_size=200):
    """Stream DONE chunks document-by-document to keep memory flat."""
    with db.get_session() as session:
        doc_rows = (
            session.query(Chunk.document_id)
            .filter(Chunk.status == ChunkStatus.DONE)
            .distinct()
            .all()
        )
        doc_ids = sorted(r[0] for r in doc_rows)
        print(f"[db] {len(doc_ids)} document(s) with DONE chunks")

        for doc_id in doc_ids:
            doc = session.get(Document, doc_id)
            domain = doc.domain if doc else "unknown"
            # Content-addressed document identity for the catalog: stable across
            # pipeline instances, unlike the per-instance document_id.
            source_sha256 = doc.sha256 if doc else ""
            texts = load_chunk_texts(cache_path(chunks_dir, doc_id))
            chunk_texts = texts.get(str(doc_id))

            done = (
                session.query(Chunk)
                .filter(
                    Chunk.document_id == doc_id, Chunk.status == ChunkStatus.DONE
                )
                .order_by(Chunk.chunk_idx)
                .yield_per(batch_size)
            )
            for c in done:
                fa_text = c.fa_text
                if not fa_text or fa_text == fail_key:
                    stats["skipped"] += 1
                    continue
                en_text = (
                    chunk_texts[c.chunk_idx]
                    if chunk_texts and c.chunk_idx < len(chunk_texts)
                    else None
                )
                if not en_text:
                    stats["no_en"] += 1
                    continue
                writer.writerow(
                    [f"{doc_id}:{c.chunk_idx}", en_text, fa_text, domain, source_sha256]
                )
                stats["exported"] += 1
                stats["domains"][domain] += 1
                stats["docs"].add(doc_id)


def main():
    parser = argparse.ArgumentParser(
        description="Export translated chunks from the DB to CSV."
    )
    parser.add_argument("output_path", help="Output CSV path")
    parser.add_argument("--config", default="config.yaml", help="Path to config.yaml")
    args = parser.parse_args()

    cfg = load_config(args.config).get("translate", {})
    chunks_dir = cfg.get("chunks_dir", "translate_chunks")
    fail_key = cfg.get("fail_key", "__TRANSLATION_FAILED__")

    load_dotenv()
    db_url = os.getenv(
        "POSTGRES_URL", "postgresql://user:pass@localhost:5432/quick_pipeline_db"
    )
    print(f"[db] connecting to {db_url.split('@')[-1]}...")
    db = DBManager(db_url)

    stats = {
        "exported": 0,
        "skipped": 0,
        "no_en": 0,
        "domains": Counter(),
        "docs": set(),
    }

    # A UTF-8 BOM lets Windows Excel open Persian text correctly by double-click.
    with open(args.output_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["id", "en", "fa", "domain", "source_sha256"])
        export(writer, db, chunks_dir, fail_key, stats)

    print(f"\nExport complete -> {args.output_path}")
    print(f"Total exported : {stats['exported']:,}")
    print(f"Unique docs    : {len(stats['docs']):,}")
    print(
        f"Skipped        : {stats['skipped']:,} failed/empty, "
        f"{stats['no_en']:,} missing en text"
    )
    print("\nExported chunks per domain (desc):")
    for domain, count in stats["domains"].most_common():
        pct = count / stats["exported"] * 100 if stats["exported"] else 0.0
        print(f"  {domain:45s} {count:9,}  ({pct:5.1f}%)")


if __name__ == "__main__":
    main()
