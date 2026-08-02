"""Filesystem layer for the dataset catalog.

Both tables are append-only Parquet partitioned by run. Nothing is ever updated
in place, so a reader never observes a partially applied change and history is
never lost. Partition writes go to a `.tmp-` directory and are moved into place
with os.replace, so an interrupted ingest leaves no visible half-written
partition.

This is the only module in the package that touches the filesystem.
"""

import contextlib
import errno
import fcntl
import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from catalog.identity import NORMALIZER_VERSION

ROWS_SCHEMA = pa.schema(
    [
        ("row_key", pa.string()),
        ("src_key", pa.string()),
        ("split_key", pa.string()),
        ("src_lang", pa.string()),
        ("tgt_lang", pa.string()),
        ("src_text", pa.string()),
        ("tgt_text", pa.string()),
        ("domain", pa.string()),
        ("source_instance", pa.string()),
        ("source_id", pa.string()),
        ("source_doc", pa.string()),
        ("source_sha256", pa.string()),
        ("created_at", pa.string()),
        ("ingest_run", pa.string()),
        ("curation_note", pa.string()),
        ("pipeline_version", pa.string()),
        ("gate_reason", pa.string()),
    ]
)

USAGE_SCHEMA = pa.schema(
    [
        ("row_key", pa.string()),
        ("run_id", pa.string()),
        ("purpose", pa.string()),
        ("used_at", pa.string()),
        ("model_tag", pa.string()),
    ]
)


class CatalogError(Exception):
    """Base error for catalog storage problems."""


class NormalizerVersionError(CatalogError):
    """Stored normalizer version differs from the running code."""


class CatalogLockedError(CatalogError):
    """Another process holds the catalog write lock."""


def utc_now_iso():
    return datetime.now(timezone.utc).isoformat()


def init_catalog(root, salt, test_bp):
    """Create the catalog layout and manifest; return the manifest."""
    root = Path(root)
    (root / "rows").mkdir(parents=True, exist_ok=True)
    (root / "usage").mkdir(parents=True, exist_ok=True)
    (root / "rejects").mkdir(parents=True, exist_ok=True)
    manifest = {
        "salt": salt,
        "test_bp": test_bp,
        "normalizer_version": NORMALIZER_VERSION,
        "created_at": utc_now_iso(),
        "ingest_runs": [],
    }
    write_manifest(root, manifest)
    return manifest


def read_manifest(root):
    path = Path(root) / "manifest.json"
    if not path.is_file():
        raise CatalogError(f"no manifest at {path}; run `catalog.ingest --init` first")
    return json.loads(path.read_text(encoding="utf-8"))


def write_manifest(root, manifest):
    """Write the manifest atomically so a crash cannot truncate it."""
    root = Path(root)
    tmp = root / ".manifest.json.tmp"
    tmp.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, root / "manifest.json")


def check_normalizer_version(manifest):
    stored = manifest.get("normalizer_version")
    if stored != NORMALIZER_VERSION:
        raise NormalizerVersionError(
            f"catalog was built with normalizer version {stored}, code is at "
            f"{NORMALIZER_VERSION}; every src_key is invalid until you run "
            "`migrate --rehash`"
        )


@contextlib.contextmanager
def catalog_lock(root):
    """Enforce the single-writer assumption. Fails loudly rather than waiting."""
    lock_path = Path(root) / ".lock"
    handle = lock_path.open("w")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise CatalogLockedError(
                    f"another process holds the catalog lock at {lock_path}"
                ) from exc
            raise
        yield
    finally:
        handle.close()


def _write_partition(root, table_dir, partition_key, partition_value, records, schema):
    """Write one partition atomically, replacing any prior partition of the same
    key; return the number of rows written.

    This REPLACE semantic is correct for the rows table: re-running an ingest
    with the same ingest_run is meant to overwrite that run's rows (idempotence).
    It is wrong for logs that must never lose history — see `_append_partition`.
    """
    if not records:
        return 0
    base = Path(root) / table_dir
    final = base / f"{partition_key}={partition_value}"
    tmp = base / f".tmp-{partition_value}"
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    columns = {name: [record.get(name) for record in records] for name in schema.names}
    pq.write_table(pa.table(columns, schema=schema), tmp / "part-0.parquet")
    if final.exists():
        shutil.rmtree(final)
    os.replace(tmp, final)
    return len(records)


