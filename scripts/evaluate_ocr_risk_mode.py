#!/usr/bin/env python3
"""Evaluate the phase-3 OCR risk trigger against paired OCR/digital arms.

The trigger itself is cheap and deterministic; the expensive part is knowing
which arm a document is actually better on. That answer already exists in an
``ocr_vs_digital_chunks.py`` run (paired pages + cleaned chunks), so this
script reuses it instead of paying for a new OCR pass:

  * trigger metrics are computed on the *production-normalized* digital text
    (phase 1), using the same ``ocr_risk`` helper the ingester calls;
  * the outcome is the per-document cleaned exposure difference from
    ``audit_ocr_vs_digital_issues.per_document``;
  * a document is a positive when OCR is better by more than 0.2 exposure.

The decision gate is the roadmap's, not a new one: ship a band only when it
selects at most 15% of the sample, precision on "OCR is better by >0.2" is at
least 0.70, and it catches at least 80% of the worst-exposure decile.

    .venv-local/bin/python scripts/evaluate_ocr_risk_mode.py \
        --run-dir scripts/out/ocr_vs_digital/run_20261220_30docs \
        --out /tmp/opencode/ocr_risk_eval.md
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
for entry in (str(PROJECT_ROOT), str(PROJECT_ROOT / "scripts")):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import audit_ocr_vs_digital_issues as aod
import ocr_risk
import preprocess_translations as pp

BETTER_BY = 0.2
MAX_SELECTED_SHARE = 0.15
MIN_PRECISION = 0.70
MIN_TOP_DECILE_RECALL = 0.80


def page_starts_for(pages: list[str], joiner: str = "\n\n") -> tuple[int, ...]:
    starts = []
    cursor = 0
    for page in pages:
        starts.append(cursor)
        cursor += len(page) + len(joiner)
    return tuple(starts)


def load_digital_pages(run_dir: Path, doc: str) -> list[str] | None:
    for path in run_dir.glob(f"{doc}_*.digital.pages.json"):
        return json.loads(path.read_text(encoding="utf-8"))["pages"]
    return None


def normalized_digital_text(pages: list[str], cfg: dict) -> str:
    joined = "\n\n".join(pages)
    normalized = pp.normalize_document_text(
        joined,
        cfg,
        page_starts=page_starts_for(pages),
        page_joiner="\n\n",
    )
    return normalized.text


def measure(
    run_dir: Path,
    cfg: dict,
    max_chars: int,
    thresholds: ocr_risk.RiskThresholds,
) -> tuple[list[dict], list[dict]]:
    docs, pages, chunks = aod.load_run(run_dir)
    outcomes = {
        row["doc"]: {
            "digital_exposure": row["digital"]["exposure"],
            "ocr_exposure": row["ocr"]["exposure"],
            "delta": row["digital"]["exposure"] - row["ocr"]["exposure"],
            "winner": row["winner"],
        }
        for row in aod.per_document("clean", docs, pages, chunks, cfg, max_chars)
    }

    rows = []
    for doc in docs:
        digital_pages = load_digital_pages(run_dir, doc)
        if digital_pages is None:
            continue
        text = normalized_digital_text(digital_pages, cfg)
        decision = ocr_risk.decide(
            text,
            len(digital_pages),
            max_chars,
            thresholds,
            "zh",
        )
        row = {
            "doc": doc,
            "pages": len(digital_pages),
            "better": outcomes[doc]["delta"] > BETTER_BY,
            **outcomes[doc],
            "selected": decision.selected,
            "reasons": list(decision.reasons),
            "metrics": decision.metrics,
        }
        rows.append(row)
    return rows, docs


def summarize(rows: list[dict], selector) -> dict:
    selected = [row for row in rows if selector(row)]
    positives = [row for row in rows if row["better"]]
    hits = [row for row in selected if row["better"]]
    top_k = max(1, math.ceil(len(rows) * 0.1))
    top = sorted(rows, key=lambda row: row["digital_exposure"], reverse=True)[:top_k]
    top_caught = [row for row in top if selector(row)]
    selected_delta = [row["delta"] for row in selected]
    unselected_delta = [row["delta"] for row in rows if not selector(row)]
    return {
        "selected": len(selected),
        "selected_share": len(selected) / len(rows) if rows else 0.0,
        "positives": len(positives),
        "hits": len(hits),
        "precision": len(hits) / len(selected) if selected else 0.0,
        "recall_positives": len(hits) / len(positives) if positives else 0.0,
        "top_k": top_k,
        "top_caught": len(top_caught),
        "top_recall": len(top_caught) / top_k if top_k else 0.0,
        "top_docs": [row["doc"] for row in top],
        "mean_delta_selected": (
            sum(selected_delta) / len(selected_delta) if selected_delta else 0.0
        ),
        "mean_delta_unselected": (
            sum(unselected_delta) / len(unselected_delta) if unselected_delta else 0.0
        ),
    }


def row_selected_by(row: dict, thresholds: ocr_risk.RiskThresholds) -> bool:
    reasons = ocr_risk.trigger_reasons(row["metrics"], thresholds)
    return bool(reasons)


def ship_eligible(summary: dict) -> bool:
    return (
        summary["selected_share"] <= MAX_SELECTED_SHARE
        and summary["precision"] >= MIN_PRECISION
        and summary["top_recall"] >= MIN_TOP_DECILE_RECALL
    )


def render_band_grid(rows: list[dict], base: ocr_risk.RiskThresholds) -> list[str]:
    lines = [
        "## Threshold grid",
        "",
        (
            "Each band is measured **alone**: the other two are pinned at a "
            "value that cannot fire, so a row shows whether that signal "
            "separates the sample by itself. The last row is the default "
            "OR-of-three."
        ),
        "",
        (
            "| band | threshold | selected | share | precision | "
            "top-decile recall | eligible |"
        ),
        "|---|---|---:|---:|---:|---:|---|",
    ]
    off = ocr_risk.RiskThresholds(
        # A negative ceiling is the only way to stop the "at or below"
        # paragraph band from firing; it is an evaluation sentinel, not a
        # config value (`RiskThresholds.from_config` rejects it).
        max_paragraphs_per_page=-1.0,
        max_single_char_line_share=1.0,
        chunks_at_cap_share=1.0,
    )
    bands = [
        (
            "paragraphs_per_page",
            [0.25, 0.5, 0.75, 1.0, 1.5, 2.0],
            lambda value: ocr_risk.RiskThresholds(
                max_paragraphs_per_page=value,
                max_single_char_line_share=off.max_single_char_line_share,
                chunks_at_cap_share=off.chunks_at_cap_share,
            ),
        ),
        (
            "single_char_line_share",
            [0.01, 0.05, 0.10, 0.15, 0.20, 0.50],
            lambda value: ocr_risk.RiskThresholds(
                max_paragraphs_per_page=off.max_paragraphs_per_page,
                max_single_char_line_share=value,
                chunks_at_cap_share=off.chunks_at_cap_share,
            ),
        ),
        (
            "chunks_at_cap_share",
            [0.0, 0.05, 0.10, 0.20, 0.30, 0.50],
            lambda value: ocr_risk.RiskThresholds(
                max_paragraphs_per_page=off.max_paragraphs_per_page,
                max_single_char_line_share=off.max_single_char_line_share,
                chunks_at_cap_share=value,
            ),
        ),
    ]
    for label, values, factory in bands:
        for value in values:
            thresholds = factory(value)
            summary = summarize(
                rows, lambda row, t=thresholds: row_selected_by(row, t)
            )
            lines.append(
                f"| `{label}` | {value:g} | {summary['selected']}/{len(rows)} "
                f"| {summary['selected_share']:.0%} "
                f"| {summary['precision']:.2f} "
                f"| {summary['top_caught']}/{summary['top_k']} "
                f"| {'yes' if ship_eligible(summary) else 'no'} |"
            )
    summary = summarize(rows, lambda row: row_selected_by(row, base))
    lines.append(
        f"| defaults (OR) | — | {summary['selected']}/{len(rows)} "
        f"| {summary['selected_share']:.0%} "
        f"| {summary['precision']:.2f} "
        f"| {summary['top_caught']}/{summary['top_k']} "
        f"| {'yes' if ship_eligible(summary) else 'no'} |"
    )
    lines.append("")
    return lines


def render(
    rows: list[dict],
    docs: list[str],
    base: ocr_risk.RiskThresholds,
    run_dir: Path,
) -> str:
    summary = summarize(rows, lambda row: row["selected"])
    lines = [
        "# OCR risk-mode trigger evaluation",
        "",
        f"Run directory: `{run_dir}`",
        f"Documents with both arms: **{len(rows)}**",
        "",
        "## Decision gate (defaults)",
        "",
        (
            f"Selected **{summary['selected']}/{len(rows)}** "
            f"({summary['selected_share']:.0%}); precision on "
            f"'OCR better by >{BETTER_BY}' **{summary['precision']:.2f}** "
            f"({summary['hits']}/{summary['selected']}); top-decile recall "
            f"**{summary['top_caught']}/{summary['top_k']}** "
            f"({summary['top_recall']:.0%})."
        ),
        "",
        (
            f"Mean exposure delta (digital − OCR) selected "
            f"**{summary['mean_delta_selected']:+.3f}**, unselected "
            f"**{summary['mean_delta_unselected']:+.3f}**. Positive means OCR "
            "is cleaner."
        ),
        "",
        (
            "**Eligible to ship:** "
            + ("yes" if ship_eligible(summary) else "no")
            + " (needs share ≤ 15%, precision ≥ 0.70, "
            "top-decile recall ≥ 0.80)."
        ),
        "",
        "## Per document",
        "",
        (
            "| Document | Pages | ppp | single-char share | cap share "
            "| selected | digital | OCR | delta |"
        ),
        "|---|---:|---:|---:|---:|---|---:|---:|---:|",
    ]
    for row in sorted(rows, key=lambda item: item["metrics"]["paragraphs_per_page"]):
        metrics = row["metrics"]
        lines.append(
            f"| `{row['doc']}` | {row['pages']} "
            f"| {metrics['paragraphs_per_page']:g} "
            f"| {metrics['single_char_line_share']:g} "
            f"| {metrics['chunks_at_cap_share']:g} "
            f"| {'yes' if row['selected'] else 'no'} "
            f"| {row['digital_exposure']:.3f} "
            f"| {row['ocr_exposure']:.3f} "
            f"| {row['delta']:+.3f} |"
        )
    lines.append("")
    lines.extend(render_band_grid(rows, base))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", required=True)
    parser.add_argument(
        "--config", default=str(PROJECT_ROOT / "preprocess_translations.yaml")
    )
    parser.add_argument("--max-chars", type=int, default=4000)
    parser.add_argument("--max-paragraphs-per-page", type=float, default=1.0)
    parser.add_argument("--max-single-char-line-share", type=float, default=0.15)
    parser.add_argument("--chunks-at-cap-share", type=float, default=0.0)
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)

    thresholds = ocr_risk.RiskThresholds(
        max_paragraphs_per_page=args.max_paragraphs_per_page,
        max_single_char_line_share=args.max_single_char_line_share,
        chunks_at_cap_share=args.chunks_at_cap_share,
    )
    thresholds.validate()
    cfg = pp.load_config(args.config)
    rows, docs = measure(Path(args.run_dir), cfg, args.max_chars, thresholds)
    text = render(rows, docs, thresholds, Path(args.run_dir))
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"wrote {args.out}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
