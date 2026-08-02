#!/usr/bin/env python3
"""Smoke-test `plain` vs `pymupdf4llm` extraction on local PDFs, end to end.

analysis/REPORT.md section 8 concluded "keep plain", but that measurement predates
the gate-aware markdown packing (179f38d) that resolved its main blocker. This
re-measures the CURRENTLY SHIPPED path -- real `extractors.extract`, the real
chunker each backend selects in `pdf_ingester`, the real `source_gate` -- and
adds the metric section 8 never tracked: glyph explosion, the defect that makes the
translator echo its input untranslated.

Per backend and document it reports:
  * glyph explosion  -- share of chunks that are mostly single-character lines
  * chunk count      -- the section 6 cost regression; must stay near the plain baseline
  * size profile     -- median/min chunk chars
  * gate outcome     -- clean share and top reject reasons

Read-only; touches no pipeline state. Usage:
    python scripts/smoke_extractor_compare.py --pdf-dir stds
"""

import argparse
import glob
import json
import os
import statistics
import sys
import time
from collections import Counter

import pymupdf

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import extractors  # noqa: E402
import preprocess_translations as pp  # noqa: E402
from source_gate import source_gate_reason  # noqa: E402
from translate_text import split_into_chunks, split_markdown_into_chunks  # noqa: E402

DEFAULT_BACKENDS = ("plain", "pymupdf4llm")


def explosion_ratio(text):
    """Share of non-empty lines holding a single character (per-glyph extraction)."""
    lines = [ln.strip() for ln in text.splitlines()]
    lines = [ln for ln in lines if ln]
    if not lines:
        return 0.0
    return sum(1 for ln in lines if len(ln) == 1) / len(lines)


def is_exploded(text, min_lines=4, threshold=0.5):
    lines = [ln for ln in (l.strip() for l in text.splitlines()) if ln]
    return len(lines) >= min_lines and explosion_ratio(text) >= threshold


def chunk_for_backend(result, max_chars, gate):
    if result.is_markdown:
        return split_markdown_into_chunks(result.text, max_chars, block_gate=gate)
    return split_into_chunks(result.text, max_chars)


