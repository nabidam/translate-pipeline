#!/usr/bin/env python3
"""Re-ingest quarantined documents once OCR (and its quality gate) can recover
them.

Documents quarantined with reason ``no_text_layer ...`` or
``ocr_quality_gate ...`` are QUARANTINED `documents` rows with no chunks.
`discover_pdfs` skips every rel_path already in the table, so the ingester
will never retry them on its own. This script removes those rows so the next
ingest cycle re-runs `_ingest_one` for each PDF; with `source.ocr.enabled:
true` the OCR service is attempted before quarantining again, and a
quality-gate quarantine retries only the gate (the OCR text itself is cached
by sha256, so the retry is cheap).

Only the matching reasons are touched — duplicate_sha256, foreign_language
and the other reasons are left exactly as they are (a duplicate would simply
re-quarantine, and the others have a different remedy).

Dry run by default: prints what WOULD be removed and exits. Nothing is
deleted without --apply. Rows that somehow have chunks are skipped with a
warning (a quarantined document must never carry chunks; investigate instead
of deleting).

Usage:
    python scripts/reingest_no_text_layer.py            # dry run
    python scripts/reingest_no_text_layer.py --apply
    python scripts/reingest_no_text_layer.py --reason-prefix extraction_exploded
    python scripts/reingest_no_text_layer.py --reason-prefix ocr_quality_gate
"""

import argparse
import os
import sys

import yaml
from dotenv import load_dotenv

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import or_

from db_manager import DBManager  # noqa: E402
from models import Chunk, Document, DocumentStatus  # noqa: E402


def load_cfg(path):
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument(
        "--reason-prefix",
        action="append",
        default=None,
        help="only delete quarantined rows whose reason starts with this; "
        "repeatable. Default (unspecified): no_text_layer — the reason the "
        "OCR fallback can recover. Pass ocr_quality_gate to retry documents "
        "quarantined by the LLM quality gate (the OCR text is cached, so the "
        "retry is cheap). Note: the OCR path is not tried for "
        "extraction_exploded rows, so passing that prefix only re-quarantines "
        "them.",
    )
    parser.add_argument("--apply", action="store_true", help="actually delete")
    args = parser.parse_args()

    prefixes = args.reason_prefix or ["no_text_layer"]

    load_dotenv()
    db_url = os.getenv(
        "POSTGRES_URL", "postgresql://user:pass@localhost:5432/quick_pipeline_db"
    )
    print(f"database: {db_url.split('@')[-1]}")
    print(f"reason prefix(es): {prefixes}")

    cfg = load_cfg(args.config)
    ocr_cfg = (cfg.get("source", {}) or {}).get("ocr", {}) or {}
    if not ocr_cfg.get("enabled", False):
        print(
            "\n!! source.ocr.enabled is NOT set in this config.yaml — "
            "re-ingested documents will be quarantined again without OCR.\n"
        )

    db = DBManager(db_url)
    with db.get_session() as session:
        rows = (
            session.query(Document)
            .filter(
                Document.status == DocumentStatus.QUARANTINED,
                or_(
                    *(
                        Document.quarantine_reason.like(prefix + "%")
                        for prefix in prefixes
                    )
                ),
            )
            .order_by(Document.rel_path)
            .all()
        )
        if not rows:
            print("no quarantined documents match; nothing to do")
            return 0

        deletable, skipped = [], []
        for doc in rows:
            n_chunks = (
                session.query(Chunk).filter(Chunk.document_id == doc.id).count()
            )
            if n_chunks:
                skipped.append(doc)
                print(
                    f"  SKIP  {doc.rel_path} — has {n_chunks} chunk row(s); "
                    f"investigate instead of deleting"
                )
                continue
            deletable.append(doc)

        print(f"\nmatched {len(rows)} quarantined document(s); "
              f"{len(deletable)} would be deleted, {len(skipped)} skipped:")
        for doc in deletable:
            reason = (doc.quarantine_reason or "")[:70]
            pages = doc.page_count if doc.page_count is not None else "?"
            print(f"  {doc.rel_path}  [{pages}p]  {reason}")

        if not args.apply:
            print("\nDRY RUN — nothing deleted. Re-run with --apply.")
            return 0

        session.query(Document).filter(Document.id.in_([d.id for d in deletable])).delete(
            synchronize_session=False
        )
        session.commit()
        print(f"\ndeleted {len(deletable)} document row(s)")

    print(
        "\nDone. Start (or restart) the daemon: the ingester re-discovers these "
        "PDFs on its next cycle and OCRs the scanned ones."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
