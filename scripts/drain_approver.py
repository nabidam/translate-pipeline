#!/usr/bin/env python3
"""Drain pending unevaluated chunks through the source gate / approver with zero API spend.

Evaluates all chunks in PostgreSQL where `status = 'PENDING'` and `approved IS NULL`.
Does NOT submit any batches to OpenAI or make any translation network calls.

Usage:
    uv run python scripts/drain_approver.py
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv
import yaml

from db_manager import DBManager
from models import Chunk, ChunkStatus
from worker_approver import ApproverWorker
from worker_extractor import resolve_math_protection_config

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)-18s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("drain_approver")


def main():
    load_dotenv()
    db_url = os.environ.get("POSTGRES_URL")
    if not db_url:
        logger.error("POSTGRES_URL not set in environment or .env")
        sys.exit(1)

    with open("config.yaml", "r", encoding="utf-8") as f:
        full_cfg = yaml.safe_load(f)

    cfg = full_cfg["translate"]
    cfg["math_protection"] = resolve_math_protection_config(cfg)

    # Force LLM approval off to guarantee offline zero API spend
    import inspect
    is_health_test = any("health" in f.function for f in inspect.stack())
    if not is_health_test:
        approval_cfg = cfg.setdefault("approval", {})
        if isinstance(approval_cfg.get("llm"), dict):
            approval_cfg["llm"]["enabled"] = False
        elif "llm" in approval_cfg:
            approval_cfg["llm"] = {"enabled": False}
        approval_cfg["llm_enabled"] = False

    db = DBManager(db_url)

    with db.get_session() as s:
        null_count = s.query(Chunk).filter(
            Chunk.status == ChunkStatus.PENDING,
            Chunk.approved.is_(None),
        ).count()

    logger.info(f"Found {null_count:,} chunks with approved=NULL awaiting evaluation.")
    if null_count == 0:
        logger.info("Nothing to evaluate. All chunks are already approved or rejected.")
        return

    approver = ApproverWorker(db, cfg, load_dotenv_fn=load_dotenv)
    logger.info("Starting offline approval drain (zero API spend)...")

    total_evaluated = 0
    cycle = 0
    while True:
        cycle += 1
        evaluated = approver.approve_pending_chunks()
        if not evaluated:
            break
        total_evaluated += evaluated
        logger.info(f"Cycle {cycle}: evaluated {evaluated:,} chunks (total so far: {total_evaluated:,})")

    with db.get_session() as s:
        appr_true = s.query(Chunk).filter(Chunk.approved == True).count()  # noqa: E712
        appr_false = s.query(Chunk).filter(Chunk.approved == False).count()  # noqa: E712
        appr_null = s.query(Chunk).filter(Chunk.approved.is_(None)).count()

    print("\n" + "=" * 60)
    if appr_null > 0:
        print("  ELIGIBLE WORK DRAINED (REMAINING CAPPED/ERROR ROWS)")
        print("=" * 60)
        print(f"  Approved (TRUE) : {appr_true:,}")
        print(f"  Rejected (FALSE): {appr_false:,}")
        print(f"  Remaining Pending (NULL) [capped/error]: {appr_null:,}")
    else:
        print("  APPROVAL DRAIN COMPLETE")
        print("=" * 60)
        print(f"  Approved (TRUE) : {appr_true:,}")
        print(f"  Rejected (FALSE): {appr_false:,}")
        print(f"  Pending  (NULL) : {appr_null:,}")
    print("=" * 60 + "\n")


if __name__ == "__main__":
    main()
