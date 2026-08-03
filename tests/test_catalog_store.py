import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pyarrow as pa
import pyarrow.parquet as pq

from catalog.identity import NORMALIZER_VERSION
from catalog.store import (
    CatalogExistsError,
    CatalogLockedError,
    IngestRunExistsError,
    NormalizerVersionError,
    ROWS_SCHEMA,
    append_rows,
    append_usage,
    catalog_lock,
    check_normalizer_version,
    existing_row_keys,
    init_catalog,
    read_manifest,
    read_rows,
    verify,
)


def make_row(row_key, src_key=None, tgt_lang="fa", doc_key=None):
    src = src_key or f"src-{row_key}"
    return {
        "row_key": row_key,
        "src_key": src,
        "doc_key": doc_key or f"doc-{row_key}",
        "cluster_key": None,
        "src_lang": "en",
        "tgt_lang": tgt_lang,
        "src_text": "hello",
        "tgt_text": "سلام",
        "domain": "math",
        "source_instance": "inst-a",
        "source_id": "1:0",
        "source_doc": "book.pdf",
        "source_sha256": "abc",
        "created_at": "2026-08-02T12:00:00+00:00",
        "ingest_run": "run-1",
        "curation_note": "pipeline export",
        "pipeline_version": "deadbeef",
        "gate_reason": "approved",
    }


def test_init_creates_layout_and_manifest(tmp_path):
    manifest = init_catalog(tmp_path, salt="salt-v1", test_bp=500)
    assert (tmp_path / "rows").is_dir()
    assert (tmp_path / "usage").is_dir()
    assert (tmp_path / "manifest.json").is_file()
    assert manifest["salt"] == "salt-v1"
    assert manifest["test_bp"] == 500
    assert manifest["normalizer_version"] == NORMALIZER_VERSION
    assert manifest["ingest_runs"] == []


def test_read_manifest_roundtrips(tmp_path):
    init_catalog(tmp_path, salt="salt-v1", test_bp=500)
    assert read_manifest(tmp_path)["salt"] == "salt-v1"


def test_check_normalizer_version_accepts_match(tmp_path):
    init_catalog(tmp_path, salt="s", test_bp=500)
    check_normalizer_version(read_manifest(tmp_path))  # must not raise


def test_check_normalizer_version_rejects_mismatch(tmp_path):
    init_catalog(tmp_path, salt="s", test_bp=500)
    manifest = read_manifest(tmp_path)
    manifest["normalizer_version"] = NORMALIZER_VERSION + 1
    with pytest.raises(NormalizerVersionError):
        check_normalizer_version(manifest)


def test_append_rows_writes_partition(tmp_path):
    init_catalog(tmp_path, salt="s", test_bp=500)
    written = append_rows(tmp_path, "run-1", [make_row("k1"), make_row("k2")])
    assert written == 2
    assert (tmp_path / "rows" / "ingest_run=run-1").is_dir()
    assert read_rows(tmp_path).num_rows == 2


def test_append_rows_leaves_no_tmp_dir(tmp_path):
    init_catalog(tmp_path, salt="s", test_bp=500)
    append_rows(tmp_path, "run-1", [make_row("k1")])
    assert not list((tmp_path / "rows").glob(".tmp-*"))


def test_append_rows_empty_is_noop(tmp_path):
    init_catalog(tmp_path, salt="s", test_bp=500)
    assert append_rows(tmp_path, "run-1", []) == 0
    assert read_rows(tmp_path).num_rows == 0


def test_existing_row_keys_reads_all_partitions(tmp_path):
    init_catalog(tmp_path, salt="s", test_bp=500)
    append_rows(tmp_path, "run-1", [make_row("k1")])
    append_rows(tmp_path, "run-2", [make_row("k2")])
    assert existing_row_keys(tmp_path) == {"k1", "k2"}


def test_existing_row_keys_empty_catalog(tmp_path):
    init_catalog(tmp_path, salt="s", test_bp=500)
    assert existing_row_keys(tmp_path) == set()


def test_append_usage_writes_events(tmp_path):
    init_catalog(tmp_path, salt="s", test_bp=500)
    append_rows(tmp_path, "run-1", [make_row("k1")])
    written = append_usage(
        tmp_path,
        "ft-001",
        [
            {
                "row_key": "k1",
                "run_id": "ft-001",
                "purpose": "train",
                "used_at": "2026-08-02T13:00:00+00:00",
                "model_tag": "base-v1",
            }
        ],
    )
    assert written == 1
    assert (tmp_path / "usage" / "run_id=ft-001").is_dir()


