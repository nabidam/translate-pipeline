#!/usr/bin/env python3
"""Plan (and report) the hamza repair for an already-exported translation CSV.

Background: until 2026-12-16 `preprocess_translations.PERSIAN_CHAR_MAP` folded
the four hamza-carrying letters onto seatless ones (`ئ→ی`, `ؤ→و`, `أ→ا`,
`إ→ا`) on every field it touched. The map is fixed, but every export produced
before the fix carries the damage: in the zh_papers export 14,147 of 26,428
Persian rows (53.5%) spell مسئله as مسیله, تأثیر as تاثیر, and so on.

The fold is many-to-one, so this cannot be undone character by character — `ئ`
became `ی`, `ؤ` became `و`, `أ` and `إ` became `ا`. The repair is therefore a
word list (`preprocess_translations.PERSIAN_HAMZA_REPAIRS`) applied on word
prefixes so inflections come along.

This script is a **planner**. It reads the export, computes the repaired text,
and writes a report plus the exact per-row edit list. It does not rewrite the
input: the CSV is opened read-only, its SHA-256 is verified unchanged at the
end, and there is no `--apply` flag. The rewrite path is added only after the
plan has been reviewed.

Usage:
    python scripts/repair_persian_hamza.py zh_papers_clean_translations.csv
    python scripts/repair_persian_hamza.py export.csv --include-optional
    python scripts/repair_persian_hamza.py export.csv --limit 2000
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import logging
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import preprocess_translations as pp

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger("repair_persian_hamza")

TEXT_FIELDS = ("fa", "en")


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def load_rows(path: Path) -> list[dict[str, str]]:
    previous_limit = csv.field_size_limit()
    csv.field_size_limit(min(sys.maxsize, 2**31 - 1))
    try:
        with path.open("r", newline="", encoding="utf-8-sig") as handle:
            return list(csv.DictReader(handle))
    finally:
        csv.field_size_limit(previous_limit)


def plan_repairs(
    rows: list[dict[str, str]], include_optional: bool
) -> tuple[list[dict[str, object]], Counter[tuple[str, str]]]:
    """Per-row edit list: one entry only for rows that would change."""
    edits: list[dict[str, object]] = []
    forms: Counter[tuple[str, str]] = Counter()
    for row in rows:
        row_edits: dict[str, list[tuple[str, str]]] = {}
        for field in TEXT_FIELDS:
            text = row.get(field) or ""
            _repaired, applied = pp.repair_persian_hamza(
                text, include_optional=include_optional
            )
            if not applied:
                continue
            row_edits[field] = applied
            forms.update(applied)
        if not row_edits:
            continue
        edits.append(
            {
                "id": row.get("id", ""),
                "domain": row.get("domain", ""),
                "fields": sorted(row_edits),
                "counts": {field: len(applied) for field, applied in row_edits.items()},
                "forms": {
                    field: sorted({f"{wrong}→{right}" for wrong, right in applied})
                    for field, applied in row_edits.items()
                },
            }
        )
    return edits, forms


def render_report(
    input_path: Path,
    digest_before: str,
    digest_after: str,
    rows_total: int,
    edits: list[dict[str, object]],
    forms: Counter[tuple[str, str]],
    include_optional: bool,
) -> str:
    repaired_rows = len(edits)
    replacements = sum(
        count for counts in (edit["counts"] for edit in edits) for count in counts.values()
    )
    by_field: Counter[str] = Counter()
    for edit in edits:
        for field in edit["fields"]:
            by_field[field] += 1
    lines = [
        "# Hamza repair plan — dry run",
        "",
        f"- Generated: {datetime.now(UTC).isoformat(timespec='seconds')}",
        f"- Input: `{input_path}`",
        f"- SHA-256 before: `{digest_before}`",
        f"- SHA-256 after:  `{digest_after}`",
        f"- Input unchanged by this run: **{digest_before == digest_after}**",
        f"- Rows in file: {rows_total}",
        (
            f"- Rows that would change: {repaired_rows} "
            f"({repaired_rows / max(1, rows_total) * 100:.1f}%)"
        ),
        f"- Word replacements: {replacements}",
        f"- Repair table: {'required + optional' if include_optional else 'required only'}",
        (
            "- Field split: "
            + (", ".join(f"{field}:{count}" for field, count in by_field.items()) or "—")
        ),
        "",
        "## Forms that would be rewritten",
        "",
        "| Wrong | Right | Occurrences |",
        "|---|---|---|",
    ]
    for (wrong, right), count in forms.most_common():
        lines.append(f"| `{wrong}` | `{right}` | {count} |")
    lines += [
        "",
        "## Rows (first 40)",
        "",
        "| id | domain | fields | replacements | forms |",
        "|---|---|---|---|---|",
    ]
    for edit in edits[:40]:
        forms_text = "; ".join(
            f"{field}: {', '.join(items)}" for field, items in (edit["forms"] or {}).items()
        )
        counts_text = ", ".join(
            f"{field}:{count}" for field, count in (edit["counts"] or {}).items()
        )
        lines.append(
            f"| `{edit['id']}` | {edit['domain']} | {', '.join(edit['fields'])} | "
            f"{counts_text} | {forms_text} |"
        )
    if repaired_rows > 40:
        lines += ["", f"… {repaired_rows - 40} more rows in `repair_plan.json`."]
    lines += [
        "",
        "## What this run did not do",
        "",
        (
            "- It did not write the input CSV, the database or the chunk cache "
            "(the SHA-256 above is recomputed after the pass and must match)."
        ),
        (
            "- It did not apply the rewrite: there is no `--apply` yet. Applying "
            "the plan is a separate, reviewed step."
        ),
        "",
        "## Caveats",
        "",
        (
            "- Matching is on word prefixes, so `مسیولیت‌ها` follows its "
            "`مسیولیت` stem and `تاثیرگذار` its `تاثیر` stem. A seatless spelling "
            "glued to a preceding letter (`نامسیول`) is left alone rather than "
            "half-repaired."
        ),
        (
            "- The required table covers the eight reported pairs. Optional forms "
            "(`موسسه`, `رییس`, `جزیی`, …) are valid Persian spellings too and are "
            "reported but not rewritten unless `--include-optional` is passed."
        ),
        (
            "- A repair fixes spelling only. It cannot recover text the "
            "translation model itself dropped; that is what the audit's other "
            "issues cover."
        ),
        "",
    ]
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read-only dry run: plan the Persian hamza repair for an exported "
            "translation CSV and write the report. Never rewrites the input."
        )
    )
    parser.add_argument("csv_path", help="exported translation CSV (read-only)")
    parser.add_argument(
        "--out-dir",
        default=None,
        help="output directory (default: scripts/out/hamza_repair/<stem>_<ts>)",
    )
    parser.add_argument(
        "--include-optional",
        action="store_true",
        help="also include the accepted-spelling forms (موسسه, رییس, جزیی, …)",
    )
    parser.add_argument("--limit", type=int, default=None, help="plan only N rows")
    return parser


def resolve_out_dir(explicit: str | None, csv_path: str) -> Path:
    if explicit:
        return Path(explicit)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    stem = Path(csv_path).stem
    return PROJECT_ROOT / "scripts" / "out" / "hamza_repair" / f"{stem}_{stamp}"


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    input_path = Path(args.csv_path)
    if not input_path.is_file():
        raise SystemExit(f"input CSV not found: {input_path}")

    digest_before = sha256_of(input_path)
    rows = load_rows(input_path)
    rows_total = len(rows)
    if args.limit is not None:
        rows = rows[: args.limit]
    logger.info(
        "planning hamza repair for %d/%d rows (optional forms: %s)",
        len(rows),
        rows_total,
        args.include_optional,
    )

    edits, forms = plan_repairs(rows, args.include_optional)
    digest_after = sha256_of(input_path)
    if digest_before != digest_after:
        raise SystemExit(
            "input changed during the dry run — aborting (the plan is not trustworthy)"
        )

    out_dir = resolve_out_dir(args.out_dir, args.csv_path)
    out_dir.mkdir(parents=True, exist_ok=True)
    plan_path = out_dir / "repair_plan.json"
    plan_path.write_text(
        json.dumps(
            {
                "input": str(input_path.resolve()),
                "sha256": digest_before,
                "include_optional": args.include_optional,
                "rows_in_file": rows_total,
                "rows_planned": len(rows),
                "rows_changing": len(edits),
                "forms": [
                    {"wrong": wrong, "right": right, "occurrences": count}
                    for (wrong, right), count in forms.most_common()
                ],
                "edits": edits,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    report_path = out_dir / "repair_report.md"
    report_path.write_text(
        render_report(
            input_path.resolve(),
            digest_before,
            digest_after,
            len(rows),
            edits,
            forms,
            args.include_optional,
        ),
        encoding="utf-8",
    )
    logger.info(
        "plan done: %d rows would change, %d replacements; input SHA-256 unchanged",
        len(edits),
        sum(forms.values()),
    )
    print(plan_path)
    print(report_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
