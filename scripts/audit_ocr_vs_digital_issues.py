#!/usr/bin/env python3
"""Score the OCR/digital experiment arms against the 13 Chinese-data findings.

The detectors are the ones shipped with the zh_papers quality audit
(``scripts/audit_translation_quality.py``). Each chunk is audited as a source
row. The detectors take ``en`` and ``fa``; there is no Persian output in the
extraction experiment, so the chunk is passed as both fields and only
``source``/``pair`` hits are counted. That keeps source-side logic intact and
cannot add a target-only issue (the hamza detector still finds nothing).

Two views are reported:

  raw    page text joined and split at ``max_chars`` with no cleaner, which is
         what ingestion receives from each extractor.
  clean  the shared line cleaner and reflow output from the experiment run.

Exposure is the share of characters sitting in rows that carry the issue. It is
less sensitive than a row rate to the arms producing different chunk counts
(one document's word-per-line layer splits into 1,208 rows).

Usage:
    .venv-local/bin/python scripts/audit_ocr_vs_digital_issues.py \
        --run-dir scripts/out/ocr_vs_digital/run_20261219
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
for entry in (str(PROJECT_ROOT), str(PROJECT_ROOT / "scripts")):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import audit_translation_quality as audit

import preprocess_translations as pp
import translate_text as tt

SOURCE_ISSUES = [
    audit.ISSUE_OCR_CORRUPTION,
    audit.ISSUE_TRUNCATED_SENTENCE,
    audit.ISSUE_INTRA_WORD_LINEBREAK,
    audit.ISSUE_RUNNING_HEADER_FOOTER,
    audit.ISSUE_PUBLICATION_METADATA,
    audit.ISSUE_AUTHOR_INFO,
    audit.ISSUE_REFERENCE_LIST,
    audit.ISSUE_BROKEN_TABLE,
    audit.ISSUE_FIGURE_TABLE_CAPTION,
    audit.ISSUE_TOO_SHORT,
    audit.ISSUE_TOO_LONG_MULTI_TOPIC,
    audit.ISSUE_WRONG_SOURCE_LANGUAGE,
]
# Target-side issue: no translated field exists in the extraction experiment.
TARGET_ONLY = [audit.ISSUE_PERSIAN_HAMZA_OMISSION]
NARROW = [
    audit.ISSUE_FURNITURE_DOMINATED,
    audit.ISSUE_CAPTION_ONLY,
    audit.ISSUE_SHORT_PAIR,
    audit.ISSUE_TABLE_ONLY,
]


def load_run(run_dir: Path) -> tuple[list[str], dict, list[dict]]:
    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    docs = [os.path.basename(doc["pdf"])[:-4] for doc in summary["documents"]]
    chunks = [
        json.loads(line)
        for line in (run_dir / "chunks.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    pages: dict[str, dict[str, list[str]]] = {doc: {} for doc in docs}
    for path in run_dir.glob("*.pages.json"):
        name = path.name
        arm = "digital" if ".digital.pages.json" in name else "ocr"
        for doc in docs:
            if name.startswith(doc + "_"):
                pages[doc][arm] = json.loads(path.read_text(encoding="utf-8"))["pages"]
                break
    missing = [doc for doc, arms in pages.items() if len(arms) != 2]
    if missing:
        raise SystemExit(f"missing arm pages for: {missing}")
    return docs, pages, chunks


def audit_chunks(doc: str, chunks: list[str], cfg: dict) -> dict:
    rows = [
        {"id": f"{doc}:{index}", "en": text, "fa": text, "domain": ""}
        for index, text in enumerate(chunks)
    ]
    records = audit.audit_rows(rows, cfg, "zh", progress_every=0)
    total_chars = sum(len(text) for text in chunks)
    row_counts: collections.Counter = collections.Counter()
    char_counts: collections.Counter = collections.Counter()
    doc_present: collections.Counter = collections.Counter()
    for record, text in zip(records, chunks):
        issues = {
            hit["issue"] for hit in record["hits"] if hit["field"] in ("source", "pair")
        }
        for issue in issues:
            row_counts[issue] += 1
            char_counts[issue] += len(text)
            doc_present[issue] = 1
    return {
        "rows": len(chunks),
        "chars": total_chars,
        "row_counts": row_counts,
        "char_counts": char_counts,
        "doc_present": doc_present,
    }


def arm_chunks(
    mode: str,
    doc: str,
    arm: str,
    pages: dict,
    chunks: list[dict],
    max_chars: int,
) -> list[str]:
    if mode == "raw":
        return tt.split_into_chunks("\n\n".join(pages[doc][arm]), max_chars, "zh")
    return [
        record["text"]
        for record in chunks
        if record["doc"] == doc and record["arm"] == arm
    ]


def aggregate(
    mode: str,
    docs: list[str],
    pages: dict,
    chunks: list[dict],
    cfg: dict,
    max_chars: int,
) -> dict[str, dict]:
    result = {}
    for arm in ("digital", "ocr"):
        total = {
            "rows": 0,
            "chars": 0,
            "row_counts": collections.Counter(),
            "char_counts": collections.Counter(),
            "doc_present": collections.Counter(),
        }
        for doc in docs:
            part = audit_chunks(
                doc,
                arm_chunks(mode, doc, arm, pages, chunks, max_chars),
                cfg,
            )
            total["rows"] += part["rows"]
            total["chars"] += part["chars"]
            total["row_counts"].update(part["row_counts"])
            total["char_counts"].update(part["char_counts"])
            total["doc_present"].update(part["doc_present"])
        result[arm] = total
    return result


def render(mode: str, result: dict[str, dict], docs: int) -> str:
    digital, ocr = result["digital"], result["ocr"]
    d_exposure = sum(
        digital["char_counts"][i] / max(digital["chars"], 1) for i in SOURCE_ISSUES
    )
    o_exposure = sum(
        ocr["char_counts"][i] / max(ocr["chars"], 1) for i in SOURCE_ISSUES
    )
    lines = [
        f"## {mode}",
        "",
        (
            f"Digital: {digital['rows']} rows, {digital['chars']} chars. "
            f"OCR: {ocr['rows']} rows, {ocr['chars']} chars."
        ),
        "",
        "| Issue | digital chars | OCR chars | digital rows | OCR rows | docs (digital/OCR) | cleaner |",
        "|---|---|---|---|---|---|---|",
    ]
    digital_lower = ocr_lower = ties = 0
    for issue in SOURCE_ISSUES:
        d_share = digital["char_counts"][issue] / max(digital["chars"], 1)
        o_share = ocr["char_counts"][issue] / max(ocr["chars"], 1)
        d_rate = digital["row_counts"][issue] / max(digital["rows"], 1)
        o_rate = ocr["row_counts"][issue] / max(ocr["rows"], 1)
        if abs(d_share - o_share) < 1e-9:
            winner = "tie"
            ties += 1
        elif d_share < o_share:
            winner = "digital"
            digital_lower += 1
        else:
            winner = "OCR"
            ocr_lower += 1
        lines.append(
            f"| `{issue}` | {d_share:.3f} | {o_share:.3f} | {d_rate:.3f} | "
            f"{o_rate:.3f} | {digital['doc_present'][issue]}/{docs} vs "
            f"{ocr['doc_present'][issue]}/{docs} | {winner} |"
        )
    for issue in TARGET_ONLY:
        lines.append(f"| `{issue}` | n/a | n/a | n/a | n/a | n/a | not evaluated |")
    lines.extend(
        [
            "",
            (
                f"Issues where OCR exposure is lower: **{ocr_lower}**; digital lower: "
                f"**{digital_lower}**; ties: **{ties}**; "
                f"target-only: **{len(TARGET_ONLY)}**."
            ),
            (
                f"Sum of source-issue exposure: digital **{d_exposure:.3f}**, "
                f"OCR **{o_exposure:.3f}**."
            ),
            "",
            "| Narrow id | digital chars | OCR chars | digital rows | OCR rows |",
            "|---|---|---|---|---|",
        ]
    )
    for issue in NARROW:
        lines.append(
            f"| `{issue}` | {digital['char_counts'][issue] / max(digital['chars'], 1):.3f} | "
            f"{ocr['char_counts'][issue] / max(ocr['chars'], 1):.3f} | "
            f"{digital['row_counts'][issue]} | {ocr['row_counts'][issue]} |"
        )
    lines.append("")
    return "\n".join(lines)


def per_document(
    mode: str,
    docs: list[str],
    pages: dict,
    chunks: list[dict],
    cfg: dict,
    max_chars: int,
) -> list[dict]:
    """Per-document summed exposure, so one dense file cannot drive the total."""
    rows = []
    for doc in docs:
        entry: dict = {"doc": doc}
        for arm in ("digital", "ocr"):
            part = audit_chunks(
                doc, arm_chunks(mode, doc, arm, pages, chunks, max_chars), cfg
            )
            entry[arm] = {
                "rows": part["rows"],
                "chars": part["chars"],
                "exposure": sum(part["char_counts"][i] for i in SOURCE_ISSUES)
                / max(part["chars"], 1),
            }
        digital = entry["digital"]["exposure"]
        ocr = entry["ocr"]["exposure"]
        if abs(digital - ocr) < 1e-9:
            entry["winner"] = "tie"
        elif digital < ocr:
            entry["winner"] = "digital"
        else:
            entry["winner"] = "OCR"
        rows.append(entry)
    return rows


def render_per_doc(mode: str, rows: list[dict]) -> str:
    ocr_wins = sum(1 for row in rows if row["winner"] == "OCR")
    digital_wins = sum(1 for row in rows if row["winner"] == "digital")
    ties = len(rows) - ocr_wins - digital_wins
    lines = [
        f"### {mode} per document",
        "",
        (
            f"OCR lower on **{ocr_wins}** documents, digital lower on "
            f"**{digital_wins}**, ties **{ties}**."
        ),
        "",
        (
            "| Document | digital rows | digital chars | digital exposure "
            "| OCR rows | OCR chars | OCR exposure | lower |"
        ),
        "|---|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        lines.append(
            f"| `{row['doc']}` | {row['digital']['rows']} "
            f"| {row['digital']['chars']} | {row['digital']['exposure']:.3f} "
            f"| {row['ocr']['rows']} | {row['ocr']['chars']} "
            f"| {row['ocr']['exposure']:.3f} | {row['winner']} |"
        )
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", required=True)
    parser.add_argument(
        "--config", default=str(PROJECT_ROOT / "preprocess_translations.yaml")
    )
    parser.add_argument("--max-chars", type=int, default=4000)
    parser.add_argument("--mode", choices=("raw", "clean", "both"), default="both")
    parser.add_argument(
        "--per-doc", action="store_true", help="append the per-document table"
    )
    parser.add_argument(
        "--out", default=None, help="write markdown here (default: stdout)"
    )
    args = parser.parse_args()

    run_dir = Path(args.run_dir)
    cfg = pp.load_config(args.config)
    docs, pages, chunks = load_run(run_dir)
    modes = ("raw", "clean") if args.mode == "both" else (args.mode,)
    sections = ["# OCR vs digital against the 13 findings", ""]
    for mode in modes:
        sections.append(
            render(
                mode,
                aggregate(mode, docs, pages, chunks, cfg, args.max_chars),
                len(docs),
            )
        )
        if args.per_doc:
            sections.append(
                render_per_doc(
                    mode, per_document(mode, docs, pages, chunks, cfg, args.max_chars)
                )
            )
    text = "\n".join(sections)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"wrote {args.out}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