def test_append_usage_is_additive_across_calls(tmp_path):
    """Regression: append_usage must add a new part file, not replace the
    partition directory, so a second call under the same run_id keeps the
    events written by the first call."""
    init_catalog(tmp_path, salt="s", test_bp=500)
    append_rows(tmp_path, "run-1", [make_row("k1"), make_row("k2")])

    first = append_usage(
        tmp_path,
        "ft-001",
        [
            {
                "row_key": "k1",
                "run_id": "ft-001",
                "purpose": "train",
                "used_at": "2026-08-02T13:00:00+00:00",
                "model_tag": "base-v1",
            }
        ],
    )
    second = append_usage(
        tmp_path,
        "ft-001",
        [
            {
                "row_key": "k2",
                "run_id": "ft-001",
                "purpose": "test",
                "used_at": "2026-08-02T14:00:00+00:00",
                "model_tag": "base-v1",
            }
        ],
    )
    assert (first, second) == (1, 1)

    import duckdb

    pattern = str(tmp_path / "usage" / "*" / "*.parquet")
    rows = duckdb.sql(
        f"SELECT row_key, purpose FROM read_parquet('{pattern}') ORDER BY row_key"
    ).fetchall()
    assert rows == [("k1", "train"), ("k2", "test")]


def test_lock_blocks_second_holder(tmp_path):
    init_catalog(tmp_path, salt="s", test_bp=500)
    with catalog_lock(tmp_path):
        with pytest.raises(CatalogLockedError):
            with catalog_lock(tmp_path):
                pass


def test_lock_releases_on_exit(tmp_path):
    init_catalog(tmp_path, salt="s", test_bp=500)
    with catalog_lock(tmp_path):
        pass
    with catalog_lock(tmp_path):
        pass  # must not raise


def test_verify_reports_nothing_when_healthy(tmp_path):
    init_catalog(tmp_path, salt="s", test_bp=500)
    append_rows(tmp_path, "run-1", [make_row("k1")])
    manifest = read_manifest(tmp_path)
    manifest["ingest_runs"].append({"ingest_run": "run-1", "new_rows": 1})
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    assert verify(tmp_path) == []


def test_verify_detects_duplicate_row_key_across_partitions(tmp_path):
    init_catalog(tmp_path, salt="s", test_bp=500)
    append_rows(tmp_path, "run-1", [make_row("dup")])
    append_rows(tmp_path, "run-2", [make_row("dup")])
    problems = verify(tmp_path)
    assert any("duplicate row_key" in p for p in problems)


def test_init_catalog_refuses_when_manifest_already_exists(tmp_path):
    """Finding 1: re-running --init must not regenerate the salt in place.

    A fresh salt changes every row's train/test bucket
    (sha256(f"{salt}:{src_key}")[:8] % 10000), so re-initialising an existing
    catalog would silently reshuffle every split while leaving the old rows/
    partitions on disk and wiping the ingest history.
    """
    init_catalog(tmp_path, salt="original-salt", test_bp=500)
    append_rows(tmp_path, "run-1", [make_row("k1")])
    manifest = read_manifest(tmp_path)
    manifest["ingest_runs"].append({"ingest_run": "run-1", "new_rows": 1})
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(CatalogExistsError):
        init_catalog(tmp_path, salt="different-salt", test_bp=500)

    # Original salt and rows must survive the failed re-init untouched.
    after = read_manifest(tmp_path)
    assert after["salt"] == "original-salt"
    assert after["ingest_runs"][0]["ingest_run"] == "run-1"
    assert read_rows(tmp_path).num_rows == 1


def test_append_rows_rejects_reused_ingest_run_recorded_in_manifest(tmp_path):
    """Finding 2: reusing an ingest_run id must not destroy the prior partition.

    `existing_row_keys` already dedups previously-stored rows out of
    incoming records, so a second call under the same ingest_run would only
    contain the new rows -- and `_write_partition`'s replace would delete
    the originals rather than "overwrite" them.
    """
    init_catalog(tmp_path, salt="s", test_bp=500)
    append_rows(tmp_path, "run-1", [make_row(f"k{i}") for i in range(5)])
    manifest = read_manifest(tmp_path)
    manifest["ingest_runs"].append({"ingest_run": "run-1", "new_rows": 5})
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(IngestRunExistsError):
        append_rows(tmp_path, "run-1", [make_row("k-new")])

    assert read_rows(tmp_path).num_rows == 5


