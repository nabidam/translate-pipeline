"""Change a catalog's split-determining settings, deliberately and visibly.

`split_level`, `test_bp`, and `val_bp` all decide which side a row lands on.
Changing any of them reshuffles the catalog, which can move rows a model has
already trained on into the test set. So this is its own command, it reports
the damage before doing anything, and it does nothing at all without
--confirm.

`salt` also decides which side a row lands on, but it is deliberately NOT one
of this command's options: unlike the other three, a new salt has no
relationship to the old assignment (every bucket is effectively re-rolled at
random), which is strictly more drastic than widening a band or switching
levels. There is no supported way to change it after `init` — pick it
carefully once.
"""

import argparse
import sys
from pathlib import Path

from catalog.split import BUCKETS, SPLIT_LEVELS, split_key_of, split_of
from catalog.store import (
    CatalogError,
    catalog_lock,
    read_manifest,
    read_rows,
    write_manifest,
)


def _resolved(manifest, split_level, test_bp, val_bp):
    return (
        manifest.get("split_level", "row") if split_level is None else split_level,
        manifest["test_bp"] if test_bp is None else test_bp,
        manifest.get("val_bp", 0) if val_bp is None else val_bp,
    )


def _validate(split_level, test_bp, val_bp):
    if split_level not in SPLIT_LEVELS:
        raise ValueError(
            f"unknown split level {split_level!r}; expected one of {sorted(SPLIT_LEVELS)}"
        )
    if test_bp < 0 or val_bp < 0 or test_bp + val_bp > BUCKETS:
        raise ValueError(
            f"invalid bands: test_bp={test_bp} val_bp={val_bp} (must be "
            f"non-negative and sum to at most {BUCKETS})"
        )


def impact_of(root, split_level=None, test_bp=None, val_bp=None):
    """Report how many rows would change sides. Changes nothing."""
    manifest = read_manifest(root)
    new_level, new_test, new_val = _resolved(manifest, split_level, test_bp, val_bp)
    _validate(new_level, new_test, new_val)

    salt = manifest["salt"]
    old_level = manifest.get("split_level", "row")
    old_test = manifest["test_bp"]
    old_val = manifest.get("val_bp", 0)

    moved = 0
    total = 0
    from_counts = {}
    to_counts = {}
    for record in read_rows(root).to_pylist():
        total += 1
        before = split_of(split_key_of(record, old_level), salt, old_test, old_val)
        after = split_of(split_key_of(record, new_level), salt, new_test, new_val)
        from_counts[before] = from_counts.get(before, 0) + 1
        to_counts[after] = to_counts.get(after, 0) + 1
        if before != after:
            moved += 1
    return {
        "total": total,
        "moved": moved,
        "from_counts": from_counts,
        "to_counts": to_counts,
        "from": {"split_level": old_level, "test_bp": old_test, "val_bp": old_val},
        "to": {"split_level": new_level, "test_bp": new_test, "val_bp": new_val},
    }


def migrate(root, split_level=None, test_bp=None, val_bp=None, confirm=False):
    """Apply new split settings when `confirm`; otherwise report and stop."""
    report = impact_of(root, split_level, test_bp, val_bp)
    if not confirm:
        return report
    with catalog_lock(root):
        manifest = read_manifest(root)
        manifest["split_level"] = report["to"]["split_level"]
        manifest["test_bp"] = report["to"]["test_bp"]
        manifest["val_bp"] = report["to"]["val_bp"]
        write_manifest(root, manifest)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description="Change catalog split settings.")
    parser.add_argument("--catalog", required=True, type=Path)
    parser.add_argument("--split-level", choices=sorted(SPLIT_LEVELS), default=None)
    parser.add_argument("--test-bp", type=int, default=None)
    parser.add_argument("--val-bp", type=int, default=None)
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="apply the change; without this the command only reports impact",
    )
    args = parser.parse_args(argv)

    if not args.catalog.is_dir():
        print(f"error: no catalog at {args.catalog}", file=sys.stderr)
        return 1
    try:
        report = migrate(
            args.catalog,
            split_level=args.split_level,
            test_bp=args.test_bp,
            val_bp=args.val_bp,
            confirm=args.confirm,
        )
    except (CatalogError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"from: {report['from']}")
    print(f"to:   {report['to']}")
    print(f"{report['moved']} of {report['total']} rows change sides")
    print(f"before: {report['from_counts']}")
    print(f"after:  {report['to_counts']}")
    if not args.confirm:
        print("dry run — nothing changed. Re-run with --confirm to apply.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
