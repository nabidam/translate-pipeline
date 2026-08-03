"""Merge pipeline instance CSVs into the catalog.

This module deliberately imports only `catalog.split.SPLIT_LEVELS` (the
`--split-level` choices, used solely at `--init` time) and never
`split_of`/`split_key_of`. Adding data must never be able to change an
existing row's train/test assignment, and the simplest way to guarantee
that is to make the split computation itself unreachable from here.

Instance CSVs use the pipeline's export columns `id,en,fa,domain`. Those
column names are positional: `en` holds the source text and `fa` the target
text whatever the declared language pair is.
"""

import argparse
import csv
import secrets
import sys
from dataclasses import dataclass
from pathlib import Path

from catalog.identity import (
    UnsupportedLanguageError,
    doc_key_of,
    normalize_lang,
    row_key_of,
    src_key_of,
)
from catalog.split import DEFAULT_TEST_BP, DEFAULT_VAL_BP, SPLIT_LEVELS
from catalog.store import (
    CatalogError,
    append_rows,
    catalog_lock,
    check_ingest_run_available,
    check_normalizer_version,
    existing_row_keys,
    init_catalog,
    read_manifest,
    utc_now_iso,
    write_manifest,
)

DEFAULT_FILENAME = "final_translations.csv"


@dataclass
class InstanceSpec:
    name: str
    path: Path
    src_lang: str = "en"
    tgt_lang: str = "fa"


@dataclass
class IngestStats:
    read: int = 0
    new: int = 0
    dup_existing: int = 0
    dup_in_run: int = 0
    malformed: int = 0


def parse_instance(spec):
    """Parse `name=path` or `name=path:src_lang:tgt_lang`."""
    if "=" not in spec:
        raise ValueError(f"instance must be name=path, got {spec!r}")
    name, _, remainder = spec.partition("=")
    parts = remainder.split(":")
    if len(parts) == 1:
        return InstanceSpec(name=name, path=Path(parts[0]))
    if len(parts) == 3:
        return InstanceSpec(
            name=name,
            path=Path(parts[0]),
            src_lang=normalize_lang(parts[1]),
            tgt_lang=normalize_lang(parts[2]),
        )
    raise ValueError(
        f"instance must be name=path or name=path:src_lang:tgt_lang, got {spec!r}"
    )


def _read_instance_rows(spec, filename):
    path = spec.path / filename
    if not path.is_file():
        raise CatalogError(f"instance {spec.name}: no {filename} at {path}")
    with path.open("r", newline="", encoding="utf-8-sig") as handle:
        yield from csv.DictReader(handle)


def ingest(root, instances, ingest_run, filename=DEFAULT_FILENAME):
    """Append rows not already present; return per-instance statistics."""
    manifest = read_manifest(root)
    check_normalizer_version(manifest)
    if "split_level" not in manifest:
        raise CatalogError(
            "catalog manifest predates document-level splitting (no "
            "'split_level' key); existing_row_keys only projects row_key, "
            "so ingest would appear to succeed but every later read would "
            "fail with a duckdb schema mismatch on the missing 'doc_key' "
            "column. Rebuild the catalog with `catalog.ingest --init` (or "
            "migrate an existing one) before ingesting into it."
        )
    # Fail before reading any CSVs: append_rows enforces this too, but
    # checking here avoids doing all the instance parsing work only to
    # discover the run id is already taken.
    check_ingest_run_available(root, ingest_run)

    pre_existing = existing_row_keys(root)
    seen = set(pre_existing)
    stats = {}
    records = []
    created_at = utc_now_iso()

    # Sort by name so a duplicate shared by two instances always resolves to
    # the same winner regardless of command-line order.
    for spec in sorted(instances, key=lambda item: item.name):
        src_lang = normalize_lang(spec.src_lang)
        tgt_lang = normalize_lang(spec.tgt_lang)
        counters = IngestStats()
        stats[spec.name] = counters

        for row in _read_instance_rows(spec, filename):
            counters.read += 1
            src_text = (row.get("en") or "").strip()
            tgt_text = (row.get("fa") or "").strip()
            if not src_text or not tgt_text:
                counters.malformed += 1
                continue

            src_key = src_key_of(src_text)
            row_key = row_key_of(src_key, src_lang, tgt_lang)
            source_id = row.get("id") or ""
            source_doc = source_id.split(":")[0]
            source_sha256 = (row.get("source_sha256") or "").strip()
            if row_key in seen:
                # Distinguish "already in the catalog" from "another instance
                # in this same run got here first" -- different operator signals.
                if row_key in pre_existing:
                    counters.dup_existing += 1
                else:
                    counters.dup_in_run += 1
                continue

            seen.add(row_key)
            counters.new += 1
            records.append(
                {
                    "row_key": row_key,
                    "src_key": src_key,
                    "doc_key": doc_key_of(
                        source_sha256, spec.name, source_doc, src_key
                    ),
                    "cluster_key": None,
                    "src_lang": src_lang,
                    "tgt_lang": tgt_lang,
                    "src_text": src_text,
                    "tgt_text": tgt_text,
                    "domain": row.get("domain") or "unknown",
                    "source_instance": spec.name,
                    "source_id": source_id,
                    "source_doc": source_doc,
                    "source_sha256": source_sha256,
                    "created_at": created_at,
                    "ingest_run": ingest_run,
                    "curation_note": f"pipeline export from instance {spec.name}",
                    "pipeline_version": "",
                    "gate_reason": "approved",
                }
            )

    append_rows(root, ingest_run, records)
    manifest["ingest_runs"].append(
        {
            "ingest_run": ingest_run,
            "at": created_at,
            "new_rows": len(records),
            "instances": {name: vars(counters) for name, counters in stats.items()},
        }
    )
    write_manifest(root, manifest)
    return stats


