"""Safely requeue chunks rejected by an older source-gate policy.

Default mode is a read-only dry run. ``--apply`` changes only PENDING chunks
whose approval is still False and which now pass the current source gate; they
are reset to ``approved=NULL`` and evaluated normally by ApproverWorker.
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


def find_candidates(db, chunks_dir, gate_cfg, limit=0):
    """Return IDs now passing the gate plus counts for all inspected chunks."""
    with db.get_session() as session:
        query = (
            session.query(Chunk.id, Chunk.document_id, Chunk.chunk_idx)
            .filter(Chunk.status == ChunkStatus.PENDING, Chunk.approved.is_(False))
            .order_by(Chunk.id)
        )
        if limit:
            query = query.limit(limit)
        rows = query.all()

    texts_by_document = {}
    counts = Counter()
    examples = defaultdict(list)
    candidate_ids = []
    for row in rows:
        if row.document_id not in texts_by_document:
            texts_by_document[row.document_id] = load_gate_chunks(
                chunks_dir, row.document_id, gate_cfg
            )
        chunks, section_rejections = texts_by_document[row.document_id]
        en_text = chunks[row.chunk_idx] if 0 <= row.chunk_idx < len(chunks) else None
        if not en_text:
            reason = "missing_source_cache"
        else:
            reason = source_gate_reason(
                en_text, gate_cfg, section_reason=section_rejections.get(row.chunk_idx)
            )

        label = reason or "passes_current_gate"
        counts[label] += 1
        if len(examples[label]) < 3:
            examples[label].append(f"{row.document_id}:{row.chunk_idx}")
        if reason is None:
            candidate_ids.append(row.id)
    return candidate_ids, counts, examples


def reapprove(db, candidate_ids):
    if not candidate_ids:
        return 0
    with db.get_session() as session:
        updated = (
            session.query(Chunk)
            .filter(
                Chunk.id.in_(candidate_ids),
                Chunk.status == ChunkStatus.PENDING,
                Chunk.approved.is_(False),
            )
            .update({Chunk.approved: None}, synchronize_session=False)
        )
        session.commit()
    return updated


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--limit", type=int, default=0, help="Inspect at most N rows (0 = all).")
    parser.add_argument("--apply", action="store_true", help="Reset eligible rows for normal reapproval.")
    args = parser.parse_args()

    with open(args.config, encoding="utf-8") as config_file:
        config = yaml.safe_load(config_file) or {}
    translate_cfg = config.get("translate", {})
    gate_path = translate_cfg.get("approval", {}).get("source_gate", {}).get(
        "config", "preprocess_translations.yaml"
    )
    gate_cfg = pp.load_config(gate_path)
    # The gate config is shared across pipelines; mirror the approver by
    # injecting this instance's source language (zh/ru/en) into it.
    gate_cfg["source_language"] = translate_cfg.get("source_language", "en")

    load_dotenv()
    db = DBManager(os.environ["POSTGRES_URL"])
    candidates, counts, examples = find_candidates(
        db, translate_cfg.get("chunks_dir", "translate_chunks"), gate_cfg, args.limit
    )
    print(f"Eligible for reapproval: {len(candidates):,}")
    for reason, count in counts.most_common():
        print(f"  {reason:28s} {count:8,}  examples={', '.join(examples[reason])}")

    if not args.apply:
        print("Dry run only. Re-run with --apply to reset eligible chunks to approved=NULL.")
        return
    print(f"Reset {reapprove(db, candidates):,} chunk(s) for normal reapproval.")


if __name__ == "__main__":
    main()
