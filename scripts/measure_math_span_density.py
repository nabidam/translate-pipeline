"""Read-only: how dense is the math in the chunks that fail the math contract?

Feeds Phase 6 T3 (`docs/ROADMAP_ZH_PAPERS_QUALITY_2026-12-19.md` §7d). It joins
the pre-split chunk cache with a CSV of `id,document_id,chunk_idx,status` and
reports, per metric, what a cap would have caught.

The reason to look at a *share* rather than a count: a chunk with 40 protected
spans in 12k characters is ordinary prose, and capping it would split text that
translates fine. What the failing chunks share is span density, so the candidate
caps are spans-per-1000-chars and protected-character share.

    python scripts/measure_math_span_density.py \
        --chunks-dir /path/to/translate_chunks --rows chunks.csv

Writes nothing. Percentiles and the sweep are printed to stdout.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from math_protection import mask


def load_texts(chunks_dir, document_id):
    path = os.path.join(chunks_dir, f"doc_{document_id}.chunks.jsonl")
    entry = None
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                entry = json.loads(line)
    if entry is None:
        return []
    return entry.get("chunks") or []


def collect(chunks_dir, rows_path):
    """Return one dict per chunk row: status plus the three density metrics."""
    by_doc = {}
    with open(rows_path, newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            doc = int(row["document_id"])
            by_doc.setdefault(doc, []).append(row)

    records = []
    for doc, doc_rows in sorted(by_doc.items()):
        texts = load_texts(chunks_dir, doc)
        for row in doc_rows:
            idx = int(row["chunk_idx"])
            if idx >= len(texts):
                continue
            text = texts[idx]
            result = mask(text)
            spans = len(result.manifest.spans) if result.manifest else 0
            protected_chars = (
                sum(len(span.raw) for span in result.manifest.spans)
                if result.manifest
                else 0
            )
            records.append(
                {
                    "id": int(row["id"]),
                    "document_id": doc,
                    "chunk_idx": idx,
                    "status": row["status"],
                    "chars": len(text),
                    "spans": spans,
                    "dollars": text.count("$"),
                    "protected_chars": protected_chars,
                    "per_1k": (spans * 1000.0 / len(text)) if text else 0.0,
                    "share": (protected_chars / len(text)) if text else 0.0,
                }
            )
    return records


def percentiles(values):
    if not values:
        return {}
    ordered = sorted(values)
    out = {}
    for label, q in (
        ("p10", 0.10),
        ("p25", 0.25),
        ("p50", 0.50),
        ("p75", 0.75),
        ("p90", 0.90),
        ("p99", 0.99),
    ):
        pos = min(len(ordered) - 1, round(q * (len(ordered) - 1)))
        out[label] = ordered[pos]
    out["max"] = ordered[-1]
    return out


def describe(label, records, key):
    values = [r[key] for r in records]
    stats = percentiles(values)
    if not values:
        print(f"  {label:<6} n=0")
        return
    print(
        f"  {label:<6} n={len(values):<5} "
        + " ".join(
            f"{k}={v:.2f}" if isinstance(v, float) else f"{k}={v}"
            for k, v in stats.items()
        )
        + f" mean={statistics.fmean(values):.2f}"
    )


def sweep(records, key, caps):
    failed = [r for r in records if r["status"] == "FAILED"]
    clean = [r for r in records if r["status"] == "DONE"]
    print(f"\n  sweep on {key}: cap -> caught(failed), split(clean)")
    for cap in caps:
        caught = sum(1 for r in failed if r[key] > cap)
        touched = sum(1 for r in clean if r[key] > cap)
        recall = f"{100.0 * caught / len(failed):5.1f}%" if failed else "  n/a"
        cost = f"{100.0 * touched / len(clean):5.1f}%" if clean else "  n/a"
        print(
            f"    cap {cap:>8.2f}: recall {recall} ({caught}/{len(failed)})  "
            f"clean split {cost} ({touched}/{len(clean)})"
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chunks-dir", required=True)
    parser.add_argument(
        "--rows", required=True, help="CSV: id,document_id,chunk_idx,status"
    )
    parser.add_argument("--document", type=int, action="append", default=None)
    args = parser.parse_args(argv)

    records = collect(args.chunks_dir, args.rows)
    if args.document:
        wanted = set(args.document)
        records = [r for r in records if r["document_id"] in wanted]
    if not records:
        print("no chunks matched", file=sys.stderr)
        return 2

    failed = [r for r in records if r["status"] == "FAILED"]
    clean = [r for r in records if r["status"] == "DONE"]
    print(f"chunks={len(records)} failed={len(failed)} done={len(clean)}")
    for doc in sorted({r["document_id"] for r in records}):
        doc_records = [r for r in records if r["document_id"] == doc]
        doc_failed = sum(1 for r in doc_records if r["status"] == "FAILED")
        print(f"  doc {doc}: n={len(doc_records)} failed={doc_failed}")

    for key in ("chars", "spans", "dollars", "per_1k", "share"):
        print(f"\n{key}")
        describe("fail", failed, key)
        describe("done", clean, key)

    sweep(records, "spans", [10, 20, 30, 40, 50, 60, 80])
    sweep(records, "per_1k", [4, 6, 8, 10, 12, 16, 20])
    sweep(records, "share", [0.05, 0.10, 0.15, 0.20, 0.25, 0.30, 0.40])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