def _default_ingest_run():
    """Build a filesystem-safe, collision-resistant default ingest run id.

    A plain timestamp has only one-second resolution: two ingests started in
    the same second would collide on the same partition name, and
    `append_rows` overwrites a partition of the same name, silently losing
    the first run's rows. A short random suffix makes collisions
    astronomically unlikely without requiring sub-second timestamp parsing.
    """
    stamp = (
        utc_now_iso()
        .replace(":", "")
        .replace("-", "")
        .replace(".", "")
        .replace("+", "")
    )
    return f"{stamp}-{secrets.token_hex(3)}"


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Ingest instance CSVs into the catalog."
    )
    parser.add_argument("--catalog", required=True, type=Path)
    parser.add_argument(
        "--instance",
        action="append",
        required=True,
        dest="instances",
        help="name=path or name=path:src_lang:tgt_lang",
    )
    parser.add_argument("--filename", default=DEFAULT_FILENAME)
    parser.add_argument("--ingest-run", default=None)
    parser.add_argument("--init", action="store_true", help="create the catalog first")
    parser.add_argument("--salt", default=None, help="required with --init")
    parser.add_argument(
        "--test-bp",
        type=int,
        default=None,
        help=f"test band in basis points, --init only (default {DEFAULT_TEST_BP})",
    )
    parser.add_argument(
        "--split-level",
        choices=sorted(SPLIT_LEVELS),
        default=None,
        help=(
            "split granularity, set once at --init and recorded in the "
            "manifest (default 'document'); changing it on an existing "
            "catalog requires `python -m catalog.migrate`, not this flag"
        ),
    )
    parser.add_argument(
        "--val-bp",
        type=int,
        default=None,
        help=f"validation band in basis points, --init only (default {DEFAULT_VAL_BP})",
    )
    args = parser.parse_args(argv)

    try:
        specs = [parse_instance(item) for item in args.instances]
    except (ValueError, UnsupportedLanguageError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.init:
        if not args.salt:
            print("error: --init requires --salt", file=sys.stderr)
            return 2
        # catalog_lock opens <root>/.lock, so the root must exist before the
        # lock can be taken; creating the directory here does not mutate
        # catalog state, so it is safe to do outside the lock.
        args.catalog.mkdir(parents=True, exist_ok=True)
    elif (
        args.split_level is not None
        or args.test_bp is not None
        or args.val_bp is not None
    ):
        # These flags only take effect at --init time; init_catalog is never
        # called otherwise, so silently accepting them here would make an
        # operator believe they changed an existing catalog's split when
        # nothing happened. That is exactly the manifest-guard hazard this
        # catalog's design intentionally raises loud errors for elsewhere.
        print(
            "error: --split-level/--test-bp/--val-bp only take effect with "
            "--init; to change these on an existing catalog use "
            "`python -m catalog.migrate` instead",
            file=sys.stderr,
        )
        return 2

    ingest_run = args.ingest_run or _default_ingest_run()

    try:
        with catalog_lock(args.catalog):
            if args.init:
                init_catalog(
                    args.catalog,
                    salt=args.salt,
                    test_bp=args.test_bp
                    if args.test_bp is not None
                    else DEFAULT_TEST_BP,
                    val_bp=args.val_bp if args.val_bp is not None else DEFAULT_VAL_BP,
                    split_level=args.split_level or "document",
                )
            stats = ingest(args.catalog, specs, ingest_run, filename=args.filename)
    except (CatalogError, UnsupportedLanguageError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    for name, counters in sorted(stats.items()):
        print(
            f"{name}: read={counters.read} new={counters.new} "
            f"dup_existing={counters.dup_existing} dup_in_run={counters.dup_in_run} "
            f"malformed={counters.malformed}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