def analyze(path, backend, cfg, max_chars, options=None):
    gate = lambda text: source_gate_reason(text, cfg)  # noqa: E731
    started = time.monotonic()
    result = extractors.extract(path, backend, options)
    extract_seconds = time.monotonic() - started
    chunks = chunk_for_backend(result, max_chars, gate)
    if not chunks:
        return None

    sizes = [len(c) for c in chunks]
    reasons = Counter()
    clean = 0
    exploded = 0
    exploded_clean = 0
    approved_words = 0
    approved_chars = 0
    approved_dense_chars = 0
    for chunk in chunks:
        blown = is_exploded(chunk)
        exploded += blown
        reason = gate(chunk)
        if reason:
            reasons[reason] += 1
        else:
            clean += 1
            # Volume of prose that actually reaches translation. This, not
            # clean%, is the comparable metric across backends: table-cell
            # decomposition inflates the chunk count with junk that is
            # correctly rejected, which drags clean% down without losing prose.
            approved_words += len(chunk.split())
            approved_chars += len(chunk)
            # Glyph-exploded text inflates BOTH counts above: "S\nt\na\nte"
            # scores 4 words and 8 chars for one 5-letter word. Non-whitespace
            # characters are the only volume measure that survives the defect,
            # so backend comparison must be read off THIS column.
            approved_dense_chars += len("".join(chunk.split()))
            # The dangerous cell: broken text the gate approves. These become
            # the passthrough/garbage translations seen in the export.
            exploded_clean += blown

    return {
        "backend": backend,
        "pages": result.page_count,
        "is_markdown": result.is_markdown,
        "extract_seconds": round(extract_seconds, 2),
        "seconds_per_page": round(extract_seconds / max(result.page_count, 1), 3),
        "approved_words": approved_words,
        "approved_chars": approved_chars,
        "approved_dense_chars": approved_dense_chars,
        "doc_explosion": round(explosion_ratio(result.text), 3),
        "chunks": len(chunks),
        "median_chars": int(statistics.median(sizes)),
        "min_chars": min(sizes),
        "max_chars": max(sizes),
        "clean": clean,
        "clean_pct": round(100.0 * clean / len(chunks), 1),
        "exploded_chunks": exploded,
        "exploded_pct": round(100.0 * exploded / len(chunks), 1),
        "exploded_and_approved": exploded_clean,
        "exploded_and_approved_pct": round(100.0 * exploded_clean / len(chunks), 1),
        "top_reasons": reasons.most_common(5),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pdf-dir", default="stds")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--gate-config", default="preprocess_translations.yaml")
    parser.add_argument("--out-dir", default="scripts/out")
    parser.add_argument(
        "--backends",
        default=",".join(DEFAULT_BACKENDS),
        help="comma-separated backends, e.g. plain,pymupdf4llm,docling "
        "(docling is PROD-ONLY: torch + ~1-2GB weights)",
    )
    parser.add_argument(
        "--extractor-options",
        default="",
        help='JSON of per-backend options, e.g. \'{"docling": {"artifacts_path": "/opt/docling-models"}}\'',
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=0,
        help="skip PDFs with more pages than this (docling on a 1670-page book is hours)",
    )
    args = parser.parse_args()

    backends = [b.strip() for b in args.backends.split(",") if b.strip()]
    options_by_backend = json.loads(args.extractor_options) if args.extractor_options else {}

    cfg = pp.load_config(args.gate_config)
    with open(args.config, "r", encoding="utf-8") as f:
        import yaml

        app_cfg = yaml.safe_load(f)
    max_chars = int(app_cfg.get("translate", {}).get("max_chars", 4000))

    pdfs = sorted(glob.glob(os.path.join(args.pdf_dir, "**", "*.pdf"), recursive=True))
    if not pdfs:
        print(f"no PDFs under {args.pdf_dir}")
        return
    print(f"{len(pdfs)} PDF(s), max_chars={max_chars}\n")

    rows = []
    failures = []
    for path in pdfs:
        name = os.path.basename(path)[:58]
        if args.max_pages:
            try:
                with pymupdf.open(path) as doc:
                    if doc.page_count > args.max_pages:
                        print(f"== {name}\n  skipped ({doc.page_count} pages > --max-pages)\n")
                        continue
            except Exception as exc:
                print(f"== {name}\n  page-count probe failed: {exc}\n")
        print(f"== {name}")
        print(
            f"{'backend':<14}{'pages':>6}{'chunks':>8}{'median':>8}{'min':>6}"
            f"{'clean%':>8}{'dense_chars':>13}{'exploded%':>11}{'expl+appr':>11}{'sec/pg':>8}"
        )
        for backend in backends:
            try:
                stats = analyze(
                    path, backend, cfg, max_chars, options_by_backend.get(backend)
                )
            except Exception as exc:
                print(f"{backend:<14}FAILED: {type(exc).__name__}: {exc}")
                failures.append(
                    {
                        "pdf": name,
                        "backend": backend,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
                continue
            if stats is None:
                print(f"{backend:<14}no chunks")
                failures.append({"pdf": name, "backend": backend, "error": "no chunks"})
                continue
            stats["pdf"] = name
            rows.append(stats)
            print(
                f"{backend:<14}{stats['pages']:>6}{stats['chunks']:>8}"
                f"{stats['median_chars']:>8}{stats['min_chars']:>6}"
                f"{stats['clean_pct']:>8}{stats['approved_dense_chars']:>13}"
                f"{stats['exploded_pct']:>11}{stats['exploded_and_approved_pct']:>11}"
                f"{stats['seconds_per_page']:>8}"
            )
            print(f"{'':<14}reasons: {stats['top_reasons']}")
        print()

    print("== aggregate ==")
    print(
        f"{'backend':<14}{'chunks':>9}{'clean':>9}{'clean%':>9}{'dense_chars':>13}"
        f"{'exploded':>10}{'expl+appr':>11}{'extract_s':>11}"
    )
    # Compare over documents that every SUCCEEDING backend processed. Keying on
    # len(backends) instead would blank the whole aggregate when one backend
    # fails everywhere -- hiding the comparison that did work.
    produced = [b for b in backends if any(r["backend"] == b for r in rows)]
    common = {
        r["pdf"]
        for r in rows
        if sum(1 for x in rows if x["pdf"] == r["pdf"]) == len(produced)
    }
    for backend in produced:
        subset = [r for r in rows if r["backend"] == backend and r["pdf"] in common]
        if not subset:
            continue
        chunks = sum(r["chunks"] for r in subset)
        clean = sum(r["clean"] for r in subset)
        print(
            f"{backend:<14}{chunks:>9}{clean:>9}{round(100.0 * clean / chunks, 1):>9}"
            f"{sum(r['approved_dense_chars'] for r in subset):>13}"
            f"{sum(r['exploded_chunks'] for r in subset):>10}"
            f"{sum(r['exploded_and_approved'] for r in subset):>11}"
            f"{round(sum(r['extract_seconds'] for r in subset), 1):>11}"
        )
    print(f"  (aggregate over {len(common)} doc(s) processed by every backend)")
    print(
        "\n  expl+appr  = glyph-shredded chunks the gate APPROVES -> these are what "
        "the translator echoes back untranslated. Drive this to 0.\n"
        "  dense_chars = non-whitespace chars in APPROVED chunks -- the volume of prose "
        "actually reaching translation. Compare backends on THIS.\n"
        "               clean% is misleading (table-cell decomposition inflates the "
        "chunk count with junk that is correctly rejected); word/char counts are\n"
        "               misleading too, because glyph explosion inflates both."
    )

    os.makedirs(args.out_dir, exist_ok=True)
    out_path = os.path.join(args.out_dir, "extractor_smoke.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(
            {"max_chars": max_chars, "rows": rows, "failures": failures},
            f,
            ensure_ascii=False,
            indent=2,
        )
    print(f"\nwrote {out_path}")


if __name__ == "__main__":
    main()
