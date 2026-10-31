#!/usr/bin/env python3
"""Detect and repair CP1251 mojibake in extracted chunk text.

When PDFs with CP1251 encoding are extracted with Latin-1 CMap mappings,
Cyrillic prose appears as Latin-1 supplement characters (e.g. Àãðàðíûé -> Аграрный).
This script repairs the text in the chunk cache and resets eligible chunks
for approval.

Usage:
    # Dry-run scan (safe, no writes)
    uv run python scripts/repair_cp1251_mojibake.py

    # Apply repair to cache and reset chunk approval in PostgreSQL
    uv run python scripts/repair_cp1251_mojibake.py --apply
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import json
import logging
import os
from pathlib import Path
import sys
from typing import Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv
import yaml

from chunk_cache import cache_path, load_chunk_texts
from db_manager import DBManager
from models import Chunk, ChunkStatus
import preprocess_translations as pp
from source_gate import source_gate_reason

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger("repair_cp1251")

CMAP_FIXES = {
    "°": "А",
    "±": "Б",
    "×": "У",
    "²": "В",
}


def repair_cp1251_text(text: str) -> str:
    """Repair Latin-1 mapped CP1251 Cyrillic bytes into Unicode Russian text.

    Ambiguous symbols ('°', '±', '×', '²') are only converted when adjacent
    to evidence-backed mojibake characters, preserving legitimate scientific
    units and math (e.g. '20°', '5 × 2', '3 m²').
    """
    if not text:
        return text
    chars = []
    n = len(text)
    for i, ch in enumerate(text):
        if ch in CMAP_FIXES:
            prev_is_moji = i > 0 and (0xC0 <= ord(text[i - 1]) <= 0xFF or ord(text[i - 1]) in (0xA8, 0xB8))
            next_is_moji = i + 1 < n and (0xC0 <= ord(text[i + 1]) <= 0xFF or ord(text[i + 1]) in (0xA8, 0xB8))
            if prev_is_moji or next_is_moji:
                chars.append(CMAP_FIXES[ch])
            else:
                chars.append(ch)
        elif 0xC0 <= ord(ch) <= 0xFF or ord(ch) in (0xA8, 0xB8):
            try:
                chars.append(bytes([ord(ch)]).decode("cp1251"))
            except Exception:
                chars.append(ch)
        else:
            chars.append(ch)
    return "".join(chars)


def has_mojibake(text: str) -> bool:
    """Return True if text has a noticeable density of CP1251 mojibake characters."""
    if not text:
        return False
    mojibake_count = sum(1 for ch in text if 0xC0 <= ord(ch) <= 0xFF or ch in CMAP_FIXES)
    return mojibake_count >= 10 and (mojibake_count / max(len(text), 1)) >= 0.15


def save_chunk_texts(path: str, texts_dict: Dict[str, List[str]]) -> None:
    """Atomically rewrite a doc_{id}.chunks.jsonl file in canonical format."""
    tmp_path = f"{path}.tmp_{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as f:
        for corpus_id, chunks in texts_dict.items():
            f.write(
                json.dumps(
                    {"corpus_id": str(corpus_id), "chunks": chunks},
                    ensure_ascii=False,
                )
                + "\n"
            )
    os.replace(tmp_path, path)


def canonicalize_cache_files(chunks_dir: str) -> Tuple[int, int]:
    """Scan all chunk files in chunks_dir and normalize non-canonical formats."""
    import glob

    pattern = os.path.join(chunks_dir, "doc_*.chunks.jsonl")
    files = sorted(glob.glob(pattern))
    fixed = 0
    for path in files:
        needs_fix = False
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                    if not (isinstance(entry, dict) and "corpus_id" in entry and "chunks" in entry):
                        needs_fix = True
                        break
                except Exception:
                    needs_fix = True
                    break
        if needs_fix:
            texts = load_chunk_texts(path)
            if texts:
                save_chunk_texts(path, texts)
                fixed += 1
    return len(files), fixed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config.yaml", help="Path to config.yaml")
    parser.add_argument("--gate-config", default="preprocess_translations.yaml", help="Path to gate YAML")
    parser.add_argument("--doc-id", type=int, help="Optional single document ID to inspect/repair")
    parser.add_argument("--apply", action="store_true", help="Apply repairs to chunk cache and database")
    parser.add_argument("--canonicalize", action="store_true", help="Normalize all cache files in chunks_dir to canonical format")
    args = parser.parse_args()

    load_dotenv()
    db_url = os.environ.get("POSTGRES_URL")
    if not db_url:
        print("ERROR: POSTGRES_URL not set in environment or .env", file=sys.stderr)
        sys.exit(1)

    with open(args.config, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    gate_cfg = pp.load_config(args.gate_config)
    chunks_dir = cfg.get("translate", {}).get("chunks_dir", "translate_chunks")

    if args.canonicalize:
        total, fixed = canonicalize_cache_files(chunks_dir)
        print(f"Scanned {total:,} cache files: normalized {fixed:,} files to canonical format.")
        return

    db = DBManager(db_url)

    logger.info("Querying non-approved chunks from PostgreSQL...")
    with db.get_session() as s:
        q = s.query(Chunk.id, Chunk.document_id, Chunk.chunk_idx).filter(
            Chunk.status == ChunkStatus.PENDING,
            Chunk.approved == False,  # noqa: E712
        )
        if args.doc_id:
            q = q.filter(Chunk.document_id == args.doc_id)
        rows = q.order_by(Chunk.document_id, Chunk.chunk_idx).all()

    logger.info(f"Loaded {len(rows):,} rejected chunks to inspect.")

    # Group by document
    docs_to_chunks = defaultdict(list)
    for r in rows:
        docs_to_chunks[r.document_id].append((r.id, r.chunk_idx))

    repaired_doc_count = 0
    repaired_chunk_count = 0
    gate_passing_count = 0
    repaired_chunk_ids = []

    for doc_id, chunk_list in docs_to_chunks.items():
        cpath = cache_path(chunks_dir, doc_id)
        if not os.path.exists(cpath):
            continue

        texts_dict = load_chunk_texts(cpath)
        doc_chunks = texts_dict.get(str(doc_id), [])
        if not doc_chunks:
            continue

        doc_modified = False
        for chunk_id, chunk_idx in chunk_list:
            if not (0 <= chunk_idx < len(doc_chunks)):
                continue

            orig_text = doc_chunks[chunk_idx]
            if has_mojibake(orig_text):
                repaired = repair_cp1251_text(orig_text)
                if repaired != orig_text:
                    repaired_chunk_count += 1
                    # Test against source gate
                    reason = source_gate_reason(repaired, gate_cfg)
                    if reason is None:
                        gate_passing_count += 1
                        repaired_chunk_ids.append(chunk_id)
                        doc_chunks[chunk_idx] = repaired
                        doc_modified = True

        if doc_modified:
            repaired_doc_count += 1
            if args.apply:
                texts_dict[str(doc_id)] = doc_chunks
                save_chunk_texts(cpath, texts_dict)

    print("\n" + "=" * 60)
    print("  CP1251 MOJIBAKE REPAIR SUMMARY")
    print("=" * 60)
    print(f"  Documents inspected : {len(docs_to_chunks):,}")
    print(f"  Documents with fixes: {repaired_doc_count:,}")
    print(f"  Chunks repaired     : {repaired_chunk_count:,}")
    print(f"  Chunks now passing  : {gate_passing_count:,}")
    print("=" * 60)

    if args.apply and repaired_chunk_ids:
        logger.info(f"Resetting {len(repaired_chunk_ids):,} chunks in PostgreSQL to approved=NULL...")
        with db.get_session() as s:
            # Batch update in chunks of 500
            for i in range(0, len(repaired_chunk_ids), 500):
                batch_ids = repaired_chunk_ids[i : i + 500]
                s.query(Chunk).filter(Chunk.id.in_(batch_ids)).update(
                    {Chunk.approved: None}, synchronize_session=False
                )
            s.commit()
        print(f"\nSuccessfully reset {len(repaired_chunk_ids):,} chunks to approved=NULL for re-approval.\n")
    elif not args.apply:
        print("\nDry-run complete. Run with --apply to write repairs to chunk files and reset DB rows.\n")


if __name__ == "__main__":
    main()
