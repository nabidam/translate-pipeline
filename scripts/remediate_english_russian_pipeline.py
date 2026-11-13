#!/usr/bin/env python3
"""Remediate English documents and chunks in a Russian-source pipeline.

This script scans active documents and pending approved chunks in PostgreSQL
to identify English/foreign content that bypassed earlier permissive gating:
1. Quarantines full English PDFs (document-level Cyrillic ratio < 0.15).
2. Marks pending approved English chunks (and chunks belonging to quarantined
   English documents) as approved = False, preventing them from being submitted
   to translation APIs.

Usage:
    # Dry-run scan (safe, no writes)
    uv run python scripts/remediate_english_russian_pipeline.py

    # Apply updates to PostgreSQL
    uv run python scripts/remediate_english_russian_pipeline.py --apply
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import logging
import os
from pathlib import Path
import re
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv
import yaml

from chunk_cache import cache_path, load_chunk_texts
from db_manager import DBManager
from models import Chunk, ChunkStatus, Document, DocumentStatus
import preprocess_translations as pp
from source_gate import source_gate_reason

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("remediate_english")

CYRILLIC_RE = re.compile(r"[\u0400-\u04FF]")
ALPHA_RE = re.compile(r"[a-zA-Z\u0400-\u04FF]")


def load_gate_config(config_path: str = "config.yaml", pp_path: str = "preprocess_translations.yaml") -> tuple[dict, float]:
    cfg = {}
    if os.path.exists(config_path):
        with open(config_path, "r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}

    min_doc_cyr = float(cfg.get("source", {}).get("min_doc_cyrillic_ratio", 0.15))
    src_lang = cfg.get("translate", {}).get("source_language", "ru")

    gate_cfg = pp.load_config(pp_path)
    gate_cfg["source_language"] = src_lang
    return gate_cfg, min_doc_cyr


def compute_cyrillic_ratio(text: str) -> float:
    alphas = len(ALPHA_RE.findall(text))
    if not alphas:
        return 0.0
    return len(CYRILLIC_RE.findall(text)) / alphas


def scan_and_remediate(
    db: DBManager,
    chunks_dir: str = "translate_chunks",
    gate_cfg: dict | None = None,
    min_doc_cyr: float = 0.15,
    apply: bool = False,
    batch_size: int = 1000,
):
    if gate_cfg is None:
        gate_cfg, min_doc_cyr = load_gate_config()

    logger.info("Scanning ACTIVE documents for foreign-language (non-Russian) content...")
    with db.get_session() as session:
        active_docs = session.query(Document.id, Document.rel_path).filter(
            Document.status == DocumentStatus.ACTIVE
        ).order_by(Document.id).all()

    logger.info("Found %d active documents in database", len(active_docs))

    quarantine_doc_ids = []
    quarantine_doc_examples = []
    doc_chunk_cache = {}

    for doc_id, rel_path in active_docs:
        cpath = cache_path(chunks_dir, doc_id)
        if not os.path.exists(cpath):
            continue
        texts_dict = load_chunk_texts(cpath)
        chunks = texts_dict.get(str(doc_id), [])
        if not chunks:
            continue
        doc_chunk_cache[doc_id] = chunks
        full_text = " ".join(chunks)
        ratio = compute_cyrillic_ratio(full_text)
        if ratio < min_doc_cyr:
            quarantine_doc_ids.append(doc_id)
            if len(quarantine_doc_examples) < 5:
                quarantine_doc_examples.append(f"doc_id={doc_id} path={rel_path} cyr_ratio={ratio:.4f}")

    quarantine_doc_set = set(quarantine_doc_ids)
    logger.info(
        "Identified %d / %d documents for quarantine (Cyrillic ratio < %.2f)",
        len(quarantine_doc_ids),
        len(active_docs),
        min_doc_cyr,
    )
    for ex in quarantine_doc_examples:
        logger.info("  Sample quarantined doc: %s", ex)

    # Now inspect pending approved chunks
    logger.info("Fetching PENDING chunks where approved = True...")
    with db.get_session() as session:
        pending_approved_chunks = session.query(
            Chunk.id, Chunk.document_id, Chunk.chunk_idx
        ).filter(
            Chunk.status == ChunkStatus.PENDING,
            Chunk.approved == True,
        ).order_by(Chunk.id).all()

    logger.info("Found %d PENDING approved chunks", len(pending_approved_chunks))

    chunks_to_unapprove = []
    reason_counts = Counter()
    chunk_examples = defaultdict(list)

    for chunk_id, doc_id, chunk_idx in pending_approved_chunks:
        if doc_id in quarantine_doc_set:
            reason = "foreign_language_document"
            chunks_to_unapprove.append(chunk_id)
            reason_counts[reason] += 1
            if len(chunk_examples[reason]) < 3:
                chunk_examples[reason].append(f"{doc_id}:{chunk_idx}")
            continue

        # Document is Russian, check individual chunk
        chunks = doc_chunk_cache.get(doc_id)
        if chunks is None:
            cpath = cache_path(chunks_dir, doc_id)
            if os.path.exists(cpath):
                chunks = load_chunk_texts(cpath).get(str(doc_id), [])
                doc_chunk_cache[doc_id] = chunks
            else:
                chunks = []

        chunk_text = chunks[chunk_idx] if chunk_idx < len(chunks) else None
        if not chunk_text:
            continue

        # Fast ratio check: if chunk is predominantly Latin (> 0.50) and low Cyrillic (< 0.15)
        # or fails the source gate
        gate_reason = source_gate_reason(chunk_text, gate_cfg)
        if gate_reason is not None:
            chunks_to_unapprove.append(chunk_id)
            reason_counts[gate_reason] += 1
            if len(chunk_examples[gate_reason]) < 3:
                chunk_examples[gate_reason].append(f"{doc_id}:{chunk_idx}")

    logger.info("=" * 60)
    logger.info("REMEDIATION SCAN SUMMARY:")
    logger.info("  Active documents scanned:        %d", len(active_docs))
    logger.info("  Documents to quarantine:         %d", len(quarantine_doc_ids))
    logger.info("  Pending approved chunks scanned: %d", len(pending_approved_chunks))
    logger.info("  Pending chunks to un-approve:    %d", len(chunks_to_unapprove))
    logger.info("  Rejection reasons breakdown:")
    for reason, cnt in reason_counts.most_common():
        exs = ", ".join(chunk_examples[reason])
        logger.info("    - %-30s: %6d (e.g. %s)", reason, cnt, exs)
    logger.info("=" * 60)

    if not apply:
        logger.info("DRY-RUN COMPLETE: No changes written to database. Run with --apply to commit.")
        return len(quarantine_doc_ids), len(chunks_to_unapprove)

    logger.info("Applying updates to PostgreSQL in batches of %d...", batch_size)
    with db.get_session() as session:
        # 1. Update quarantined documents
        if quarantine_doc_ids:
            for i in range(0, len(quarantine_doc_ids), batch_size):
                batch_ids = quarantine_doc_ids[i : i + batch_size]
                session.query(Document).filter(Document.id.in_(batch_ids)).update(
                    {
                        Document.status: DocumentStatus.QUARANTINED,
                        Document.quarantine_reason: "foreign_language_document (non-Russian)",
                    },
                    synchronize_session=False,
                )
            logger.info("Successfully quarantined %d documents", len(quarantine_doc_ids))

        # 2. Update chunks to approved = False
        if chunks_to_unapprove:
            for i in range(0, len(chunks_to_unapprove), batch_size):
                batch_ids = chunks_to_unapprove[i : i + batch_size]
                session.query(Chunk).filter(Chunk.id.in_(batch_ids)).update(
                    {Chunk.approved: False},
                    synchronize_session=False,
                )
            logger.info("Successfully marked %d chunks as approved = False", len(chunks_to_unapprove))

        session.commit()
        logger.info("TRANSACTION COMMITTED SUCCESSFULLY.")

    return len(quarantine_doc_ids), len(chunks_to_unapprove)


def main():
    parser = argparse.ArgumentParser(description="Remediate English docs & chunks in Russian pipeline")
    parser.add_argument("--config", default="config.yaml", help="Path to config.yaml")
    parser.add_argument("--preprocess-config", default="preprocess_translations.yaml", help="Path to preprocess_translations.yaml")
    parser.add_argument("--chunks-dir", default="translate_chunks", help="Path to translate_chunks dir")
    parser.add_argument("--min-cyrillic-ratio", type=float, default=0.15, help="Min document Cyrillic ratio")
    parser.add_argument("--batch-size", type=int, default=1000, help="DB update batch size")
    parser.add_argument("--apply", action="store_true", help="Apply updates to database (default is dry-run)")
    args = parser.parse_args()

    load_dotenv()
    db_url = os.environ.get("POSTGRES_URL")
    if not db_url:
        logger.error("POSTGRES_URL environment variable is required")
        sys.exit(1)

    db = DBManager(db_url)
    gate_cfg, min_doc_cyr = load_gate_config(args.config, args.preprocess_config)
    if args.min_cyrillic_ratio != 0.15:
        min_doc_cyr = args.min_cyrillic_ratio

    scan_and_remediate(
        db,
        chunks_dir=args.chunks_dir,
        gate_cfg=gate_cfg,
        min_doc_cyr=min_doc_cyr,
        apply=args.apply,
        batch_size=args.batch_size,
    )


if __name__ == "__main__":
    main()
