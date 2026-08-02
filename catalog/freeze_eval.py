"""Freeze an immutable evaluation set.

The hash split grows with the corpus, which keeps the test set representative
but means scores from different months are not strictly comparable. A frozen
snapshot fixes a row_key list once so long-run comparisons stay honest.

Frozen sets are append-only artifacts: supersede `eval_v1` by writing
`eval_v2`, never by editing `eval_v1`.
"""

import argparse
import json
from pathlib import Path

from catalog.split import split_of
from catalog.store import read_manifest, read_rows


def _frozen_path(root, name):
    return Path(root) / f"{name}.json"


def freeze(root, name="eval_v1", domain=None):
    """Snapshot the current test-side row_keys; return how many were frozen."""
    path = _frozen_path(root, name)
    if path.exists():
        raise FileExistsError(
            f"{path} already exists; frozen sets are immutable — write {name}_v2 instead"
        )
    manifest = read_manifest(root)
    salt = manifest["salt"]
    test_bp = manifest["test_bp"]

    row_keys = []
    for record in read_rows(root).to_pylist():
        if domain is not None and record["domain"] != domain:
            continue
        if split_of(record["split_key"], salt, test_bp) == "test":
            row_keys.append(record["row_key"])

    path.write_text(
        json.dumps(
            {"name": name, "salt": salt, "test_bp": test_bp, "row_keys": sorted(row_keys)},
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

    count = freeze(args.catalog, name=args.name, domain=args.domain)
    print(f"froze {count} rows into {args.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
