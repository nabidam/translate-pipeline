import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from catalog.export import SaltMismatchError, export, main, select_rows
from catalog.freeze_eval import freeze, load_frozen
from catalog.freeze_eval import main as freeze_main
from catalog.split import split_key_of, split_of
from catalog.store import append_rows, init_catalog, read_manifest


def seed(
    root,
    count=400,
    tgt_lang="fa",
    domain="math",
    test_bp=500,
    val_bp=0,
    split_level="row",
):
    init_catalog(
        root,
        salt="salt-v1",
        test_bp=test_bp,
        val_bp=val_bp,
        split_level=split_level,
    )
    records = []
    for index in range(count):
        src_key = f"src-{index}"
        records.append(
            {
                "row_key": f"row-{index}-{tgt_lang}",
                "src_key": src_key,
                "doc_key": f"doc-{index}",
                "cluster_key": None,
                "src_lang": "en",
                "tgt_lang": tgt_lang,
                "src_text": f"source {index}",
                "tgt_text": f"target {index}",
                "domain": domain,
                "source_instance": "a",
                "source_id": f"{index}:0",
                "source_doc": str(index),
                "source_sha256": "",
                "created_at": "2026-08-02T12:00:00+00:00",
                "ingest_run": "run-1",
                "curation_note": "",
                "pipeline_version": "",
                "gate_reason": "approved",
            }
        )
    append_rows(root, "run-1", records)
    manifest = read_manifest(root)
    manifest["ingest_runs"].append({"ingest_run": "run-1", "new_rows": len(records)})
    from catalog.store import write_manifest

    write_manifest(root, manifest)
    return records


