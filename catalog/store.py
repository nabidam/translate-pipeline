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
from catalog.split import BUCKETS, DEFAULT_TEST_BP, DEFAULT_VAL_BP, SPLIT_LEVELS

ROWS_SCHEMA = pa.schema(
    [
        ("row_key", pa.string()),
        ("src_key", pa.string()),
        ("doc_key", pa.string()),
        ("cluster_key", pa.string()),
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


class CatalogExistsError(CatalogError):
    """`init_catalog` was called against a root that already has a manifest."""


class IngestRunExistsError(CatalogError):
    """An `ingest_run` id was reused; the prior partition would be destroyed."""


class SplitSettingsMismatchError(CatalogError):
    """A setting that determines split assignment differs from the stored one."""


def utc_now_iso():
    return datetime.now(timezone.utc).isoformat()


def init_catalog(
    root,
    salt,
    test_bp=DEFAULT_TEST_BP,
    val_bp=DEFAULT_VAL_BP,
    split_level="document",
):
    """Create the catalog layout and manifest; return the manifest.

    Refuses to run against a root that already has a manifest: overwriting it
    would mint a new salt, and the salt is baked into every row's train/test
    bucket (`sha256(f"{salt}:{src_key}")[:8] % 10000`). Re-initialising in
    place would silently reshuffle every existing row's split while leaving
    all prior `rows/` partitions on disk, and would wipe `ingest_runs`
    history along with it.
    """
    root = Path(root)
    if (root / "manifest.json").is_file():
        raise CatalogExistsError(
            f"catalog already exists at {root}; re-initialising would "
            "regenerate the salt and reshuffle every row's train/test split, "
            "and would erase the ingest history. Drop --init to add data to "
            "the existing catalog, or remove the catalog directory first if "
            "you really mean to start over."
        )
    if split_level not in SPLIT_LEVELS:
        raise ValueError(
            f"unknown split level {split_level!r}; expected one of {sorted(SPLIT_LEVELS)}"
        )
    if test_bp < 0 or val_bp < 0 or test_bp + val_bp > BUCKETS:
        raise ValueError(
            f"invalid bands: test_bp={test_bp} val_bp={val_bp} (must be "
            f"non-negative and sum to at most {BUCKETS})"
        )
    (root / "rows").mkdir(parents=True, exist_ok=True)
    (root / "usage").mkdir(parents=True, exist_ok=True)
    (root / "rejects").mkdir(parents=True, exist_ok=True)
    manifest = {
        "salt": salt,
        "test_bp": test_bp,
        "val_bp": val_bp,
        "split_level": split_level,
        "normalizer_version": NORMALIZER_VERSION,
        "created_at": utc_now_iso(),
        "ingest_runs": [],
    }
    write_manifest(root, manifest)
    return manifest


def check_split_settings(
    manifest, salt=None, test_bp=None, val_bp=None, split_level=None
):
    """Raise unless every supplied setting matches the stored one.

    `salt`, `test_bp`, `val_bp`, and `split_level` all determine which side a
    row lands on. Reading a catalog under a different value would silently
    reshuffle it, moving rows the model already trained on into the test set.
    Passing None for a setting means "do not assert on it".
    """
    supplied = {
        "salt": salt,
        "test_bp": test_bp,
        "val_bp": val_bp,
        "split_level": split_level,
    }
    for name, value in supplied.items():
        if value is None:
            continue
        stored = manifest.get(name)
        if value != stored:
            if name == "salt":
                fix = (
                    "there is no supported way to change a catalog's salt; "
                    "pass the catalog's own salt (or omit --salt to use it "
                    "as stored)."
                )
            else:
                fix = "Use `python -m catalog.migrate` to change it deliberately."
            raise SplitSettingsMismatchError(
                f"{name}={value!r} differs from the catalog's {stored!r}; "
                f"reading under it would reshuffle every split. {fix}"
            )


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
    """Write one partition atomically; return the number of rows written.

    This REPLACES any existing directory at the target partition path. That
    is NOT an idempotence mechanism: callers (`append_rows`) already dedup
    incoming records against `existing_row_keys` before calling this, so a
    second call under a partition value that was already written would only
    contain the handful of genuinely new rows -- and replacing the directory
    with just those rows would destroy every row from the first call. Callers
    MUST guarantee the partition value is unused before calling this; see
    `check_ingest_run_available`, which `append_rows` calls for that reason.
    The replace-on-write behavior exists only to make a retried write of the
    *same* partition value, before anything else observed it, safe to retry.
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

    Unlike `_write_partition` (which replaces a whole partition directory),
    this is for append-only logs: usage events must accumulate across every
    write under the same partition key, so exporting train and then test
    under the same run_id must not erase the first export's events. Each part
    file is staged under a name that does NOT end in `.parquet` (so a reader
    globbing `*.parquet` can never pick up a half-written file even though
    duckdb's `*` also matches dot-prefixed names) and moved into place with
    `os.replace`, so a crash cannot leave a half-written part visible.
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
    # The staging name must NOT end in `.parquet`: duckdb's glob `*` matches
    # dot-prefixed names too, so a name like `.tmp-part-N.parquet` would still
    # be picked up by a `*.parquet` read glob if a reader raced this write.
    tmp = final / f"part-{next_index}.parquet.tmp"
    pq.write_table(pa.table(columns, schema=schema), tmp)
    os.replace(tmp, final / f"part-{next_index}.parquet")
    return len(records)


def check_ingest_run_available(root, ingest_run):
    """Refuse an `ingest_run` id that was already used.

    `_write_partition` replaces whatever directory already sits at the
    target partition path. Because `existing_row_keys` already dedups
    previously-stored rows out of the records passed to a second call, that
    replace would keep only the newly-added rows and silently delete every
    row the first call under this id wrote. The default id
    (`_default_ingest_run`) is random per run and effectively never
    collides; this only fires on an explicit `--ingest-run` reuse, which
    must be a loud error rather than a silent partial data loss.
    """
    root = Path(root)
    partition_dir = root / "rows" / f"ingest_run={ingest_run}"
    if partition_dir.is_dir():
        raise IngestRunExistsError(
            f"ingest_run {ingest_run!r} already has a partition on disk at "
            f"{partition_dir}; reusing it would delete those rows and keep "
            "only the newly added ones. Choose a new --ingest-run id."
        )
    manifest_path = root / "manifest.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        known_runs = {
            entry.get("ingest_run") for entry in manifest.get("ingest_runs", [])
        }
        if ingest_run in known_runs:
            raise IngestRunExistsError(
                f"ingest_run {ingest_run!r} is already recorded in the "
                "manifest; reusing it would risk destroying that run's rows. "
                "Choose a new --ingest-run id."
            )


def append_rows(root, ingest_run, records):
    check_ingest_run_available(root, ingest_run)
    return _write_partition(
        root, "rows", "ingest_run", ingest_run, records, ROWS_SCHEMA
    )


def append_usage(root, run_id, records):
    return _append_partition(root, "usage", "run_id", run_id, records, USAGE_SCHEMA)


def _parquet_glob(root, table_dir):
    """Return a glob for a table, or None when it holds no partitions yet.

    Must use `*=*/*.parquet`, not `*/*.parquet`: duckdb's `*` matches
    dot-prefixed names, so the looser pattern would also match a leftover
    `.tmp-<value>/part-0.parquet` staging directory from an interrupted
    ingest (see `_write_partition`) -- pulling half-committed or truncated
    rows into every read. `*=*` only matches a real `key=value` partition
    directory, never a `.tmp-` one.
    """
    base = Path(root) / table_dir
    if not base.is_dir() or not any(base.glob("*=*/*.parquet")):
        return None
    return str(base / "*=*" / "*.parquet")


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

    for table_dir in ("rows", "usage"):
        base = Path(root) / table_dir
        if not base.is_dir():
            continue
        for tmp_dir in sorted(base.glob(".tmp-*")):
            problems.append(
                f"leftover staging directory {tmp_dir} from an interrupted "
                "write; readers ignore it, but it will never be cleaned up "
                "on its own -- remove it by hand once you've confirmed the "
                "corresponding ingest did not complete"
            )
        for tmp_file in sorted(base.glob("*/*.parquet.tmp")):
            problems.append(
                f"leftover staging file {tmp_file} from an interrupted write"
            )

    return problems
