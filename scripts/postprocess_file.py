#!/usr/bin/env python3
"""Apply the pipeline's postprocessing rules to a standalone CSV/TSV file.

The pipeline normally cleans translations inline (``translation_postprocess.py``
appending to the configured dataset paths). This script exposes the exact same
rule set for a file that arrives from anywhere else -- a vendor export, a
scraped parallel corpus, a hand-edited sample -- without touching the database,
the pipeline output paths, or the timestamped naming scheme.

The rules are not reimplemented here: ``preprocess_translations`` is imported and
its normalizer, filter chain and deduplicator are driven directly, so a row
accepted by this script is accepted by the pipeline and vice versa. Only the I/O
differs: any delimiter in, any delimiter out, headerless input supported.

    uv run python scripts/postprocess_file.py raw.tsv clean.csv
    uv run python scripts/postprocess_file.py in.csv out.tsv --rejects rejected.tsv
    uv run python scripts/postprocess_file.py shenasa.tsv clean.tsv \\
        --no-header --columns en,fa --domain general --id-prefix shenasa
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from pathlib import Path

# The rules live in the repository root next to the pipeline modules.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import preprocess_translations as rules  # noqa: E402

# PDF-derived chunks routinely exceed the default 128 KiB field limit.
csv.field_size_limit(10 * 1024 * 1024)

DELIMITERS = {".tsv": "\t", ".tab": "\t", ".csv": ",", ".txt": "\t"}
REJECT_COLUMNS = ("reason",) + rules.CANONICAL_COLUMNS


def delimiter_for(path: Path, override: str | None) -> str:
    """Resolve a delimiter from an explicit flag, else the file extension."""
    if override:
        # argparse cannot carry a raw tab through a shell argument reliably.
        return {"tab": "\t", "\\t": "\t", "comma": ","}.get(override, override)
    return DELIMITERS.get(path.suffix.lower(), ",")


def read_rows(path: Path, delimiter: str, columns: list[str] | None):
    """Yield canonical-key dicts from a delimited file, header or headerless.

    Header files are mapped through the same alias table the pipeline uses, so
    ``english``/``source``/``target_text`` style columns are accepted. Headerless
    files require ``--columns`` to state the positional order.
    """
    with open(path, "r", newline="", encoding="utf-8-sig") as src:
        if columns is None:
            reader = csv.DictReader(src, delimiter=delimiter)
            mapping = rules.normalize_fieldnames(reader.fieldnames)
            missing = [col for col in ("en", "fa") if col not in mapping]
            if missing:
                raise ValueError(
                    f"{path} is missing required column(s): {', '.join(missing)}. "
                    f"Detected columns: {reader.fieldnames}. "
                    "Use --no-header --columns for a headerless file."
                )
            for raw_row in reader:
                yield {
                    canonical: raw_row.get(source, "")
                    for canonical, source in mapping.items()
                }
        else:
            for raw_row in csv.reader(src, delimiter=delimiter):
                yield {
                    name: raw_row[index] if index < len(raw_row) else ""
                    for index, name in enumerate(columns)
                }


def fill_defaults(row: dict, line_number: int, args) -> dict:
    """Supply id/domain for sources that carry neither.

    Row identity must be stable across runs so a later split can exclude rows by
    id, hence the source line number rather than a counter over accepted rows.
    """
    if not (row.get("id") or "").strip():
        row["id"] = f"{args.id_prefix}:{line_number}"
    if not (row.get("domain") or "").strip():
        row["domain"] = args.domain
    return row


def build_writer(path: Path, delimiter: str, columns):
    path.parent.mkdir(parents=True, exist_ok=True)
    # Excel detects UTF-8 reliably only with a BOM; utf-8-sig readers are
    # unaffected, matching the pipeline's own CSV output.
    handle = open(path, "w", newline="", encoding="utf-8-sig")
    writer = csv.DictWriter(handle, fieldnames=list(columns), delimiter=delimiter)
    writer.writeheader()
    return handle, writer


def postprocess(args) -> dict:
    input_path = Path(args.input_path).expanduser()
    output_path = Path(args.output_path).expanduser()
    cfg = rules.load_config(args.config)

    in_delimiter = delimiter_for(input_path, args.input_delimiter)
    out_delimiter = delimiter_for(output_path, args.output_delimiter)
    columns = [name.strip() for name in args.columns.split(",")] if args.no_header else None

    output_columns = (
        rules.CANONICAL_COLUMNS if args.no_math_columns else rules.OUTPUT_COLUMNS
    )

    stats = {
        "input_rows": 0,
        "accepted": 0,
        "rejected": 0,
        "rejection_reasons": rules.Counter(),
        "accepted_domains": rules.Counter(),
        "rejected_domains": rules.Counter(),
        "en_lengths": [],
        "fa_lengths": [],
        "en_words": [],
        "fa_words": [],
    }
    seen = {"ids": set(), "exact_pairs": set(), "normalized_pairs": set()}

    start_time = time.monotonic()
    progress_enabled = not args.quiet
    progress_every = int(rules.cfg_get(cfg, "logging.progress.every_rows", 10000))

    rejects_handle = rejects_writer = None
    if args.rejects:
        rejects_path = Path(args.rejects).expanduser()
        rejects_handle, rejects_writer = build_writer(
            rejects_path, delimiter_for(rejects_path, args.output_delimiter), REJECT_COLUMNS
        )

    out_handle, writer = build_writer(output_path, out_delimiter, output_columns)
    progress = rules.make_progress(cfg) if progress_enabled else rules._NullProgress()

    try:
        with progress as active_progress:
            task_id = active_progress.add_task("rows=0", total=None)
            for line_number, raw_row in enumerate(
                read_rows(input_path, in_delimiter, columns), start=1
            ):
                stats["input_rows"] += 1
                row = rules.canonicalize_row(fill_defaults(raw_row, line_number, args), cfg)

                reason = None
                for filter_fn in rules.FILTERS:
                    reason = filter_fn(row, cfg)
                    if reason:
                        break
                if reason is None:
                    reason = rules.dedup_reason(row, cfg, seen)

                if reason:
                    rules.reject(stats, row, reason)
                    if rejects_writer is not None:
                        rejects_writer.writerow(
                            {"reason": reason}
                            | {col: row[col] for col in rules.CANONICAL_COLUMNS}
                        )
                else:
                    writer.writerow({col: row[col] for col in output_columns})
                    rules.update_stats_for_accepted(stats, row)
                    rules.mark_seen(row, cfg, seen)

                if progress_every > 0 and stats["input_rows"] % progress_every == 0:
                    active_progress.update(
                        task_id,
                        completed=stats["input_rows"],
                        description=rules.progress_description(stats, start_time, cfg),
                    )

            active_progress.update(
                task_id,
                completed=stats["input_rows"],
                description=rules.progress_description(stats, start_time, cfg),
            )
    finally:
        out_handle.close()
        if rejects_handle is not None:
            rejects_handle.close()

    report = rules.build_report(str(input_path), str(output_path), cfg, stats)
    if args.report:
        report_path = Path(args.report).expanduser()
        report_path.parent.mkdir(parents=True, exist_ok=True)
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)

    if not args.quiet:
        rules.print_report(str(output_path), args.report or "(not written)", report)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Apply preprocess_translations.py rules to a standalone CSV/TSV file. "
            "Delimiters are inferred from the file extensions."
        )
    )
    parser.add_argument("input_path", help="Input CSV or TSV file")
    parser.add_argument("output_path", help="Output CSV or TSV file for accepted rows")
    parser.add_argument(
        "--config",
        default=str(Path(__file__).resolve().parent.parent / "preprocess_translations.yaml"),
        help="Preprocessing YAML config (default: repository preprocess_translations.yaml)",
    )
    parser.add_argument("--input-delimiter", help="Override input delimiter, e.g. tab or ';'")
    parser.add_argument("--output-delimiter", help="Override output delimiter")
    parser.add_argument(
        "--no-header",
        action="store_true",
        help="Input has no header row; column order comes from --columns",
    )
    parser.add_argument(
        "--columns",
        default="en,fa",
        help="Positional column names for --no-header input (default: en,fa)",
    )
    parser.add_argument(
        "--domain", default="unknown", help="Domain for rows without one (default: unknown)"
    )
    parser.add_argument(
        "--id-prefix",
        default="row",
        help="Prefix for generated ids on rows without one (default: row)",
    )
    parser.add_argument(
        "--rejects", help="Optional path for rejected rows, with a leading reason column"
    )
    parser.add_argument("--report", help="Optional path for the JSON statistics report")
    parser.add_argument(
        "--no-math-columns",
        action="store_true",
        help="Emit only id,en,fa,domain (drop the math_* metadata columns)",
    )
    parser.add_argument("--quiet", action="store_true", help="Suppress progress and tables")
    args = parser.parse_args()

    postprocess(args)


if __name__ == "__main__":
    main()
