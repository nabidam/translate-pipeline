#!/usr/bin/env python3
"""Clear pipeline state so a corpus can be re-ingested from scratch.

Dry run by default: prints what WOULD be removed and exits. Nothing is deleted
without --apply.

Clears DB rows and on-disk artifacts TOGETHER, because they reference each other
by document id: `translate_chunks/doc_<id>.chunks.jsonl` is keyed by the
documents-table id, so truncating the table while leaving the cache files would
let a stale file be read as a new document's chunk text after ids restart.

Refuses to run while any api_batch is in a live state -- truncating then would
orphan work already paid for at the provider. Override only if you have
confirmed at the provider that nothing is in flight.

The exported CSVs are ARCHIVED, not left in place. `final_translations.csv` and
`preprocessed_translations.csv` are append-only and idempotent by row id
(`translation_postprocess._append_rows` drops a row whose id already exists).
Ids restart at 1 with the documents table, so a stale served row blocks the new
corpus's row with the same id -- silently, since the drop is logged only as a
smaller `appended=` count. The measured case: `received=500 | appended=82`.
`--apply` therefore moves both files into
`backup/<UTC>_pre_reset_outputs/` first; `--keep-outputs` opts out (only safe
when the corpus keeps its ids).

Usage:
    python scripts/reset_pipeline.py                       # dry run
    python scripts/reset_pipeline.py --apply
    python scripts/reset_pipeline.py --domain "Electrical and Electronic Engineering"
"""

import argparse
import glob
import os
import shutil
import sys
from datetime import datetime, timezone

import yaml
from dotenv import load_dotenv
from sqlalchemy import text

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from chunk_cache import cache_path  # noqa: E402
from db_manager import DBManager  # noqa: E402
from models import (  # noqa: E402
    APIBatch,
    BatchStatus,
    Chunk,
    Document,
    TranslationRequest,
)

LIVE_BATCH_STATES = ("VALIDATING", "IN_PROGRESS", "FINALIZING")


def load_cfg(path):
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def live_batches(session):
    live = [s for s in BatchStatus if s.name in LIVE_BATCH_STATES]
    if not live:
        return []
    return session.query(APIBatch).filter(APIBatch.status.in_(live)).all()


def summarize(session, domain):
    docs = session.query(Document)
    chunks = session.query(Chunk)
    if domain:
        docs = docs.filter(Document.domain == domain)
        chunks = chunks.filter(Chunk.domain == domain)
    doc_ids = [d.id for d in docs.all()]
    return {
        "documents": len(doc_ids),
        "document_ids": doc_ids,
        "chunks": chunks.count(),
        "batches": session.query(APIBatch).count(),
        "requests": session.query(TranslationRequest).count(),
    }


def cache_files(chunks_dir, doc_ids, domain):
    if domain:
        return [
            p for p in (cache_path(chunks_dir, i) for i in doc_ids) if os.path.exists(p)
        ]
    return sorted(glob.glob(os.path.join(chunks_dir, "doc_*.chunks.jsonl")))


def output_csvs(translate_cfg):
    """Return the append-only exported CSVs this instance serves.

    Both are written by `translation_postprocess`, and both dedupe by row id.
    """
    post = translate_cfg.get("postprocess", {}) or {}
    return [
        post.get("export_path", "final_translations.csv"),
        post.get("preprocessed_path", "preprocessed_translations.csv"),
    ]