def test_append_rows_rejects_reused_ingest_run_on_disk_only(tmp_path):
    """Same as above, but the partition exists on disk with no manifest entry
    yet (e.g. an ingest that wrote rows but crashed before the manifest
    write) -- the disk check alone must still catch the reuse."""
    init_catalog(tmp_path, salt="s", test_bp=500)
    append_rows(tmp_path, "run-1", [make_row("k1")])

    with pytest.raises(IngestRunExistsError):
        append_rows(tmp_path, "run-1", [make_row("k2")])

    assert read_rows(tmp_path).num_rows == 1


def test_read_rows_ignores_leftover_tmp_staging_directory(tmp_path):
    """Finding 3a/3b: `_parquet_glob`'s `*/*.parquet` pattern let duckdb's `*`
    match dot-prefixed staging dirs from an interrupted ingest, so a leftover
    `.tmp-<run>/part-0.parquet` polluted every read."""
    init_catalog(tmp_path, salt="s", test_bp=500)
    append_rows(tmp_path, "run-1", [make_row("k1")])

    tmp_dir = tmp_path / "rows" / ".tmp-run-2"
    tmp_dir.mkdir()
    pq.write_table(
        pa.table(
            {name: [make_row("k2")[name]] for name in ROWS_SCHEMA.names},
            schema=ROWS_SCHEMA,
        ),
        tmp_dir / "part-0.parquet",
    )

    assert read_rows(tmp_path).num_rows == 1
    assert existing_row_keys(tmp_path) == {"k1"}


def test_verify_reports_leftover_tmp_staging_directory(tmp_path):
    """Finding 3c: an interrupted ingest must be visible to an operator."""
    init_catalog(tmp_path, salt="s", test_bp=500)
    append_rows(tmp_path, "run-1", [make_row("k1")])
    manifest = read_manifest(tmp_path)
    manifest["ingest_runs"].append({"ingest_run": "run-1", "new_rows": 1})
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    tmp_dir = tmp_path / "rows" / ".tmp-run-2"
    tmp_dir.mkdir()
    pq.write_table(
        pa.table(
            {name: [make_row("k2")[name]] for name in ROWS_SCHEMA.names},
            schema=ROWS_SCHEMA,
        ),
        tmp_dir / "part-0.parquet",
    )

    problems = verify(tmp_path)
    assert any(
        "leftover staging directory" in p and ".tmp-run-2" in p for p in problems
    )


def test_schema_has_doc_and_cluster_keys_not_split_key():
    assert "doc_key" in ROWS_SCHEMA.names
    assert "cluster_key" in ROWS_SCHEMA.names
    assert "split_key" not in ROWS_SCHEMA.names


def test_init_records_split_settings(tmp_path):
    manifest = init_catalog(
        tmp_path, salt="s", test_bp=500, val_bp=250, split_level="row"
    )
    assert manifest["val_bp"] == 250
    assert manifest["split_level"] == "row"


def test_init_defaults_to_document_level(tmp_path):
    manifest = init_catalog(tmp_path, salt="s", test_bp=500)
    assert manifest["split_level"] == "document"
    assert manifest["val_bp"] == 0


def test_init_rejects_unknown_split_level(tmp_path):
    with pytest.raises(ValueError):
        init_catalog(tmp_path, salt="s", test_bp=500, split_level="paragraph")


def test_init_rejects_bands_exceeding_buckets(tmp_path):
    with pytest.raises(ValueError):
        init_catalog(tmp_path, salt="s", test_bp=9_000, val_bp=2_000)


def test_check_split_settings_accepts_matching(tmp_path):
    from catalog.store import check_split_settings

    init_catalog(tmp_path, salt="s", test_bp=500, val_bp=100, split_level="row")
    check_split_settings(read_manifest(tmp_path), salt="s", split_level="row")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"salt": "other"},
        {"test_bp": 100},
        {"val_bp": 999},
        {"split_level": "document"},
    ],
)
def test_check_split_settings_rejects_each_mismatch(tmp_path, kwargs):
    from catalog.store import SplitSettingsMismatchError, check_split_settings

    init_catalog(tmp_path, salt="s", test_bp=500, val_bp=100, split_level="row")
    with pytest.raises(SplitSettingsMismatchError):
        check_split_settings(read_manifest(tmp_path), **kwargs)


def test_verify_detects_orphan_usage(tmp_path):
    init_catalog(tmp_path, salt="s", test_bp=500)
    append_usage(
        tmp_path,
        "ft-001",
        [
            {
                "row_key": "ghost",
                "run_id": "ft-001",
                "purpose": "train",
                "used_at": "2026-08-02T13:00:00+00:00",
                "model_tag": "base-v1",
            }
        ],
    )
    problems = verify(tmp_path)
    assert any("orphan usage" in p for p in problems)
