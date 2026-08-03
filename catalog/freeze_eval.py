"""Freeze an immutable evaluation set.

The hash split grows with the corpus, which keeps the test set representative
but means scores from different months are not strictly comparable. A frozen
snapshot fixes a row_key list once so long-run comparisons stay honest.

Frozen sets are append-only artifacts: supersede `eval_v1` by writing
`eval_v2`, never by editing `eval_v1`.
"""

import argparse
import json
import re
import sys
from pathlib import Path

from catalog.split import split_key_of, split_of
from catalog.store import CatalogError, read_manifest, read_rows

_VERSION_SUFFIX = re.compile(r"_v(\d+)$")


def _frozen_path(root, name):
    return Path(root) / f"{name}.json"


def _next_name(name):
    """Suggest the next version name: eval_v1 -> eval_v2, otherwise name_v2."""
    match = _VERSION_SUFFIX.search(name)
    if match:
        next_version = int(match.group(1)) + 1
        return name[: match.start()] + f"_v{next_version}"
    return f"{name}_v2"


def freeze(root, name="eval_v1", domain=None):
    """Snapshot the current test-side row_keys; return how many were frozen."""
    path = _frozen_path(root, name)
    if path.exists():
        raise FileExistsError(
            f"{path} already exists; frozen sets are immutable — write "
            f"{_next_name(name)} instead"
        )
    manifest = read_manifest(root)
    salt = manifest["salt"]
    test_bp = manifest["test_bp"]
    val_bp = manifest.get("val_bp", 0)
    level = manifest.get("split_level", "row")

    row_keys = []
    for record in read_rows(root).to_pylist():
        if domain is not None and record["domain"] != domain:
            continue
        if split_of(split_key_of(record, level), salt, test_bp, val_bp) == "test":
            row_keys.append(record["row_key"])

    path.write_text(
        json.dumps(
            {
                "name": name,
                "salt": salt,
                "test_bp": test_bp,
                "val_bp": val_bp,
                "split_level": level,
                "row_keys": sorted(row_keys),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return len(row_keys)


def load_frozen(root, name="eval_v1"):
    """Return the frozen row_key set, or an empty set when it does not exist."""
    path = _frozen_path(root, name)
    if not path.is_file():
        return set()
    return set(json.loads(path.read_text(encoding="utf-8"))["row_keys"])


def main(argv=None):
    parser = argparse.ArgumentParser(description="Freeze an immutable evaluation set.")
    parser.add_argument("--catalog", required=True, type=Path)
    parser.add_argument("--name", default="eval_v1")
    parser.add_argument("--domain", default=None)
    args = parser.parse_args(argv)

    if not Path(args.catalog).is_dir():
        print(f"error: no catalog directory at {args.catalog}", file=sys.stderr)
        return 1

    try:
        count = freeze(args.catalog, name=args.name, domain=args.domain)
    except FileExistsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except CatalogError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"froze {count} rows into {args.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
