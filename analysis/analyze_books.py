#!/usr/bin/env python3
"""Deep-dive quality analysis of the books corpus (analysis-only, no pipeline state).

`scripts/books_readiness_report.py` answers "does it ingest, and what does the
gate reject?". This script answers the harder question: **is what the gate
APPROVES actually translatable prose?** The source gate is deterministic and
EN-only, so it cannot see the failure mode that hurt the standards corpus —
text that is structurally valid English characters but semantically shredded
(interleaved columns, formula debris, running headers, index fragments). Those
chunks pass the gate and reach the translator.

So on top of the real gate it layers *advisory* quality flags (nothing here is a
gate rule, nothing is proposed as one) and reports:

  * chunk-length distribution — tiny chunks mean the book was fragmented, which
    inflates translation cost and starves the translator of context;
  * advisory flags on APPROVED chunks (column salad, math debris, index-like,
    header/footer noise, foreign) — the LLM-gap population;
  * side-by-side extraction comparison (plain vs pymupdf4llm) on request;
  * verbatim samples so the numbers can be checked by eye.

Usage (repository root):

    uv run python analysis/analyze_books.py --root books
    uv run python analysis/analyze_books.py --root books --compare-extractors
    uv run python analysis/analyze_books.py --root books --dump-samples 25
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from source_gate import source_gate_reason  # noqa: E402
from translate_text import split_into_chunks, split_markdown_into_chunks  # noqa: E402
from scripts.books_readiness_report import (  # noqa: E402
    _extract_with_fallback,
    advisory_flags,
    discover,
    gate_config_for,
    load_pipeline_config,
)

OUT_DIR = Path(__file__).resolve().parent / "out"

# The advisory flags themselves live in scripts/books_readiness_report.py so the
# prod-side report and this dev-side deep dive measure the exact same thing:
# ADVISORY_FLAGS / advisory_flags, imported above.

# ---------------------------------------------------------------------------


def chunk_document(abs_path, cfg, source_cfg, gate_cfg, math_enabled):
    """Extract + chunk one PDF the way the ingester would. Returns (chunks, meta)."""

    def block_gate(text):
        return source_gate_reason(text, gate_cfg, math_protection_enabled=math_enabled)

    result, explosion, fallback_ran, backend = _extract_with_fallback(abs_path, source_cfg)
    max_chars = int(cfg["max_chars"])
    if result.is_markdown:
        chunks = split_markdown_into_chunks(result.text, max_chars, block_gate=block_gate)
    else:
        chunks = split_into_chunks(result.text, max_chars)
    meta = {
        "backend": backend,
        "pages": result.page_count,
        "doc_explosion": round(explosion, 4),
        "fallback_ran": fallback_ran,
        "text_chars": len(result.text.strip()),
    }
    return chunks, meta


def buckets(lengths, edges=(0, 100, 300, 800, 2000, 4001)):
    out = {}
    for lo, hi in zip(edges, edges[1:]):
        label = f"{lo}-{hi - 1}"
        out[label] = sum(1 for v in lengths if lo <= v < hi)
    return out


def analyze(rel_path, abs_path, domain, cfg, source_cfg, gate_cfg, math_enabled, dump_samples):
    chunks, meta = chunk_document(abs_path, cfg, source_cfg, gate_cfg, math_enabled)
    approved, rejected = [], []
    reasons = {}
    for text in chunks:
        reason = source_gate_reason(text, gate_cfg, math_protection_enabled=math_enabled)
        if reason:
            reasons[reason] = reasons.get(reason, 0) + 1
            rejected.append((reason, text))
        else:
            approved.append(text)

    flag_counts = {}
    flagged_samples = {}
    for text in approved:
        for flag in advisory_flags(text):
            flag_counts[flag] = flag_counts.get(flag, 0) + 1
            flagged_samples.setdefault(flag, [])
            if len(flagged_samples[flag]) < 3:
                flagged_samples[flag].append(text[:500])

    lengths = [len(c) for c in chunks]
    approved_lengths = [len(c) for c in approved]
    clean_approved = [
        c for c in approved if not advisory_flags(c)
    ]
    record = {
        "rel_path": rel_path,
        "domain": domain,
        **meta,
        "chunks": len(chunks),
        "approved": len(approved),
        "approved_pct": round(100.0 * len(approved) / len(chunks), 2) if chunks else 0.0,
        "gate_reasons": dict(sorted(reasons.items(), key=lambda kv: -kv[1])),
        "chunk_len_median": int(statistics.median(lengths)) if lengths else 0,
        "chunk_len_mean": int(statistics.fmean(lengths)) if lengths else 0,
        "approved_len_median": int(statistics.median(approved_lengths)) if approved_lengths else 0,
        "length_buckets": buckets(lengths),
        "approved_length_buckets": buckets(approved_lengths),
        # Sub-100-char approved chunks are the waste population: a translation
        # call whose source is a fragment ("n=1", a running header) costs a full
        # request and reliably comes back as an untranslated echo.
        "approved_under_100_chars": sum(1 for v in approved_lengths if v < 100),
        "chars_per_page": int(meta["text_chars"] / max(meta["pages"], 1)),
        "advisory_flags_on_approved": dict(sorted(flag_counts.items(), key=lambda kv: -kv[1])),
        "advisory_flagged_approved": sum(1 for c in approved if advisory_flags(c)),
        "clean_approved": len(clean_approved),
        "clean_approved_pct": round(100.0 * len(clean_approved) / len(chunks), 2) if chunks else 0.0,
        "samples": {
            "approved_clean": [c[:600] for c in clean_approved[:dump_samples]],
            "approved_flagged": flagged_samples,
            "rejected": {
                reason: [t[:400] for r, t in rejected if r == reason][:3]
                for reason in reasons
            },
        },
    }
    return record


def compare_extractors(abs_path, cfg, source_cfg, gate_cfg, math_enabled):
    """Measure plain vs pymupdf4llm on one document (approved dense chars is the
    metric that matters; clean% is misleading, see analysis/REPORT.md §6)."""
    out = {}
    for backend in ("plain", "pymupdf4llm"):
        variant = dict(source_cfg)
        variant["extractor"] = backend
        variant["extraction_fallback"] = {"enabled": False}
        try:
            chunks, meta = chunk_document(abs_path, cfg, variant, gate_cfg, math_enabled)
        except Exception as e:
            out[backend] = {"error": f"{type(e).__name__}: {e}"}
            continue
        approved = [
            c
            for c in chunks
            if not source_gate_reason(c, gate_cfg, math_protection_enabled=math_enabled)
        ]
        out[backend] = {
            **meta,
            "chunks": len(chunks),
            "approved": len(approved),
            "approved_dense_chars": sum(
                sum(1 for ch in c if not ch.isspace()) for c in approved
            ),
            "approved_flagged": sum(1 for c in approved if advisory_flags(c)),
            "median_chunk_chars": int(statistics.median([len(c) for c in chunks])) if chunks else 0,
        }
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--root", default=str(REPO_ROOT / "books"))
    parser.add_argument("--config", default=str(REPO_ROOT / "config.yaml"))
    parser.add_argument("--limit", type=int)
    parser.add_argument("--dump-samples", type=int, default=5)
    parser.add_argument("--compare-extractors", action="store_true")
    parser.add_argument("--out", default=str(OUT_DIR / "books_quality.json"))
    args = parser.parse_args(argv)

    cfg = load_pipeline_config(args.config)
    source_cfg = dict(cfg["source"])
    gate_cfg, math_enabled = gate_config_for(cfg)
    mapped, unmapped = discover(args.root, dict(source_cfg.get("domain_dirs", {})))
    if args.limit:
        mapped = mapped[: args.limit]
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    print(f"root={args.root}  pdfs={len(mapped)}  unmapped_dirs={unmapped or '{}'}\n")
    records = []
    for rel_path, abs_path, domain in mapped:
        print(f"-> {rel_path}", flush=True)
        rec = analyze(
            rel_path, abs_path, domain, cfg, source_cfg, gate_cfg, math_enabled, args.dump_samples
        )
        if args.compare_extractors:
            rec["extractor_comparison"] = compare_extractors(
                abs_path, cfg, source_cfg, gate_cfg, math_enabled
            )
        records.append(rec)
        print(
            f"   pages={rec['pages']} chars/page={rec['chars_per_page']} "
            f"chunks={rec['chunks']} median={rec['chunk_len_median']} "
            f"approved={rec['approved_pct']}% clean_approved={rec['clean_approved_pct']}% "
            f"flags={rec['advisory_flags_on_approved']}"
        )

    Path(args.out).write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")

    tot_chunks = sum(r["chunks"] for r in records)
    tot_approved = sum(r["approved"] for r in records)
    tot_clean = sum(r["clean_approved"] for r in records)
    flags = {}
    for r in records:
        for k, v in r["advisory_flags_on_approved"].items():
            flags[k] = flags.get(k, 0) + v
    print("\n=== CORPUS QUALITY ===")
    print(f"chunks                    : {tot_chunks}")
    print(f"gate-approved             : {tot_approved} ({100.0 * tot_approved / max(tot_chunks,1):.1f}%)")
    print(f"approved AND flag-free    : {tot_clean} ({100.0 * tot_clean / max(tot_chunks,1):.1f}%)")
    tiny = sum(r["approved_under_100_chars"] for r in records)
    print(f"approved but <100 chars    : {tiny} ({100.0 * tiny / max(tot_approved,1):.1f}% of approved)")
    print("advisory flags on approved chunks (LLM-gap population):")
    for k, v in sorted(flags.items(), key=lambda kv: -kv[1]):
        print(f"   {k:<20} {v:>7}  {100.0 * v / max(tot_approved,1):5.1f}% of approved")
    print(f"\nwrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
