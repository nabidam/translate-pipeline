#!/usr/bin/env python3
"""Combine translation CSV outputs from separately running pipeline instances.

Each input is a labelled pipeline directory containing both output files.  This
keeps the raw and cleaned artifacts paired and preserves traceability: every
aggregate row receives a ``source_instance`` column.  The original ``id`` is
left unchanged, so a row is uniquely identified by ``(source_instance, id)``.

Example:
    uv run python scripts/aggregate_instance_outputs.py \
      --instance physics=/srv/quick-pipeline-physics \
      --instance biology=/srv/quick-pipeline-biology \
      --output-dir /srv/quick-pipeline-aggregated
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import logging
import os
import random
import tempfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path

from rich.console import Console
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)


RAW_FILENAME = "final_translations.csv"
CLEAN_FILENAME = "preprocessed_translations.csv"
SOURCE_COLUMN = "source_instance"
REQUIRED_COLUMNS = ("id", "en", "fa", "domain")
# Passed through when present, omitted cleanly when not: it is the catalog's
# cross-instance document identity (see catalog.identity.doc_key_of). Without
# it, two instances' bare per-instance document ids collide and unrelated
# documents get merged into one split unit. Older instance CSVs -- exported
# before this column existed -- must keep aggregating without it.
OPTIONAL_COLUMNS = ("source_sha256",)
TSV_SAMPLE_MANIFEST = "tsv_sample_ids.json"

LOGGER = logging.getLogger("aggregate_instance_outputs")
CONSOLE = Console()


def setup_logging(log_file: Path) -> Path:
    """Write this script's log to a rotating file, matching pipeline log format."""
    log_file = Path(log_file).expanduser()
    log_file.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        log_file, maxBytes=10 * 1024 * 1024, backupCount=10, encoding="utf-8"
    )
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s | %(levelname)-8s | %(name)-20s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    LOGGER.setLevel(logging.INFO)
    LOGGER.addHandler(handler)
    LOGGER.propagate = False
    return log_file


@dataclass(frozen=True)
class Instance:
    """A human-readable source label and its pipeline output directory."""

    name: str
    directory: Path


@dataclass(frozen=True)
class TsvSampleRow:
    """One selected headerless English--Persian TSV row."""

    line_number: int
    identifier: str
    pair_sha256: str
    en: str
    fa: str


def parse_instance(value: str) -> Instance:
    """Parse a NAME=DIRECTORY argument with a deliberate, stable source name."""
    name, separator, directory = value.partition("=")
    if not separator or not name.strip() or not directory.strip():
        raise argparse.ArgumentTypeError("must be NAME=DIRECTORY")
    if "\n" in name or "\r" in name:
        raise argparse.ArgumentTypeError("instance name must not contain a newline")
    return Instance(name=name.strip(), directory=Path(directory).expanduser())


def validate_instances(instances: Sequence[Instance]) -> None:
    names = [instance.name for instance in instances]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise ValueError(f"duplicate instance name(s): {', '.join(duplicates)}")
    for instance in instances:
        if not instance.directory.is_dir():
            raise ValueError(
                f"{instance.name}: directory does not exist: {instance.directory}"
            )


