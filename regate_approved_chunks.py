"""Re-gate old-approved chunks with the current source gate (T2 window step 6).

The books instance was gated by an older revision whose gate approved junk
the current gate rejects (CP1251 mojibake, single-glyph formula fragments;
~93% of a 300-sample in the T3 investigation). The daemon never re-evaluates
approved=true rows, so without this step the junk would be paid for as
translations and only caught by postprocess.

Default mode is a read-only dry run. --apply flips ONLY PENDING chunks with
approved=true that fail the current source gate to approved=false. DONE
(already translated) rows are never touched, per the keep-relabel-only
decision for the paid translations. Chunks whose source text is missing from
the cache are reported but not modified.

Usage (from the instance directory, its venv active):
  .venv/bin/python regate_approved_chunks.py
  .venv/bin/python regate_approved_chunks.py --apply
"""
import argparse
import os
from collections import Counter, defaultdict

import yaml
from dotenv import load_dotenv

import preprocess_translations as pp
from db_manager import DBManager
from models import Chunk, ChunkStatus
from source_gate import load_gate_chunks, source_gate_reason


def find_rejects(db, chunks_dir, gate_cfg, math_protection_enabled=False, limit=0):
    """Return IDs that fail the current gate plus counts for all inspected."""
    with db.get_session() as session:
        query = (
            session.query(Chunk.id, Chunk.document_id, Chunk.chunk_idx)
            .filter(Chunk.status == ChunkStatus.PENDING, Chunk.approved.is_(True))
            .order_by(Chunk.id)
        )
        if limit:
            query = query.limit(limit)
        rows = query.all()

    texts_by_document = {}
    counts = Counter()
    examples = defaultdict(list)
    reject_ids = []
    for row in rows:
        if row.document_id not in texts_by_document:
            texts_by_document[row.document_id] = load_gate_chunks(
                chunks_dir, row.document_id, gate_cfg
            )
        chunks, section_rejections = texts_by_document[row.document_id]
        en_text = chunks[row.chunk_idx] if 0 <= row.chunk_idx < len(chunks) else None
        if not en_text:
            label = "missing_source_cache"
        else:
            label = source_gate_reason(
                en_text,
                gate_cfg,
                math_protection_enabled=math_protection_enabled,
                section_reason=section_rejections.get(row.chunk_idx),
            ) or "passes_current_gate"

        counts[label] += 1
        if len(examples[label]) < 3:
            examples[label].append(f"{row.document_id}:{row.chunk_idx}")
        if label != "passes_current_gate" and label != "missing_source_cache":
            reject_ids.append(row.id)
    return reject_ids, counts, examples


def unapprove(db, reject_ids):
    if not reject_ids:
        return 0
    with db.get_session() as session:
        updated = (
            session.query(Chunk)
            .filter(
                Chunk.id.in_(reject_ids),
                Chunk.status == ChunkStatus.PENDING,
                Chunk.approved.is_(True),
            )
            .update({Chunk.approved: False}, synchronize_session=False)
        )
        session.commit()
    return updated


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--limit", type=int, default=0,
                    help="Inspect at most N rows (0 = all).")
    ap.add_argument("--apply", action="store_true",
                    help="Set approved=false for failing chunks.")
    args = ap.parse_args()

    with open(args.config, encoding="utf-8") as config_file:
        config = yaml.safe_load(config_file) or {}
    translate_cfg = config.get("translate", {})
    gate_path = translate_cfg.get("approval", {}).get("source_gate", {}).get(
        "config", "preprocess_translations.yaml"
    )
    gate_cfg = pp.load_config(gate_path)
    gate_cfg["source_language"] = translate_cfg.get("source_language", "en")
    math_cfg = translate_cfg.get("math_protection", {})
    math_enabled = (
        bool(math_cfg.get("enabled", False))
        if isinstance(math_cfg, dict)
        else False
    )

    load_dotenv()
    if not os.environ.get("POSTGRES_URL"):
        raise SystemExit("ERROR: POSTGRES_URL not set in .env")
    db = DBManager(os.environ["POSTGRES_URL"])
    rejects, counts, examples = find_rejects(
        db,
        translate_cfg.get("chunks_dir", "translate_chunks"),
        gate_cfg,
        math_protection_enabled=math_enabled,
        limit=args.limit,
    )
    print(f"Old-approved PENDING chunks failing the current gate: {len(rejects):,}")
    for reason, count in counts.most_common():
        print(f"  {reason:28s} {count:8,}  examples={', '.join(examples[reason])}")

    if not args.apply:
        print("Dry run only. Re-run with --apply to set approved=false for "
              "the failing chunks.")
        return
    print(f"Un-approved {unapprove(db, rejects):,} chunk(s).")


if __name__ == "__main__":
    main()
