#!/usr/bin/env python3
"""Re-extract a document with a corrupted text layer via the plain backend.

Background (ru-books prod, 2026-12-01): a subset of born-digital books
extracts as lossy U+FFFD soup through the markdown backend (cp1251 CMap
bytes mis-decoded during the layout pass). The source gate correctly
rejects every chunk of such a document, so the document sits COMPLETED
with ~0 translated chunks and no way forward: the cache holds the
*destroyed* (U+FFFD) form, which is irreversible.

But the raw PyMuPDF text layer of the same PDF still carries the
*reversible* form of the corruption — cp1251 bytes mapped onto the
Latin-1 range (``Àäèàáàòè÷åñêèå`` = "Адиабатические"). This script:

  1. extracts every page with plain ``page.get_text("text")``
     (identical to ``pdf_ingester.extract_pdf_text``),
  2. repairs cp1251 mojibake (``repair_cp1251_text`` from
     ``scripts/repair_cp1251_mojibake.py``),
  3. re-chunks with the pipeline's own plain splitter
     (``translate_text.split_into_chunks`` at the configured
     ``translate.max_chars``),
  4. atomically replaces the per-document chunk cache file
     (the old file is kept as ``.bak_<UTC stamp>``),
  5. swaps the document's chunk rows for fresh PENDING /
     approved=NULL rows in one transaction (same shape a fresh
     ingest produces, including ``source_hash``).

The running daemon then re-approves and translates the document as if
it had just been ingested. No daemon restart is needed: the approver
picks up approved=NULL chunks, and the extractor submits approved
ones.

Safety: refuses to touch a document that has any non-PENDING chunk
row (DONE/SUBMITTING/SUBMITTED/FAILED) or any translation_requests
row — re-chunking changes chunk boundaries, which would orphan or
misalign finished work. Only fully-gate-rejected documents (0 done,
0 requests) are safe, which is exactly the class this recovers.

Dry run by default (extraction, repair and chunking are read-only and
happened anyway, so the report shows real numbers). Nothing is written
without --apply.

Usage:
    python scripts/reextract_corrupt_doc.py --doc-id 51
    python scripts/reextract_corrupt_doc.py --doc-id 51 --apply
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = Path(__file__).resolve().parent
for _p in (str(PROJECT_ROOT), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pymupdf
import yaml
from dotenv import load_dotenv

import preprocess_translations as pp
from chunk_cache import cache_path
from db_manager import DBManager
from models import Chunk, ChunkStatus, Document, DocumentStatus, TranslationRequest
from repair_cp1251_mojibake import repair_cp1251_text
from source_gate import en_dedup_hash, glyph_explosion_ratio, source_gate_reason
from translate_text import split_into_chunks

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger("reextract_doc")

FFFD = "\uFFFD"


def plain_extract(path: str) -> tuple[str, int]:
    """(full_text, page_count) via plain PyMuPDF — identical to
    pdf_ingester.extract_pdf_text, i.e. the pipeline's plain backend."""
    with pymupdf.open(path) as doc:
        pages = [page.get_text("text") for page in doc]
    return "\n\n".join(pages), len(pages)


def load_gate_config(cfg: dict, gate_cfg_path: str) -> tuple[dict, bool]:
    """Mirror worker_approver's gate wiring: load the gate YAML, inject
    translate.source_language, and report the math-protection flag the
    approver passes to source_gate_reason."""
    gate_config = pp.load_config(gate_cfg_path)
    source_language = str(cfg.get("source_language", "") or "").strip().lower()
    if source_language:
        gate_config["source_language"] = source_language
    math_cfg = cfg.get("math_protection", {})
    math_enabled = (
        bool(math_cfg.get("enabled", False)) if isinstance(math_cfg, dict) else False
    )
    return gate_config, math_enabled