def sample_tsv_rows(
    path: Path, count: int, seed: int, id_prefix: str
) -> list[TsvSampleRow]:
    """Uniformly sample rows from a headerless two-column TSV using bounded memory."""
    if count <= 0:
        raise ValueError("--tsv-sample-rows must be greater than zero")
    if not id_prefix.strip():
        raise ValueError("--tsv-id-prefix must not be empty")
    if not path.is_file():
        raise ValueError(f"TSV file does not exist: {path}")

    randomizer = random.Random(seed)
    sample: list[TsvSampleRow] = []
    eligible_rows = 0
    with path.open("r", newline="", encoding="utf-8") as source:
        reader = csv.reader(source, delimiter="\t")
        for line_number, values in enumerate(reader, start=1):
            if len(values) != 2:
                raise ValueError(
                    f"{path}: line {line_number} must contain exactly two TSV columns, "
                    f"found {len(values)}"
                )
            en, fa = values
            if not en.strip() or not fa.strip():
                continue
            eligible_rows += 1
            pair_hash = hashlib.sha256((en + "\x1f" + fa).encode("utf-8")).hexdigest()
            row = TsvSampleRow(
                line_number=line_number,
                identifier=f"{id_prefix}:{line_number}",
                pair_sha256=pair_hash,
                en=en,
                fa=fa,
            )
            if len(sample) < count:
                sample.append(row)
            else:
                replacement_index = randomizer.randrange(eligible_rows)
                if replacement_index < count:
                    sample[replacement_index] = row

    if eligible_rows < count:
        raise ValueError(
            f"{path}: requested {count:,} TSV rows, but only {eligible_rows:,} usable rows exist"
        )
    return sorted(sample, key=lambda row: row.line_number)