def archive_outputs(paths, backup_root, stamp=None):
    """Move the served CSVs aside so the re-ingested corpus can append cleanly.

    A no-op for a path that is missing or empty. Returns `(moved, skipped)` where
    `moved` is a list of `(source, destination)` pairs and `skipped` lists the
    paths left alone. Never overwrites: the destination directory is per-run.
    """
    stamp = stamp or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")
    destination_dir = os.path.join(backup_root, f"{stamp}_pre_reset_outputs")
    moved, skipped = [], []
    for path in paths:
        if not path or not os.path.exists(path) or os.path.getsize(path) == 0:
            skipped.append(path)
            continue
        os.makedirs(destination_dir, exist_ok=True)
        destination = os.path.join(destination_dir, os.path.basename(path))
        if os.path.exists(destination):
            raise FileExistsError(
                f"refusing to overwrite the archived output {destination}"
            )
        shutil.move(path, destination)
        moved.append((path, destination))
    return moved, skipped



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--apply", action="store_true", help="actually delete")
    parser.add_argument(
        "--domain",
        default="",
        help="limit to one domain (documents+chunks+their cache files only; "
        "batches and requests are global and are left alone)",
    )
    parser.add_argument(
        "--force-live-batches",
        action="store_true",
        help="proceed even with batches in flight (orphans provider-side work)",
    )
    parser.add_argument(
        "--keep-batch-files",
        action="store_true",
        help="keep translate_batches/* on disk",
    )
    parser.add_argument(
        "--keep-outputs",
        action="store_true",
        help="leave final/preprocessed CSVs in place (only safe when ids do not "
        "restart, i.e. with --domain)",
    )
    args = parser.parse_args()

    load_dotenv()
    cfg = load_cfg(args.config)
    translate_cfg = cfg.get("translate", {}) or {}
    chunks_dir = translate_cfg.get("chunks_dir", "translate_chunks")
    batches_dir = translate_cfg.get("batches_dir", "translate_batches")
    db_url = os.getenv(
        "POSTGRES_URL", "postgresql://user:pass@localhost:5432/quick_pipeline_db"
    )
    print(f"database: {db_url.split('@')[-1]}")
    print(f"chunks_dir: {chunks_dir}\nbatches_dir: {batches_dir}")
    if args.domain:
        print(f"scope: domain={args.domain!r}")
    else:
        print("scope: EVERYTHING")

    db = DBManager(db_url)
    with db.get_session() as session:
        in_flight = live_batches(session)
        stats = summarize(session, args.domain)
        batch_files = [] if args.keep_batch_files else sorted(
            glob.glob(os.path.join(batches_dir, "*"))
        )
        caches = cache_files(chunks_dir, stats["document_ids"], args.domain)
        outputs = [] if (args.keep_outputs or args.domain) else output_csvs(translate_cfg)
        printable_outputs = [] if args.keep_outputs else output_csvs(translate_cfg)

        print("\nwould delete:")
        print(f"  documents            {stats['documents']}")
        print(f"  chunks               {stats['chunks']}")
        if not args.domain:
            print(f"  api_batches          {stats['batches']}")
            print(f"  translation_requests {stats['requests']}")
        print(f"  chunk cache files    {len(caches)}")
        print(f"  batch files          {len(batch_files)}")
        if printable_outputs:
            print("\nwould archive (stale ids would shadow the new corpus):")
            for path in printable_outputs:
                if os.path.exists(path) and os.path.getsize(path):
                    print(f"  {path}  ({os.path.getsize(path):,} B)")
                else:
                    print(f"  {path}  (absent or empty, nothing to do)")

        if in_flight:
            print(f"\n!! {len(in_flight)} batch(es) still in flight:")
            for b in in_flight[:10]:
                print(f"   {b.api_batch_id} {b.status}")
            if not args.force_live_batches:
                print(
                    "\nRefusing to reset. Let them finish (or cancel them at the "
                    "provider), then re-run. Use --force-live-batches to override."
                )
                return 1

        if not args.apply:
            print("\nDRY RUN — nothing deleted. Re-run with --apply.")
            return 0

        if args.domain:
            doc_ids = stats["document_ids"]
            if doc_ids:
                session.query(TranslationRequest).filter(
                    TranslationRequest.chunk_id.in_(
                        session.query(Chunk.id).filter(Chunk.document_id.in_(doc_ids))
                    )
                ).delete(synchronize_session=False)
                session.query(Chunk).filter(
                    Chunk.document_id.in_(doc_ids)
                ).delete(synchronize_session=False)
                session.query(Document).filter(
                    Document.id.in_(doc_ids)
                ).delete(synchronize_session=False)
            session.commit()
        else:
            # RESTART IDENTITY so document ids restart at 1; the cache files
            # keyed by those ids are removed below in the same run.
            session.execute(
                text(
                    "TRUNCATE translation_requests, chunks, api_batches, documents, "
                    "dataset_metrics RESTART IDENTITY CASCADE"
                )
            )
            session.commit()
        print("database cleared")

        if outputs:
            moved, skipped = archive_outputs(outputs, "backup")
            for source, destination in moved:
                print(f"archived {source} -> {destination}")
            for path in skipped:
                if path:
                    print(f"  no exported rows to archive at {path}")

    removed = 0
    for path in caches + batch_files:
        try:
            os.remove(path)
            removed += 1
        except OSError as e:
            print(f"  could not remove {path}: {e}")
    print(f"removed {removed} file(s)")
    print("\nDone. Start the daemon to re-ingest.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
