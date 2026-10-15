#!/usr/bin/env python3
"""Diagnose production approval drop rate and non-approved chunks.

Fast, read-only diagnostic tool for investigating why chunks are not approved
in production without submitting any batches to OpenAI.

Features:
1. Database Overview:
   - Document counts by status (active, quarantined, reasons)
   - Chunk counts by status (pending, etc.) and approval state (True, False, NULL)
   - Per-domain approval breakdown and domain limit cap detection
2. Gate Analysis of Non-Approved Chunks:
   - Categorizes causes (source-gate rules, LLM approver rejections, pending evaluations)
   - Computes script ratios (Latin, Cyrillic, digit, glyph explosion)
   - Collects stratified text examples per reason
3. Automated Insights & Remediation Guidance.

Usage:
    # Quick diagnostic sampling 5,000 non-approved chunks (runs in seconds)
    uv run python scripts/diagnose_production_approval.py --sample 5000

    # Full scan across all non-approved chunks (batched streaming, memory-safe)
    uv run python scripts/diagnose_production_approval.py --all

    # Inspect only rejected chunks (approved = False)
    uv run python scripts/diagnose_production_approval.py --only-rejected
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv
from sqlalchemy import func, or_
import yaml

from chunk_cache import cache_path, load_chunk_texts
from db_manager import DBManager
from models import Chunk, ChunkStatus, Document, DocumentStatus
import preprocess_translations as pp
from source_gate import glyph_explosion_ratio, source_gate_reason

logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")
logger = logging.getLogger("diagnose_approval")


class BoundedCache:
    """Simple LRU-like bounded cache to avoid blowing up memory with 14K documents."""

    def __init__(self, capacity: int = 500):
        self.capacity = capacity
        self.cache: Dict[int, Dict[str, List[str]]] = {}
        self.order: List[int] = []

    def get(self, chunks_dir: str, doc_id: int) -> Dict[str, List[str]]:
        if doc_id in self.cache:
            return self.cache[doc_id]
        path = cache_path(chunks_dir, doc_id)
        texts = load_chunk_texts(path)
        if len(self.cache) >= self.capacity:
            oldest = self.order.pop(0)
            self.cache.pop(oldest, None)
        self.cache[doc_id] = texts
        self.order.append(doc_id)
        return texts


def clip_text(text: str, limit: int = 240) -> str:
    flat = " ".join((text or "").split())
    return flat[:limit] + ("..." if len(flat) > limit else "")


def get_db_overview(db: DBManager, cfg: dict) -> dict:
    """Fetch high-level document and chunk counts from PostgreSQL."""
    overview = {}
    with db.get_session() as s:
        # Document stats
        doc_status_counts = dict(
            s.query(Document.status, func.count(Document.id))
            .group_by(Document.status)
            .all()
        )
        quarantine_reasons = dict(
            s.query(Document.quarantine_reason, func.count(Document.id))
            .filter(Document.status == DocumentStatus.QUARANTINED)
            .group_by(Document.quarantine_reason)
            .all()
        )
        total_docs = sum(doc_status_counts.values())

        # Chunk stats
        chunk_status_counts = dict(
            s.query(Chunk.status, func.count(Chunk.id))
            .group_by(Chunk.status)
            .all()
        )
        total_chunks = sum(chunk_status_counts.values())

        # Approval breakdown
        appr_counts = dict(
            s.query(Chunk.approved, func.count(Chunk.id))
            .group_by(Chunk.approved)
            .all()
        )
        approved_true = appr_counts.get(True, 0)
        approved_false = appr_counts.get(False, 0)
        approved_null = appr_counts.get(None, 0)

        # Domain breakdown
        domain_rows = (
            s.query(
                Chunk.domain,
                Chunk.approved,
                func.count(Chunk.id),
            )
            .group_by(Chunk.domain, Chunk.approved)
            .order_by(Chunk.domain)
            .all()
        )

    domains: Dict[str, Dict[str, int]] = defaultdict(lambda: {"total": 0, "approved": 0, "rejected": 0, "null": 0})
    for dom, appr, cnt in domain_rows:
        dom_name = dom or "unspecified"
        domains[dom_name]["total"] += cnt
        if appr is True:
            domains[dom_name]["approved"] += cnt
        elif appr is False:
            domains[dom_name]["rejected"] += cnt
        else:
            domains[dom_name]["null"] += cnt

    # Check domain limits
    domain_limits = cfg.get("translate", {}).get("domain_clean_limits", {})

    overview["documents"] = {
        "total": total_docs,
        "by_status": {str(k.value if hasattr(k, "value") else k): v for k, v in doc_status_counts.items()},
        "quarantine_reasons": quarantine_reasons,
    }
    overview["chunks"] = {
        "total": total_chunks,
        "by_status": {str(k.value if hasattr(k, "value") else k): v for k, v in chunk_status_counts.items()},
        "approval": {
            "approved_true": approved_true,
            "approved_false": approved_false,
            "approved_null": approved_null,
            "approved_rate": (approved_true / total_chunks) if total_chunks else 0.0,
            "rejected_rate": (approved_false / total_chunks) if total_chunks else 0.0,
            "null_rate": (approved_null / total_chunks) if total_chunks else 0.0,
        },
        "by_domain": dict(domains),
        "domain_clean_limits": domain_limits,
    }
    return overview


def sample_non_approved_chunks(
    db: DBManager,
    *,
    sample_size: int = 5000,
    only_rejected: bool = False,
    only_null: bool = False,
    domain: Optional[str] = None,
    batch_size: int = 1000,
) -> List[Tuple[int, int, int, Optional[bool], str]]:
    """Fetch a bounded or full list of (chunk_id, doc_id, chunk_idx, approved, domain)."""
    with db.get_session() as s:
        q = s.query(Chunk.id, Chunk.document_id, Chunk.chunk_idx, Chunk.approved, Chunk.domain)

        if only_rejected:
            q = q.filter(Chunk.approved == False)  # noqa: E712
        elif only_null:
            q = q.filter(Chunk.approved.is_(None))
        else:
            q = q.filter(or_(Chunk.approved == False, Chunk.approved.is_(None)))  # noqa: E712

        if domain:
            q = q.filter(Chunk.domain == domain)

        if sample_size > 0:
            # Quick deterministic sampling via limit and stride or random offset
            total = q.count()
            if total <= sample_size:
                return q.all()
            # If large, sample evenly across chunk IDs
            step = max(1, total // sample_size)
            # Use TABLESAMPLE if Postgres, or select IDs with modulus, or strided query
            # A portable and fast approach for moderate sample size:
            rows = q.order_by(Chunk.id).limit(sample_size * 2).all()
            return rows[::2][:sample_size]
        else:
            # Full scan
            return q.order_by(Chunk.id).all()


def analyze_chunks(
    rows: List[Tuple[int, int, int, Optional[bool], str]],
    chunks_dir: str,
    gate_cfg: dict,
    math_protection_enabled: bool,
    max_examples: int = 5,
) -> Dict[str, Any]:
    """Run source_gate_reason and compute metrics on chunk text."""
    cache = BoundedCache(capacity=500)
    reasons_counter = Counter()
    examples_by_reason: Dict[str, List[dict]] = defaultdict(list)
    script_stats: Dict[str, Dict[str, float]] = defaultdict(
        lambda: {"count": 0, "cyrillic": 0.0, "latin": 0.0, "digit": 0.0, "char_len": 0.0, "explosion": 0.0}
    )

    for chunk_id, doc_id, chunk_idx, approved_val, domain in rows:
        texts = cache.get(chunks_dir, doc_id)
        doc_chunks = texts.get(str(doc_id), [])
        text = doc_chunks[chunk_idx] if 0 <= chunk_idx < len(doc_chunks) else None

        if text is None:
            reason = "missing_source_cache"
        else:
            gate_res = source_gate_reason(
                text,
                gate_cfg,
                math_protection_enabled=math_protection_enabled,
            )
            if gate_res is not None:
                reason = gate_res
            else:
                if approved_val is False:
                    reason = "passes_current_gate (rejected by LLM approver or prior config)"
                elif approved_val is None:
                    reason = "passes_current_gate (pending evaluation)"
                else:
                    reason = "passes_current_gate"

        reasons_counter[reason] += 1

        # Track text stats
        if text:
            stats = script_stats[reason]
            stats["count"] += 1
            stats["char_len"] += len(text)
            stats["cyrillic"] += pp.char_ratio(pp.CYRILLIC_RE, text)
            stats["latin"] += pp.char_ratio(pp.LATIN_RE, text)
            stats["digit"] += pp.digit_ratio(text)
            stats["explosion"] += glyph_explosion_ratio(text)

        if len(examples_by_reason[reason]) < max_examples and text:
            examples_by_reason[reason].append({
                "chunk_id": chunk_id,
                "doc_id": doc_id,
                "chunk_idx": chunk_idx,
                "domain": domain,
                "approved_in_db": approved_val,
                "preview": clip_text(text, 220),
            })

    # Average stats
    averaged_stats = {}
    for r, st in script_stats.items():
        cnt = st["count"]
        if cnt > 0:
            averaged_stats[r] = {
                "avg_char_len": round(st["char_len"] / cnt, 1),
                "avg_cyrillic_ratio": round(st["cyrillic"] / cnt, 3),
                "avg_latin_ratio": round(st["latin"] / cnt, 3),
                "avg_digit_ratio": round(st["digit"] / cnt, 3),
                "avg_glyph_explosion_ratio": round(st["explosion"] / cnt, 3),
            }

    return {
        "total_analyzed": len(rows),
        "reasons": dict(reasons_counter.most_common()),
        "script_stats": averaged_stats,
        "examples": dict(examples_by_reason),
    }


def generate_recommendations(overview: dict, analysis: dict) -> List[str]:
    recs = []
    appr = overview["chunks"]["approval"]
    reasons = analysis["reasons"]
    total = analysis["total_analyzed"]

    if total == 0:
        return ["No non-approved chunks found to analyze."]

    # 1. Pending evaluation
    null_count = appr.get("approved_null", 0)
    if null_count > 0:
        pct = (null_count / max(1, overview["chunks"]["total"])) * 100
        recs.append(
            f"PENDING EVALUATION: {null_count:,} chunks ({pct:.1f}%) have approved=NULL. "
            "These chunks were NOT rejected by the gate; the approver thread either was interrupted, "
            "still running, or throttled by domain limits."
        )

    # 2. Gate Language checks
    low_lang = reasons.get("low_english_latin_signal", 0) + reasons.get("non_english_language", 0)
    if low_lang / total > 0.15:
        recs.append(
            f"LANGUAGE / SCRIPT MISMATCH: {low_lang:,} sampled chunks ({low_lang/total*100:.1f}%) "
            "were rejected as low_english_latin_signal or non_english_language. "
            "If your corpus contains Russian or non-English text, verify that preprocess_translations.yaml "
            "has 'min_source_cyrillic_ratio: 0.30' and 'foreign_language_filter.allowed' includes Russian."
        )

    # 3. Extraction explosion
    exploded = reasons.get("extraction_exploded", 0)
    if exploded / total > 0.10:
        recs.append(
            f"EXTRACTION GLYPH EXPLOSION: {exploded:,} sampled chunks ({exploded/total*100:.1f}%) "
            "were rejected by extraction_integrity_filter (one glyph per line). "
            "This indicates PDF font/encoding failures in the text layer. Check config.yaml "
            "'extraction_fallback.enabled: true' with backend 'pymupdf4llm'."
        )

    # 4. LLM Approver rejections
    llm_rej = reasons.get("passes_current_gate (rejected by LLM approver or prior config)", 0)
    if llm_rej / total > 0.15:
        recs.append(
            f"LLM APPROVER / PRIOR GATE REJECTIONS: {llm_rej:,} sampled chunks ({llm_rej/total*100:.1f}%) "
            "PASS the current deterministic source-gate, but have approved=False in the database. "
            "They were either rejected by the semantic LLM approver (approval.llm.enabled: true) "
            "or an earlier gate version. Run 'uv run python reapprove_rejected_chunks.py' (dry-run) "
            "and '--apply' to reset eligible chunks."
        )

    # 5. Domain limits
    limits = overview["chunks"]["domain_clean_limits"]
    if limits:
        recs.append(
            f"DOMAIN CLEAN LIMITS: Active caps configured for domains {list(limits.keys())}. "
            "Check if any domain is currently blocked from further approvals."
        )

    return recs


def print_report(overview: dict, analysis: dict, recs: list[str]) -> None:
    print("=" * 80)
    print("  QUICK_PIPELINE PRODUCTION APPROVAL DIAGNOSTIC REPORT")
    print(f"  Generated at: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}")
    print("=" * 80)

    # Documents Summary
    docs = overview["documents"]
    print("\n[1] SOURCE DOCUMENTS")
    print(f"  Total documents:    {docs['total']:,}")
    for status, count in docs["by_status"].items():
        print(f"    - {status:<15}: {count:,}")
    if docs["quarantine_reasons"]:
        print("  Quarantine reasons:")
        for r, cnt in docs["quarantine_reasons"].items():
            print(f"    - {r:<25}: {cnt:,}")

    # Chunks Summary
    chunks = overview["chunks"]
    appr = chunks["approval"]
    print("\n[2] EXTRACTED CHUNKS & APPROVAL BREAKDOWN")
    print(f"  Total chunks:       {chunks['total']:,}")
    print(f"    - Approved (TRUE) : {appr['approved_true']:,} ({appr['approved_rate']*100:5.1f}%) [Ready/submitted for translation]")
    print(f"    - Rejected (FALSE): {appr['approved_false']:,} ({appr['rejected_rate']*100:5.1f}%) [Dropped pre-translation]")
    print(f"    - Pending (NULL)  : {appr['approved_null']:,} ({appr['null_rate']*100:5.1f}%) [Not yet evaluated or throttled]")

    # Domain Breakdown
    print("\n[3] PER-DOMAIN BREAKDOWN")
    print(f"  {'Domain':<24} {'Total':>9} {'Approved':>9} {'Rejected':>9} {'Pending':>9} {'Appr%':>7}")
    print("  " + "-" * 69)
    for dom, dstats in chunks["by_domain"].items():
        tot = dstats["total"]
        ap = dstats["approved"]
        rj = dstats["rejected"]
        nl = dstats["null"]
        rate = (ap / tot * 100) if tot else 0.0
        print(f"  {dom[:24]:<24} {tot:>9,} {ap:>9,} {rj:>9,} {nl:>9,} {rate:>6.1f}%")

    # Non-Approved Analysis
    print(f"\n[4] REASON ANALYSIS ON NON-APPROVED CHUNKS ({analysis['total_analyzed']:,} sampled)")
    print(f"  {'Verdict / Reason':<45} {'Count':>8} {'Share%':>7} {'Avg Cyr':>8} {'Avg Lat':>8}")
    print("  " + "-" * 78)
    total_samp = max(1, analysis["total_analyzed"])
    for r, cnt in analysis["reasons"].items():
        st = analysis["script_stats"].get(r, {})
        cyr = f"{st.get('avg_cyrillic_ratio', 0.0):.2f}" if st else "  -"
        lat = f"{st.get('avg_latin_ratio', 0.0):.2f}" if st else "  -"
        print(f"  {r[:45]:<45} {cnt:>8,} {cnt/total_samp*100:>6.1f}% {cyr:>8} {lat:>8}")

    # Examples Preview
    print("\n[5] SAMPLE CHUNK SNIPPETS PER TOP REASON")
    for r, examples in list(analysis["examples"].items())[:6]:
        print(f"\n  -- Reason: {r} (Sample preview)")
        for ex in examples[:2]:
            print(f"     [doc {ex['doc_id']}:{ex['chunk_idx']} | dom: {ex['domain']} | db_appr: {ex['approved_in_db']}]")
            print(f"     \"{ex['preview']}\"")

    # Actionable Recommendations
    print("\n[6] KEY FINDINGS & RECOMMENDED ACTIONS")
    for i, rec in enumerate(recs, 1):
        print(f"  {i}. {rec}")
    print("\n" + "=" * 80)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config.yaml", help="Path to config.yaml")
    parser.add_argument("--gate-config", default="preprocess_translations.yaml", help="Path to preprocess YAML")
    parser.add_argument("--sample", type=int, default=5000, help="Sample size of non-approved chunks (0 = all)")
    parser.add_argument("--all", action="store_true", help="Analyze ALL non-approved chunks without sampling")
    parser.add_argument("--only-rejected", action="store_true", help="Only analyze chunks with approved=False")
    parser.add_argument("--only-null", action="store_true", help="Only analyze chunks with approved=NULL")
    parser.add_argument("--domain", help="Filter analysis to a specific domain")
    parser.add_argument("--out-dir", default="scripts/out", help="Directory to save diagnosis JSON")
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
    math_protection_cfg = cfg.get("translate", {}).get("math_protection", {})
    math_protection_enabled = bool(
        math_protection_cfg.get("enabled", False)
        if isinstance(math_protection_cfg, dict)
        else False
    )

    db = DBManager(db_url)

    # 1. DB Overview
    overview = get_db_overview(db, cfg)

    # 2. Fetch rows to inspect
    sample_size = 0 if args.all else args.sample
    rows = sample_non_approved_chunks(
        db,
        sample_size=sample_size,
        only_rejected=args.only_rejected,
        only_null=args.only_null,
        domain=args.domain,
    )

    # 3. Analyze
    analysis = analyze_chunks(
        rows,
        chunks_dir=chunks_dir,
        gate_cfg=gate_cfg,
        math_protection_enabled=math_protection_enabled,
    )

    # 4. Generate recommendations
    recs = generate_recommendations(overview, analysis)

    # 5. Print report
    print_report(overview, analysis, recs)

    # 6. Save JSON
    os.makedirs(args.out_dir, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_file = os.path.join(args.out_dir, f"approval_diagnosis_{ts}.json")
    with open(out_file, "w", encoding="utf-8") as f:
        json.dump(
            {
                "timestamp": ts,
                "overview": overview,
                "analysis": {
                    "total_analyzed": analysis["total_analyzed"],
                    "reasons": analysis["reasons"],
                    "script_stats": analysis["script_stats"],
                    "examples": analysis["examples"],
                },
                "recommendations": recs,
            },
            f,
            indent=2,
            ensure_ascii=False,
        )
    print(f"\nFull diagnostic JSON saved to: {out_file}\n")


if __name__ == "__main__":
    main()
