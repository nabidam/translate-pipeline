#!/usr/bin/env python3
"""Compare two `books_readiness_report.py` runs and decide, per document.

Run the readiness report twice over the same PDF tree with different
`--extractor` values, then point this at the two output directories. It joins
the per-document reports on `rel_path` and answers the only question that
matters: *for each book, which extraction backend delivers more usable text in
fewer translation requests?*

The decisive metric is **approved dense characters** — never the gate approval
rate. The markdown backends isolate every junk unit into its own chunk, so their
approval *rate* collapses while the retained text is unchanged; judging by rate
picks the wrong backend every time (analysis/REPORT.md §6, analysis/BOOKS_REPORT.md).

A document is called for the candidate when it retains at least
``--min-retention`` of the baseline's approved characters AND needs fewer
approved chunks (= fewer translation requests). Documents that lose text are
listed separately as regressions, whatever the request saving.

Read-only; writes only ``--out``.

    uv run python scripts/compare_books_backends.py \\
        --baseline scripts/out/books \\
        --candidate scripts/out/books-md
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

# Documents below this are too small for the ratio to mean anything; they are
# reported but never drive the corpus verdict.
MIN_CHARS_FOR_VERDICT = 20_000


def load_run(out_dir: Path) -> tuple[dict, dict]:
    """Return ({rel_path: doc_record}, summary) for one readiness-report run."""
    docs_dir = out_dir / "docs"
    if not docs_dir.is_dir():
        raise SystemExit(f"{out_dir} has no docs/ subdirectory — not a report output dir")
    docs = {}
    for path in sorted(docs_dir.glob("*.json")):
        record = json.loads(path.read_text(encoding="utf-8"))
        docs[record["rel_path"]] = record
    summary_path = out_dir / "summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.exists() else {}
    return docs, summary


def pct_delta(new: float, old: float) -> float:
    if not old:
        return 0.0 if not new else 100.0
    return round(100.0 * (new - old) / old, 1)


def compare_document(base: dict, cand: dict, min_retention: float) -> dict:
    """Compare one document across the two runs."""
    row = {
        "rel_path": base["rel_path"],
        "domain": base.get("domain"),
        "base_outcome": base.get("outcome"),
        "cand_outcome": cand.get("outcome"),
    }
    if base.get("outcome") != "ingested" or cand.get("outcome") != "ingested":
        # One side never produced chunks (quarantine or extraction error): the
        # side that ingested wins by default, and it is worth a human look.
        row["verdict"] = (
            "candidate" if cand.get("outcome") == "ingested" else "baseline"
        )
        row["note"] = (
            f"outcome differs: {base.get('outcome')} -> {cand.get('outcome')} "
            f"({cand.get('quarantine_reason') or cand.get('error') or ''})".strip()
        )
        return row

    base_chars = base["approved_dense_chars"]
    cand_chars = cand["approved_dense_chars"]
    base_reqs = base["approved_chunks"]
    cand_reqs = cand["approved_chunks"]
    retention = (cand_chars / base_chars) if base_chars else 0.0

    row.update(
        {
            "pages": base.get("page_count"),
            "base_chunks": base["chunks"],
            "cand_chunks": cand["chunks"],
            "base_approved_chunks": base_reqs,
            "cand_approved_chunks": cand_reqs,
            "requests_delta_pct": pct_delta(cand_reqs, base_reqs),
            "base_approved_chars": base_chars,
            "cand_approved_chars": cand_chars,
            "retention": round(retention, 4),
            "chars_delta_pct": pct_delta(cand_chars, base_chars),
            "base_median_approved": base.get("median_approved_chunk_chars"),
            "cand_median_approved": cand.get("median_approved_chunk_chars"),
            "base_tiny": base.get("approved_tiny_chunks"),
            "cand_tiny": cand.get("approved_tiny_chunks"),
            "base_flagged": base.get("advisory_flagged_approved"),
            "cand_flagged": cand.get("advisory_flagged_approved"),
            "base_fragmented": base.get("fragmented"),
            "cand_fragmented": cand.get("fragmented"),
        }
    )

    if retention < min_retention:
        row["verdict"] = "baseline"
        row["note"] = f"candidate loses {100 * (1 - retention):.1f}% of approved text"
    elif cand_reqs < base_reqs:
        row["verdict"] = "candidate"
        row["note"] = (
            f"same text ({100 * retention:.1f}%), "
            f"{base_reqs - cand_reqs} fewer translation requests"
        )
    elif cand_chars > base_chars:
        row["verdict"] = "candidate"
        row["note"] = f"more text (+{row['chars_delta_pct']}%), no request saving"
    else:
        row["verdict"] = "baseline"
        row["note"] = "no gain"
    return row


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--baseline", required=True, help="report out-dir, e.g. the plain run")
    parser.add_argument("--candidate", required=True, help="report out-dir, e.g. the pymupdf4llm run")
    parser.add_argument(
        "--min-retention",
        type=float,
        default=0.95,
        help="candidate must keep this share of baseline approved chars (default 0.95)",
    )
    parser.add_argument("--out", default="scripts/out/books_backend_comparison")
    args = parser.parse_args(argv)

    base_docs, base_summary = load_run(Path(args.baseline))
    cand_docs, cand_summary = load_run(Path(args.candidate))

    only_base = sorted(set(base_docs) - set(cand_docs))
    only_cand = sorted(set(cand_docs) - set(base_docs))
    shared = sorted(set(base_docs) & set(cand_docs))
    if not shared:
        raise SystemExit("the two runs share no documents — different --root?")

    rows = [
        compare_document(base_docs[rel], cand_docs[rel], args.min_retention) for rel in shared
    ]

    scored = [r for r in rows if r.get("base_approved_chars", 0) >= MIN_CHARS_FOR_VERDICT]
    regressions = [r for r in rows if r["verdict"] == "baseline" and "loses" in r.get("note", "")]
    wins = [r for r in rows if r["verdict"] == "candidate"]

    # Corpus totals are computed ONLY over documents both runs ingested. A book
    # that errored or timed out on one side contributes zero characters there,
    # which reads as "this backend loses text" when the real cause is a broken
    # PDF or a timeout — that would push the corpus verdict on evidence about
    # the environment rather than about extraction quality. One-sided outcomes
    # are counted and listed instead.
    comparable = [
        r for r in rows if r["base_outcome"] == "ingested" and r["cand_outcome"] == "ingested"
    ]
    one_sided = [r for r in rows if r not in comparable]

    base_chars = sum(r["base_approved_chars"] for r in comparable)
    cand_chars = sum(r["cand_approved_chars"] for r in comparable)
    base_reqs = sum(r["base_approved_chunks"] for r in comparable)
    cand_reqs = sum(r["cand_approved_chunks"] for r in comparable)
    base_flagged = sum(r.get("base_flagged", 0) or 0 for r in comparable)
    cand_flagged = sum(r.get("cand_flagged", 0) or 0 for r in comparable)

    corpus_retention = (cand_chars / base_chars) if base_chars else 0.0
    verdict = (
        "candidate"
        if corpus_retention >= args.min_retention and cand_reqs < base_reqs
        else "baseline"
    )

    out = {
        "baseline": {"dir": args.baseline, "extractor": base_summary.get("extractor")},
        "candidate": {"dir": args.candidate, "extractor": cand_summary.get("extractor")},
        "documents_compared": len(shared),
        "documents_in_corpus_totals": len(comparable),
        "only_in_baseline": only_base,
        "only_in_candidate": only_cand,
        "one_sided_outcomes": [
            {
                "rel_path": r["rel_path"],
                "baseline": r["base_outcome"],
                "candidate": r["cand_outcome"],
                "note": r.get("note"),
            }
            for r in one_sided
        ],
        "corpus": {
            "base_approved_chars": base_chars,
            "cand_approved_chars": cand_chars,
            "retention": round(corpus_retention, 4),
            "base_translation_requests": base_reqs,
            "cand_translation_requests": cand_reqs,
            "requests_delta_pct": pct_delta(cand_reqs, base_reqs),
            "base_flagged_approved": base_flagged,
            "cand_flagged_approved": cand_flagged,
            "verdict": verdict,
        },
        "documents_won_by_candidate": len(wins),
        "documents_won_by_baseline": len(rows) - len(wins),
        "regressions": regressions,
        "rows": sorted(rows, key=lambda r: r.get("retention", 1.0)),
    }

    out_base = Path(args.out)
    out_base.parent.mkdir(parents=True, exist_ok=True)
    out_base.with_suffix(".json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    fields = [
        "rel_path", "domain", "verdict", "retention", "chars_delta_pct",
        "requests_delta_pct", "base_approved_chunks", "cand_approved_chunks",
        "base_approved_chars", "cand_approved_chars", "base_median_approved",
        "cand_median_approved", "base_tiny", "cand_tiny", "base_flagged",
        "cand_flagged", "base_fragmented", "cand_fragmented", "note",
    ]
    with open(out_base.with_suffix(".csv"), "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(out["rows"])

    base_name = base_summary.get("extractor", "baseline")
    cand_name = cand_summary.get("extractor", "candidate")
    print(f"\n=== {base_name} (baseline) vs {cand_name} (candidate) ===")
    print(f"documents compared     : {len(shared)}")
    print(f"  in corpus totals     : {len(comparable)} (both runs ingested)")
    if only_base or only_cand:
        print(f"  only in baseline     : {len(only_base)}")
        print(f"  only in candidate    : {len(only_cand)}")
    if one_sided:
        print(f"  one-sided outcomes   : {len(one_sided)} (excluded from totals)")
        for r in one_sided[:15]:
            print(f"     {r['base_outcome']} -> {r['cand_outcome']}  {r['rel_path']}")
    print(f"approved chars         : {base_chars} -> {cand_chars} "
          f"(retention {100 * corpus_retention:.1f}%)")
    print(f"translation requests   : {base_reqs} -> {cand_reqs} "
          f"({pct_delta(cand_reqs, base_reqs)}%)")
    print(f"flagged approved junk  : {base_flagged} -> {cand_flagged}")
    print(f"per-document winners   : candidate {len(wins)}, baseline {len(rows) - len(wins)}")
    print(f"documents scored (>={MIN_CHARS_FOR_VERDICT} chars): {len(scored)}")
    print(f"\nCORPUS VERDICT: {cand_name if verdict == 'candidate' else base_name}")
    if regressions:
        print(f"\nregressions ({len(regressions)} docs lose >{100 * (1 - args.min_retention):.0f}% of approved text):")
        for r in sorted(regressions, key=lambda r: r["retention"])[:25]:
            print(f"   {r['retention'] * 100:5.1f}%  {r['rel_path']}")
        print("   -> inspect these in the per-document JSON before switching backends")
    print(f"\nwrote {out_base.with_suffix('.json')} and {out_base.with_suffix('.csv')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