def split_language(cfg: dict) -> str:
    """Splitter language: ``translate.source_language`` or the ingester's ``en``.

    The ingester defaults an unset language to ``en`` (which keeps the legacy
    per-paragraph English/Russian choice) and never lets script detection pick
    the segmenter. Recovery must do the same or it re-chunks a Russian document
    with the Chinese segmenter and rewrites the cache under different hashes.
    """
    return str(cfg.get("source_language", "") or "en").strip().lower()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Re-extract a corrupted document via the plain backend "
        "and reset its chunks for re-approval (dry run unless --apply)."
    )
    parser.add_argument("--config", default="config.yaml", help="Path to config.yaml")
    parser.add_argument("--gate-config", default=None, help="Override gate YAML path")
    parser.add_argument("--doc-id", type=int, required=True, help="documents.id")
    parser.add_argument(
        "--input-root", default=None, help="Override source.input_root"
    )
    parser.add_argument("--apply", action="store_true", help="Write cache + swap DB rows")
    args = parser.parse_args()

    load_dotenv()
    db_url = os.environ.get("POSTGRES_URL")
    if not db_url:
        print("ERROR: POSTGRES_URL not set in environment or .env", file=sys.stderr)
        sys.exit(1)

    with open(args.config, "r", encoding="utf-8") as f:
        full_cfg = yaml.safe_load(f)
    cfg = full_cfg["translate"]
    source_cfg = full_cfg["source"]
    chunks_dir = cfg.get("chunks_dir", "translate_chunks")
    max_chars = cfg["max_chars"]
    # Same language the ingester would pass; see split_language.
    source_language = split_language(cfg)
    input_root = args.input_root or source_cfg["input_root"]

    gate_cfg_path = (
        args.gate_config
        or (cfg.get("approval", {}).get("source_gate", {}) or {}).get(
            "config", "preprocess_translations.yaml"
        )
    )
    gate_config, math_enabled = load_gate_config(cfg, gate_cfg_path)

    db = DBManager(db_url)

    # ---- safety checks (read-only) -------------------------------------
    with db.get_session() as s:
        doc = s.get(Document, args.doc_id)
        if doc is None:
            sys.exit(f"ERROR: document {args.doc_id} does not exist")
        if doc.status == DocumentStatus.QUARANTINED:
            sys.exit(
                f"ERROR: document {args.doc_id} is QUARANTINED "
                f"({doc.quarantine_reason}); use re-ingest instead"
            )
        status_counts = {
            st: s.query(Chunk)
            .filter(Chunk.document_id == args.doc_id, Chunk.status == st)
            .count()
            for st in ChunkStatus
        }
        old_count = status_counts[ChunkStatus.PENDING]
        if old_count == 0:
            sys.exit(f"ERROR: document {args.doc_id} has no PENDING chunks")
        non_pending = {
            st.name: n for st, n in status_counts.items() if n and st is not ChunkStatus.PENDING
        }
        if non_pending:
            sys.exit(
                f"ERROR: document {args.doc_id} has non-PENDING chunks {non_pending}; "
                "re-chunking would orphan/misalign finished work. Refusing."
            )
        req_count = (
            s.query(TranslationRequest.id)
            .join(Chunk, TranslationRequest.chunk_id == Chunk.id)
            .filter(Chunk.document_id == args.doc_id)
            .count()
        )
        if req_count:
            sys.exit(
                f"ERROR: document {args.doc_id} has {req_count} translation_requests "
                "rows; refusing"
            )
        rel_path, domain, subfield = doc.rel_path, doc.domain, doc.subfield

    pdf_path = os.path.join(input_root, rel_path)
    if not os.path.exists(pdf_path):
        sys.exit(f"ERROR: PDF not found: {pdf_path}")

    # ---- extract + repair + chunk (read-only) ---------------------------
    raw_text, page_count = plain_extract(pdf_path)
    fffd_before = raw_text.count(FFFD)
    repaired = repair_cp1251_text(raw_text)
    fffd_after = repaired.count(FFFD)
    cyr_ratio = pp.char_ratio(pp.CYRILLIC_RE, repaired)
    explosion = glyph_explosion_ratio(repaired)
    chunks = split_into_chunks(repaired, max_chars, source_language)
    passing = sum(
        1
        for c in chunks
        if source_gate_reason(c, gate_config, math_protection_enabled=math_enabled)
        is None
    )

    print("=" * 62)
    print(f"  RE-EXTRACT REPORT — document {args.doc_id}  ({'APPLY' if args.apply else 'DRY RUN'})")
    print("=" * 62)
    print(f"  rel_path          : {rel_path}")
    print(f"  domain/subfield   : {domain} / {subfield}")
    print(f"  pages             : {page_count}")
    print(f"  chars raw         : {len(raw_text):,}  (fffd {fffd_before:,})")
    print(f"  chars repaired    : {len(repaired):,}  (fffd {fffd_after:,})")
    print(f"  cyrillic ratio    : {cyr_ratio:.3f}")
    print(f"  explosion ratio   : {explosion:.3f}")
    print(f"  old chunk rows    : {old_count:,}")
    print(f"  new chunks        : {len(chunks):,}")
    print(f"  passing source gate (preview): {passing:,} ({100 * passing / max(1, len(chunks)):.1f}%)")
    for idx in sorted({2, len(chunks) // 2, max(2, len(chunks) - 3)}):
        if idx < len(chunks):
            print(f"  sample [{idx:5d}]: {chunks[idx][:90]!r}")
    print("=" * 62)

    if not args.apply:
        print("\nDry run. Re-run with --apply to replace the cache file and\n"
              "swap the DB chunk rows (the daemon then re-approves and translates).")
        return

    # ---- apply -----------------------------------------------------------
    cpath = cache_path(chunks_dir, args.doc_id)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if os.path.exists(cpath):
        shutil.copy2(cpath, f"{cpath}.bak_{stamp}")
        print(f"Backed up old cache -> {cpath}.bak_{stamp}")
    tmp = f"{cpath}.tmp_{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(
            json.dumps(
                {"corpus_id": str(args.doc_id), "chunks": chunks},
                ensure_ascii=False,
            )
            + "\n"
        )
    os.replace(tmp, cpath)
    print(f"Wrote new cache: {cpath} ({len(chunks):,} chunks)")

    with db.get_session() as s:
        deleted = (
            s.query(Chunk)
            .filter(Chunk.document_id == args.doc_id)
            .delete(synchronize_session=False)
        )
        s.bulk_save_objects(
            [
                Chunk(
                    document_id=args.doc_id,
                    chunk_idx=idx,
                    domain=domain,
                    subfield=subfield,
                    status=ChunkStatus.PENDING,
                    attempts=0,
                    source_hash=en_dedup_hash(chunks[idx]),
                )
                for idx in range(len(chunks))
            ]
        )
        doc = s.get(Document, args.doc_id)
        doc.status = DocumentStatus.ACTIVE
        s.commit()

    print(f"\nApplied: deleted {deleted} old chunk rows, inserted {len(chunks):,} fresh "
          f"PENDING rows (approved=NULL), document {args.doc_id} set ACTIVE.")
    print("The running daemon's approver will re-evaluate these chunks and the")
    print("extractor will submit the ones that pass the source gate.")


if __name__ == "__main__":
    main()
