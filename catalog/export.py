"""Emit fine-tuning files and record what was used.

Splits are computed here, never read from storage. Frozen eval rows are
subtracted from both sides because an explicit list must beat the hash
function.

This is the only module that writes usage events.
"""

import argparse
import json
import sys
from pathlib import Path

from catalog.freeze_eval import load_frozen
from catalog.split import split_key_of, split_of
from catalog.store import (
    CatalogError,
    SplitSettingsMismatchError,
    append_usage,
    catalog_lock,
    check_split_settings,
    read_manifest,
    read_rows,
    utc_now_iso,
)

EXPORT_FIELDS = (
    "row_key",
    "src_key",
    "src_lang",
    "tgt_lang",
    "src_text",
    "tgt_text",
    "domain",
)


class SaltMismatchError(SplitSettingsMismatchError):
    """Raised by `select_rows` when a supplied `--salt` differs from the
    catalog's stored one; reading under the wrong salt would reshuffle
    every row's train/test assignment."""


def select_rows(
    root,
    split,
    domain=None,
    tgt_lang=None,
    salt=None,
    split_level=None,
    frozen_name="eval_v1",
    _manifest=None,
):
    """Return catalog rows on the requested side, minus the frozen eval set.

    `_manifest`, when given, skips the extra `read_manifest` call — `export`
    passes its own already-loaded manifest through so the manifest file is
    read exactly once per export instead of twice.
    """
    manifest = _manifest if _manifest is not None else read_manifest(root)
    if salt is not None and salt != manifest["salt"]:
        raise SaltMismatchError(
            f"configured salt {salt!r} differs from the catalog's "
            f"{manifest['salt']!r}; exporting would reshuffle every split"
        )
    check_split_settings(manifest, split_level=split_level)
    effective_salt = manifest["salt"]
    test_bp = manifest["test_bp"]
    val_bp = manifest.get("val_bp", 0)
    level = manifest.get("split_level", "row")
    frozen = load_frozen(root, frozen_name)

    selected = []
    for record in read_rows(root).to_pylist():
        if record["row_key"] in frozen:
            continue
        if domain is not None and record["domain"] != domain:
            continue
        if tgt_lang is not None and record["tgt_lang"] != tgt_lang:
            continue
        if (
            split_of(split_key_of(record, level), effective_salt, test_bp, val_bp)
            == split
        ):
            selected.append(record)
    return selected


def export(
    root,
    out_dir,
    split,
    run_id,
    model_tag="",
    domain=None,
    tgt_lang=None,
    salt=None,
    split_level=None,
    record_usage=True,
):
    """Write `<split>.jsonl` plus a manifest; return the row count.

    Holds the catalog write lock for its full body (selection + writes), so two
    concurrent `export()` calls against the same catalog cannot interleave on
    the usage partition. `main()` no longer takes the lock separately — nesting
    it here and in `main` would deadlock, since `catalog_lock` is non-blocking
    and raises on a second acquisition within the same process.
    """
    root = Path(root)
    if not root.is_dir():
        raise CatalogError(
            f"no catalog directory at {root}; run `catalog.ingest --init` first"
        )

    with catalog_lock(root):
        manifest = read_manifest(root)
        rows = select_rows(
            root,
            split,
            domain=domain,
            tgt_lang=tgt_lang,
            salt=salt,
            split_level=split_level,
            _manifest=manifest,
        )
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)

        target = out_dir / f"{split}.jsonl"
        with target.open("w", encoding="utf-8") as handle:
            for record in rows:
                payload = {field: record[field] for field in EXPORT_FIELDS}
                handle.write(json.dumps(payload, ensure_ascii=False) + "\n")

        used_at = utc_now_iso()
        (out_dir / "export_manifest.json").write_text(
            json.dumps(
                {
                    "run_id": run_id,
                    "split": split,
                    "rows": len(rows),
                    "salt": manifest["salt"],
                    "domain": domain,
                    "tgt_lang": tgt_lang,
                    "model_tag": model_tag,
                    "exported_at": used_at,
                },
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        if record_usage and rows:
            append_usage(
                root,
                run_id,
                [
                    {
                        "row_key": record["row_key"],
                        "run_id": run_id,
                        "purpose": split,
                        "used_at": used_at,
                        "model_tag": model_tag,
                    }
                    for record in rows
                ],
            )
        return len(rows)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Export a split for fine-tuning.")
    parser.add_argument("--catalog", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument(
        "--split", required=True, choices=["train", "validation", "test"]
    )
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--model-tag", default="")
    parser.add_argument("--domain", default=None)
    parser.add_argument("--tgt-lang", default=None)
    parser.add_argument(
        "--salt",
        default=None,
        help="assert the catalog's salt matches this value; raises on mismatch",
    )
    parser.add_argument(
        "--split-level",
        default=None,
        choices=["row", "document"],
        help="assert the catalog's split level matches this value; raises on mismatch",
    )
    args = parser.parse_args(argv)

    try:
        count = export(
            args.catalog,
            args.out,
            args.split,
            run_id=args.run_id,
            model_tag=args.model_tag,
            domain=args.domain,
            tgt_lang=args.tgt_lang,
            salt=args.salt,
            split_level=args.split_level,
        )
    except CatalogError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"exported {count} {args.split} rows to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