def _append_partition(root, table_dir, partition_key, partition_value, records, schema):
    """Add a new part file to a partition without disturbing existing part files.

    Unlike `_write_partition` (which replaces a whole partition directory — the
    correct behavior for re-running an ingest run), this is for append-only logs:
    usage events must accumulate across every write under the same partition
    key, so exporting train and then test under the same run_id must not erase
    the first export's events. Each part file is still written via a
    tmp-then-`os.replace` so a crash cannot leave a half-written part visible.
    """
    if not records:
        return 0
    base = Path(root) / table_dir
    final = base / f"{partition_key}={partition_value}"
    final.mkdir(parents=True, exist_ok=True)

    next_index = 0
    indices = []
    for path in final.glob("part-*.parquet"):
        try:
            indices.append(int(path.stem.split("-", 1)[1]))
        except (IndexError, ValueError):
            continue
    if indices:
        next_index = max(indices) + 1

    columns = {name: [record.get(name) for record in records] for name in schema.names}
    tmp = final / f".tmp-part-{next_index}.parquet"
    pq.write_table(pa.table(columns, schema=schema), tmp)
    os.replace(tmp, final / f"part-{next_index}.parquet")
    return len(records)


def append_rows(root, ingest_run, records):
    return _write_partition(
        root, "rows", "ingest_run", ingest_run, records, ROWS_SCHEMA
    )


def append_usage(root, run_id, records):
    return _append_partition(root, "usage", "run_id", run_id, records, USAGE_SCHEMA)


def _parquet_glob(root, table_dir):
    """Return a glob for a table, or None when it holds no partitions yet."""
    base = Path(root) / table_dir
    if not base.is_dir() or not any(base.glob("*=*/*.parquet")):
        return None
    return str(base / "*" / "*.parquet")


def read_rows(root):
    pattern = _parquet_glob(root, "rows")
    if pattern is None:
        return ROWS_SCHEMA.empty_table()
    # duckdb's .arrow() returns a RecordBatchReader on this duckdb version, not
    # a pa.Table; to_arrow_table() gives the materialized Table callers expect.
    return duckdb.sql(f"SELECT * FROM read_parquet('{pattern}')").to_arrow_table()


def existing_row_keys(root):
    """Project only row_key so payload columns are never read off disk."""
    pattern = _parquet_glob(root, "rows")
    if pattern is None:
        return set()
    rows = duckdb.sql(f"SELECT row_key FROM read_parquet('{pattern}')").fetchall()
    return {row[0] for row in rows}


def verify(root):
    """Return a list of integrity problems; empty means healthy."""
    problems = []
    rows_pattern = _parquet_glob(root, "rows")
    usage_pattern = _parquet_glob(root, "usage")

    if rows_pattern is not None:
        duplicates = duckdb.sql(
            f"SELECT row_key, count(*) AS n FROM read_parquet('{rows_pattern}') "
            "GROUP BY row_key HAVING n > 1"
        ).fetchall()
        for row_key, count in duplicates:
            problems.append(f"duplicate row_key {row_key} appears {count} times")

    if usage_pattern is not None:
        if rows_pattern is None:
            orphans = duckdb.sql(
                f"SELECT DISTINCT row_key FROM read_parquet('{usage_pattern}')"
            ).fetchall()
        else:
            orphans = duckdb.sql(
                f"SELECT DISTINCT u.row_key FROM read_parquet('{usage_pattern}') u "
                f"LEFT JOIN read_parquet('{rows_pattern}') r USING (row_key) "
                "WHERE r.row_key IS NULL"
            ).fetchall()
        for (row_key,) in orphans:
            problems.append(f"orphan usage event references unknown row_key {row_key}")

    manifest_runs = {
        entry["ingest_run"] for entry in read_manifest(root).get("ingest_runs", [])
    }
    disk_runs = {
        path.name.split("=", 1)[1]
        for path in (Path(root) / "rows").glob("ingest_run=*")
    }
    for missing in sorted(disk_runs - manifest_runs):
        problems.append(f"partition {missing} on disk is absent from the manifest")
    for missing in sorted(manifest_runs - disk_runs):
        problems.append(f"manifest run {missing} has no partition on disk")

    return problems
