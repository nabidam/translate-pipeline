import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from catalog.migrate import impact_of, main, migrate
from catalog.store import append_rows, init_catalog, read_manifest


def seed(root, count=400):
    init_catalog(root, salt="salt-v1", test_bp=500, split_level="row")
    records = []
    for i in range(count):
        records.append(
            {
                "row_key": f"row-{i}",
                "src_key": f"src-{i}",
                "doc_key": f"doc-{i // 20}",
                "cluster_key": None,
                "src_lang": "en",
                "tgt_lang": "fa",
                "src_text": f"text {i}",
                "tgt_text": f"متن {i}",
                "domain": "math",
                "source_instance": "a",
                "source_id": f"{i}:0",
                "source_doc": str(i // 20),
                "source_sha256": "",
                "created_at": "2026-08-03T12:00:00+00:00",
                "ingest_run": "run-1",
                "curation_note": "",
                "pipeline_version": "",
                "gate_reason": "approved",
            }
        )
    append_rows(root, "run-1", records)


def test_impact_reports_movement_without_changing_anything(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    report = impact_of(root, split_level="document")
    assert report["total"] == 400
    assert report["moved"] > 0
    assert read_manifest(root)["split_level"] == "row"


def test_impact_of_identical_settings_moves_nothing(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    assert impact_of(root, split_level="row")["moved"] == 0


def test_migrate_without_confirm_changes_nothing(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    migrate(root, split_level="document", confirm=False)
    assert read_manifest(root)["split_level"] == "row"


def test_migrate_with_confirm_updates_manifest(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    migrate(root, split_level="document", val_bp=250, confirm=True)
    manifest = read_manifest(root)
    assert manifest["split_level"] == "document"
    assert manifest["val_bp"] == 250


def test_migrate_rejects_unknown_split_level(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    with pytest.raises(ValueError):
        migrate(root, split_level="paragraph", confirm=True)


def test_migrate_rejects_bands_over_buckets(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    with pytest.raises(ValueError):
        migrate(root, test_bp=9_000, val_bp=2_000, confirm=True)


def test_main_dry_run_returns_zero_and_preserves_manifest(tmp_path):
    root = tmp_path / "catalog"
    seed(root)
    assert main(["--catalog", str(root), "--split-level", "document"]) == 0
    assert read_manifest(root)["split_level"] == "row"


def test_main_missing_catalog_returns_error_not_traceback(tmp_path):
    assert main(["--catalog", str(tmp_path / "nope"), "--split-level", "row"]) != 0