def test_select_rows_partitions_by_split(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    train = select_rows(root, "train")
    test = select_rows(root, "test")
    assert len(train) + len(test) == 400
    assert train and test


def test_select_rows_matches_split_function(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    for record in select_rows(root, "test"):
        assert split_of(split_key_of(record, "row"), "salt-v1") == "test"


def test_select_rows_filters_by_domain(tmp_path):
    root = tmp_path / "catalog"
    seed(root, domain="physics")
    assert select_rows(root, "train", domain="biology") == []
    assert select_rows(root, "train", domain="physics")


def test_select_rows_filters_by_target_language(tmp_path):
    root = tmp_path / "catalog"
    seed(root, tgt_lang="fa")
    assert select_rows(root, "train", tgt_lang="ar") == []
    assert select_rows(root, "train", tgt_lang="fa")


def test_export_writes_jsonl_and_manifest(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    out = tmp_path / "out"
    written = export(root, out, "train", run_id="ft-001")
    lines = (out / "train.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert written == len(lines)
    record = json.loads(lines[0])
    assert {"src_text", "tgt_text", "src_lang", "tgt_lang"} <= set(record)
    export_manifest = json.loads(
        (out / "export_manifest.json").read_text(encoding="utf-8")
    )
    assert export_manifest["run_id"] == "ft-001"
    assert export_manifest["salt"] == "salt-v1"
    assert export_manifest["rows"] == written


def test_export_records_usage_events(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    written = export(root, tmp_path / "out", "train", run_id="ft-001")
    assert (root / "usage" / "run_id=ft-001").is_dir()

    import duckdb

    pattern = str(root / "usage" / "*" / "*.parquet")
    count = duckdb.sql(f"SELECT count(*) FROM read_parquet('{pattern}')").fetchone()[0]
    assert count == written


def test_export_refuses_salt_mismatch(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    with pytest.raises(SaltMismatchError):
        export(root, tmp_path / "out", "train", run_id="ft-001", salt="different-salt")


def test_freeze_eval_snapshots_rows(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    count = freeze(root, name="eval_v1")
    assert count > 0
    assert len(load_frozen(root, "eval_v1")) == count


def test_frozen_eval_rows_are_excluded_from_exports(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    freeze(root, name="eval_v1")
    frozen = load_frozen(root, "eval_v1")
    exported = {r["row_key"] for r in select_rows(root, "train")} | {
        r["row_key"] for r in select_rows(root, "test")
    }
    assert frozen & exported == set()


def test_split_is_stable_when_catalog_grows(tmp_path):
    """The central property: adding rows never moves an existing row."""
    root = tmp_path / "catalog"
    seed(root, count=200)
    before = {r["row_key"]: "train" for r in select_rows(root, "train")}
    before.update({r["row_key"]: "test" for r in select_rows(root, "test")})

    extra = []
    for index in range(200, 400):
        src_key = f"src-late-{index}"
        extra.append(
            {
                "row_key": f"row-late-{index}",
                "src_key": src_key,
                "doc_key": f"doc-{index}",
                "cluster_key": None,
                "src_lang": "en",
                "tgt_lang": "fa",
                "src_text": f"late {index}",
                "tgt_text": f"late target {index}",
                "domain": "math",
                "source_instance": "b",
                "source_id": f"{index}:0",
                "source_doc": str(index),
                "source_sha256": "",
                "created_at": "2026-09-01T12:00:00+00:00",
                "ingest_run": "run-2",
                "curation_note": "",
                "pipeline_version": "",
                "gate_reason": "approved",
            }
        )
    append_rows(root, "run-2", extra)

    after = {r["row_key"]: "train" for r in select_rows(root, "train")}
    after.update({r["row_key"]: "test" for r in select_rows(root, "test")})

    for row_key, split in before.items():
        assert after[row_key] == split, (
            f"{row_key} moved from {split} to {after[row_key]}"
        )


def test_main_exports_train(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    out = tmp_path / "out"
    code = main(
        [
            "--catalog",
            str(root),
            "--out",
            str(out),
            "--split",
            "train",
            "--run-id",
            "ft-002",
        ]
    )
    assert code == 0
    assert (out / "train.jsonl").is_file()


def test_export_twice_under_same_run_id_keeps_both_usage_events(tmp_path):
    """Regression for Finding 1: exporting train then test under the same run_id
    must not destroy the first export's usage events — usage is append-only."""
    root = tmp_path / "catalog"
    seed(root)
    train_written = export(root, tmp_path / "out", "train", run_id="ft-001")
    test_written = export(root, tmp_path / "out", "test", run_id="ft-001")

    import duckdb

    pattern = str(root / "usage" / "*" / "*.parquet")
    total = duckdb.sql(f"SELECT count(*) FROM read_parquet('{pattern}')").fetchone()[0]
    assert total == train_written + test_written

    purposes = dict(
        duckdb.sql(
            f"SELECT purpose, count(*) FROM read_parquet('{pattern}') GROUP BY purpose"
        ).fetchall()
    )
    assert purposes.get("train") == train_written
    assert purposes.get("test") == test_written


def test_export_main_rejects_salt_mismatch_via_cli(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    out = tmp_path / "out"
    code = main(
        [
            "--catalog",
            str(root),
            "--out",
            str(out),
            "--split",
            "train",
            "--run-id",
            "ft-003",
            "--salt",
            "different-salt",
        ]
    )
    assert code == 1
    assert not (out / "train.jsonl").exists()


def test_export_main_nonexistent_catalog_returns_error_not_traceback(tmp_path):
    missing = tmp_path / "does-not-exist"
    out = tmp_path / "out"
    code = main(
        [
            "--catalog",
            str(missing),
            "--out",
            str(out),
            "--split",
            "train",
            "--run-id",
            "ft-004",
        ]
    )
    assert code == 1


def test_freeze_main_refuses_to_overwrite_existing_frozen_set(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    first = freeze_main(["--catalog", str(root), "--name", "eval_v1"])
    assert first == 0
    second = freeze_main(["--catalog", str(root), "--name", "eval_v1"])
    assert second == 1


def test_freeze_main_nonexistent_catalog_returns_error_not_traceback(tmp_path):
    missing = tmp_path / "does-not-exist"
    code = freeze_main(["--catalog", str(missing), "--name", "eval_v1"])
    assert code == 1


def test_document_level_keeps_chunks_of_one_document_together(tmp_path):
    root = tmp_path / "catalog"
    init_catalog(root, salt="salt-v1", test_bp=500, split_level="document")
    records = []
    for doc in range(50):
        for chunk in range(20):
            records.append(
                {
                    "row_key": f"row-{doc}-{chunk}",
                    "src_key": f"src-{doc}-{chunk}",
                    "doc_key": f"doc-{doc}",
                    "cluster_key": None,
                    "src_lang": "en",
                    "tgt_lang": "fa",
                    "src_text": f"text {doc} {chunk}",
                    "tgt_text": f"متن {doc} {chunk}",
                    "domain": "math",
                    "source_instance": "a",
                    "source_id": f"{doc}:{chunk}",
                    "source_doc": str(doc),
                    "source_sha256": "",
                    "created_at": "2026-08-03T12:00:00+00:00",
                    "ingest_run": "run-1",
                    "curation_note": "",
                    "pipeline_version": "",
                    "gate_reason": "approved",
                }
            )
    append_rows(root, "run-1", records)

    sides = {}
    for name in ("train", "test"):
        for record in select_rows(root, name):
            sides.setdefault(record["source_doc"], set()).add(name)
    assert all(len(v) == 1 for v in sides.values()), "a document straddled the split"


def test_validation_split_is_exported(tmp_path):
    root = tmp_path / "catalog"
    seed(root, count=400, test_bp=500, val_bp=1_000, split_level="row")
    val = select_rows(root, "validation")
    assert val
    total = len(select_rows(root, "train")) + len(select_rows(root, "test")) + len(val)
    assert total == 400


def test_export_refuses_split_level_mismatch(tmp_path):
    from catalog.store import SplitSettingsMismatchError

    root = tmp_path / "catalog"
    seed(root, split_level="row")
    with pytest.raises(SplitSettingsMismatchError):
        select_rows(root, "train", split_level="document")


def test_main_exports_validation(tmp_path):
    root = tmp_path / "catalog"
    seed(root, count=400, test_bp=500, val_bp=1_000, split_level="row")
    out = tmp_path / "out"
    code = main(
        [
            "--catalog",
            str(root),
            "--out",
            str(out),
            "--split",
            "validation",
            "--run-id",
            "ft-003",
        ]
    )
    assert code == 0
    assert (out / "validation.jsonl").is_file()