def write_tsv_sample_manifest(
    output_path: Path,
    source_path: Path,
    rows: Sequence[TsvSampleRow],
    seed: int,
    id_prefix: str,
    source_instance: str,
    domain: str,
) -> None:
    """Atomically write test-set exclusion metadata for selected TSV rows."""
    manifest = {
        "source_tsv": str(source_path.resolve()),
        "selection_method": "uniform reservoir sample of non-empty two-column TSV rows",
        "seed": seed,
        "id_prefix": id_prefix,
        "source_instance": source_instance,
        "domain": domain,
        "selected_row_count": len(rows),
        "ids": [row.identifier for row in rows],
        "rows": [
            {
                "id": row.identifier,
                "line_number": row.line_number,
                "pair_sha256": row.pair_sha256,
            }
            for row in rows
        ],
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_fd, temp_name = tempfile.mkstemp(
        prefix=f".{output_path.name}.", suffix=".tmp", dir=output_path.parent
    )
    try:
        with os.fdopen(temp_fd, "w", encoding="utf-8") as destination:
            json.dump(manifest, destination, ensure_ascii=False, indent=2)
            destination.write("\n")
        os.replace(temp_name, output_path)
    except Exception:
        os.unlink(temp_name)
        raise


def aggregate_csvs(
    instances: Iterable[Instance],
    filename: str,
    output_path: Path,
    extra_rows: Iterable[dict[str, str]] = (),
) -> tuple[int, list[str]]:
    """Stream one named CSV from each instance into an atomically replaced file."""
    instances = list(instances)
    row_count = 0
    output_path.parent.mkdir(parents=True, exist_ok=True)
    LOGGER.info("aggregating %s into %s", filename, output_path)

    # An optional column is included in the output whenever ANY instance has
    # it -- not only when every instance does. `catalog.ingest` already reads
    # source_sha256 per row as `(row.get(...) or "").strip()` and falls back
    # to tier-2 (weaker) document identity per row when it's blank, so a
    # missing value from one legacy instance is exactly the "no hash for this
    # row" signal the catalog already understands. All-or-nothing here would
    # let one legacy instance silently degrade every OTHER instance's rows to
    # tier-2 too, reintroducing the cross-instance doc_key collision this
    # column exists to prevent. Only when NO instance has the column is it
    # omitted entirely, so aggregating old CSVs still produces the original
    # 4-column output. Peeking headers up front (no row data read yet) lets
    # the writer's fieldnames be decided once, before any output bytes are
    # written.
    present_optional_columns: list[str] = []
    if instances:
        headers_by_instance = {}
        for instance in instances:
            input_path = instance.directory / filename
            if not input_path.is_file():
                raise ValueError(f"{instance.name}: missing input file: {input_path}")
            with input_path.open("r", newline="", encoding="utf-8-sig") as source:
                headers_by_instance[instance.name] = next(csv.reader(source), []) or []
        present_optional_columns = [
            column
            for column in OPTIONAL_COLUMNS
            if any(column in header for header in headers_by_instance.values())
        ]

    # Writing beside the target makes replacement atomic on the destination filesystem.
    temp_fd, temp_name = tempfile.mkstemp(
        prefix=f".{output_path.name}.", suffix=".tmp", dir=output_path.parent
    )
    try:
        progress = Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(bar_width=None),
            MofNCompleteColumn(),
            TimeElapsedColumn(),
            console=CONSOLE,
        )
        with (
            progress,
            os.fdopen(temp_fd, "w", newline="", encoding="utf-8-sig") as destination,
        ):
            task_id = progress.add_task(
                f"{filename}: 0 rows, 0/{len(instances)} instances",
                total=len(instances),
            )
            writer: csv.DictWriter | None = None
            for instance_index, instance in enumerate(instances, start=1):
                input_path = instance.directory / filename
                if not input_path.is_file():
                    raise ValueError(
                        f"{instance.name}: missing input file: {input_path}"
                    )
                if input_path.resolve() == output_path.resolve():
                    raise ValueError(
                        f"output path must not overwrite input file: {input_path}"
                    )

                with input_path.open("r", newline="", encoding="utf-8-sig") as source:
                    reader = csv.DictReader(source)
                    header = reader.fieldnames
                    if not header:
                        raise ValueError(
                            f"{instance.name}: empty CSV or missing header: {input_path}"
                        )
                    missing_columns = [
                        column for column in REQUIRED_COLUMNS if column not in header
                    ]
                    if missing_columns:
                        raise ValueError(
                            f"{instance.name}: {input_path} is missing required column(s): "
                            f"{', '.join(missing_columns)}"
                        )
                    if writer is None:
                        writer = csv.DictWriter(
                            destination,
                            fieldnames=[
                                SOURCE_COLUMN,
                                *REQUIRED_COLUMNS,
                                *present_optional_columns,
                            ],
                            extrasaction="raise",
                        )
                        writer.writeheader()

                    instance_rows = 0
                    for row in reader:
                        writer.writerow(
                            {
                                SOURCE_COLUMN: instance.name,
                                **{column: row[column] for column in REQUIRED_COLUMNS},
                                **{
                                    # This instance's CSV may not have the
                                    # column at all even though another
                                    # instance's does (that's why it made it
                                    # into present_optional_columns); fall
                                    # back to "" per row rather than KeyError.
                                    column: row.get(column, "")
                                    for column in present_optional_columns
                                },
                            }
                        )
                        row_count += 1
                        instance_rows += 1
                LOGGER.info(
                    "%s: %s rows=%s", instance.name, filename, f"{instance_rows:,}"
                )
                progress.update(
                    task_id,
                    advance=1,
                    description=f"{filename}: {row_count:,} rows, "
                    f"{instance_index}/{len(instances)} instances",
                )
            for row in extra_rows:
                assert writer is not None
                writer.writerow(row)
                row_count += 1
        os.replace(temp_name, output_path)
    except Exception:
        os.unlink(temp_name)
        raise

    LOGGER.info("wrote %s rows to %s", f"{row_count:,}", output_path)
    assert writer is not None
    return row_count, [SOURCE_COLUMN, *REQUIRED_COLUMNS, *present_optional_columns]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--instance",
        action="append",
        type=parse_instance,
        required=True,
        metavar="NAME=DIRECTORY",
        help="pipeline instance label and directory; repeat once per instance",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="directory for the two aggregate CSV files",
    )
    parser.add_argument("--raw-filename", default=RAW_FILENAME)
    parser.add_argument("--clean-filename", default=CLEAN_FILENAME)
    parser.add_argument(
        "--tsv-sample-path",
        type=Path,
        help="headerless two-column English--Persian TSV to add only to the clean aggregate",
    )
    parser.add_argument(
        "--tsv-sample-rows",
        type=int,
        help="number of uniformly random TSV rows to add; requires --tsv-sample-path",
    )
    parser.add_argument(
        "--tsv-sample-seed",
        type=int,
        default=0,
        help="random seed for reproducible TSV selection (default: 0)",
    )
    parser.add_argument(
        "--tsv-id-prefix",
        default="shenasa",
        help="prefix for deterministic TSV ids; ids are PREFIX:line_number (default: shenasa)",
    )
    parser.add_argument(
        "--tsv-source-instance",
        default="shenasa",
        help="source_instance value for sampled TSV rows (default: shenasa)",
    )
    parser.add_argument(
        "--tsv-domain",
        default="shenasa",
        help="domain value for sampled TSV rows (default: shenasa)",
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        default=Path("logs/aggregate_instance_outputs.log"),
        help="path for the rotating log file",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    log_file = setup_logging(args.log_file)
    try:
        if bool(args.tsv_sample_path) != bool(args.tsv_sample_rows):
            raise ValueError(
                "--tsv-sample-path and --tsv-sample-rows must be used together"
            )
        validate_instances(args.instance)
        output_dir = args.output_dir.expanduser()
        sampled_rows: list[TsvSampleRow] = []
        if args.tsv_sample_path:
            sampled_rows = sample_tsv_rows(
                args.tsv_sample_path.expanduser(),
                args.tsv_sample_rows,
                args.tsv_sample_seed,
                args.tsv_id_prefix,
            )
            LOGGER.info(
                "selected %s rows from TSV %s with seed=%s",
                f"{len(sampled_rows):,}",
                args.tsv_sample_path,
                args.tsv_sample_seed,
            )
        LOGGER.info(
            "aggregating %s instance(s) into %s; log file: %s",
            len(args.instance),
            output_dir,
            log_file,
        )
        raw_rows, _ = aggregate_csvs(
            args.instance,
            args.raw_filename,
            output_dir / "final_translations_aggregated.csv",
        )
        clean_rows, _ = aggregate_csvs(
            args.instance,
            args.clean_filename,
            output_dir / "preprocessed_translations_aggregated.csv",
            extra_rows=(
                {
                    SOURCE_COLUMN: args.tsv_source_instance,
                    "id": row.identifier,
                    "en": row.en,
                    "fa": row.fa,
                    "domain": args.tsv_domain,
                }
                for row in sampled_rows
            ),
        )
        if sampled_rows:
            write_tsv_sample_manifest(
                output_dir / TSV_SAMPLE_MANIFEST,
                args.tsv_sample_path.expanduser(),
                sampled_rows,
                args.tsv_sample_seed,
                args.tsv_id_prefix,
                args.tsv_source_instance,
                args.tsv_domain,
            )
    except (OSError, ValueError) as error:
        LOGGER.error("aggregation failed: %s", error)
        CONSOLE.print(f"[bold red]aggregation failed:[/bold red] {error}")
        return 2

    CONSOLE.print(
        f"[bold green]Aggregated[/bold green] {len(args.instance)} instance(s)."
    )
    CONSOLE.print(
        f"raw rows=[cyan]{raw_rows}[/cyan] "
        f"output=[cyan]{output_dir / 'final_translations_aggregated.csv'}[/cyan]"
    )
    if sampled_rows:
        CONSOLE.print(
            f"TSV rows added=[cyan]{len(sampled_rows)}[/cyan] "
            f"manifest=[cyan]{output_dir / TSV_SAMPLE_MANIFEST}[/cyan]"
        )
    CONSOLE.print(
        f"clean rows=[cyan]{clean_rows}[/cyan] "
        f"output=[cyan]{output_dir / 'preprocessed_translations_aggregated.csv'}[/cyan]"
    )
    CONSOLE.print(
        f"Use [bold]({SOURCE_COLUMN}, id)[/bold] as the cross-instance row identity."
    )
    LOGGER.info(
        "raw rows=%s output=%s",
        raw_rows,
        output_dir / "final_translations_aggregated.csv",
    )
    LOGGER.info(
        "clean rows=%s output=%s",
        clean_rows,
        output_dir / "preprocessed_translations_aggregated.csv",
    )
    LOGGER.info("log file: %s", log_file)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
