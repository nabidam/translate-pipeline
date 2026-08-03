import csv
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from catalog.identity import row_key_of, src_key_of
from catalog.ingest import (
    InstanceSpec,
    _default_ingest_run,
    ingest,
    main,
    parse_instance,
)
from catalog.store import (
    CatalogError,
    IngestRunExistsError,
    existing_row_keys,
    init_catalog,
    read_manifest,
    read_rows,
    write_manifest,
)


def write_csv(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=["id", "en", "fa", "domain"])
        writer.writeheader()
        writer.writerows(rows)


def instance(tmp_path, name, rows, src_lang="en", tgt_lang="fa"):
    directory = tmp_path / name
    write_csv(directory / "final_translations.csv", rows)
    return InstanceSpec(name=name, path=directory, src_lang=src_lang, tgt_lang=tgt_lang)


def test_parse_instance_defaults_to_en_fa():
    spec = parse_instance("physics=/srv/qp-physics")
    assert spec.name == "physics"
    assert spec.path == Path("/srv/qp-physics")
    assert spec.src_lang == "en"
    assert spec.tgt_lang == "fa"


def test_parse_instance_accepts_language_pair():
    spec = parse_instance("arabic=/srv/qp-ar:en:ar")
    assert spec.src_lang == "en"
    assert spec.tgt_lang == "ar"


def test_ingest_writes_new_rows(tmp_path):
    root = tmp_path / "catalog"
    init_catalog(root, salt="s", test_bp=500)
    spec = instance(
        tmp_path, "a", [{"id": "1:0", "en": "hello", "fa": "سلام", "domain": "math"}]
    )
    stats = ingest(root, [spec], "run-1")
    assert stats["a"].new == 1
    assert read_rows(root).num_rows == 1


def test_ingest_deduplicates_across_instances(tmp_path):
    """Same source chunk from two instances collapses to one row."""
    root = tmp_path / "catalog"
    init_catalog(root, salt="s", test_bp=500)
    row = {"id": "1:0", "en": "shared text", "fa": "متن", "domain": "math"}
    first = instance(tmp_path, "a", [row])
    second = instance(tmp_path, "b", [dict(row, id="9:9")])
    stats = ingest(root, [first, second], "run-1")
    assert stats["a"].new == 1
    assert stats["b"].dup_in_run == 1
    assert read_rows(root).num_rows == 1


def test_ingest_is_idempotent(tmp_path):
    root = tmp_path / "catalog"
    init_catalog(root, salt="s", test_bp=500)
    spec = instance(
        tmp_path, "a", [{"id": "1:0", "en": "hello", "fa": "سلام", "domain": "math"}]
    )
    ingest(root, [spec], "run-1")
    stats = ingest(root, [spec], "run-2")
    assert stats["a"].new == 0
    assert stats["a"].dup_existing == 1
    assert read_rows(root).num_rows == 1


def test_ingest_keeps_language_pairs_as_distinct_rows(tmp_path):
    """Same source, two target languages -> two rows sharing a src_key."""
    root = tmp_path / "catalog"
    init_catalog(root, salt="s", test_bp=500)
    text = "shared source"
    fa = instance(
        tmp_path, "fa-inst", [{"id": "1:0", "en": text, "fa": "متن", "domain": "math"}]
    )
    ar = instance(
        tmp_path,
        "ar-inst",
        [{"id": "1:0", "en": text, "fa": "نص", "domain": "math"}],
        tgt_lang="ar",
    )
    ingest(root, [fa, ar], "run-1")
    table = read_rows(root).to_pylist()
    assert len(table) == 2
    assert {r["tgt_lang"] for r in table} == {"fa", "ar"}
    assert len({r["src_key"] for r in table}) == 1


def test_ingest_drops_malformed_rows(tmp_path):
    root = tmp_path / "catalog"
    init_catalog(root, salt="s", test_bp=500)
    spec = instance(
        tmp_path,
        "a",
        [
            {"id": "1:0", "en": "", "fa": "سلام", "domain": "math"},
            {"id": "1:1", "en": "hello", "fa": "", "domain": "math"},
            {"id": "1:2", "en": "good", "fa": "خوب", "domain": "math"},
        ],
    )
    stats = ingest(root, [spec], "run-1")
    assert stats["a"].malformed == 2
    assert stats["a"].new == 1


def test_ingest_records_run_in_manifest(tmp_path):
    root = tmp_path / "catalog"
    init_catalog(root, salt="s", test_bp=500)
    spec = instance(
        tmp_path, "a", [{"id": "1:0", "en": "hello", "fa": "سلام", "domain": "math"}]
    )
    ingest(root, [spec], "run-1")
    runs = read_manifest(root)["ingest_runs"]
    assert len(runs) == 1
    assert runs[0]["ingest_run"] == "run-1"
    assert runs[0]["new_rows"] == 1


def test_ingest_row_keys_match_identity_functions(tmp_path):
    root = tmp_path / "catalog"
    init_catalog(root, salt="s", test_bp=500)
    spec = instance(
        tmp_path, "a", [{"id": "1:0", "en": "hello", "fa": "سلام", "domain": "math"}]
    )
    ingest(root, [spec], "run-1")
    expected_src = src_key_of("hello")
    assert existing_row_keys(root) == {row_key_of(expected_src, "en", "fa")}


def test_ingest_stamps_provenance(tmp_path):
    root = tmp_path / "catalog"
    init_catalog(root, salt="s", test_bp=500)
    spec = instance(
        tmp_path, "a", [{"id": "1:0", "en": "hello", "fa": "سلام", "domain": "math"}]
    )
    ingest(root, [spec], "run-1")
    record = read_rows(root).to_pylist()[0]
    assert record["source_instance"] == "a"
    assert record["source_id"] == "1:0"
    assert record["ingest_run"] == "run-1"
    assert record["created_at"]


def test_main_initialises_and_ingests(tmp_path):
    root = tmp_path / "catalog"
    directory = tmp_path / "a"
    write_csv(
        directory / "final_translations.csv",
        [{"id": "1:0", "en": "hello", "fa": "سلام", "domain": "math"}],
    )
    code = main(
        [
            "--catalog",
            str(root),
            "--instance",
            f"a={directory}",
            "--init",
            "--salt",
            "salt-v1",
        ]
    )
    assert code == 0
    assert read_rows(root).num_rows == 1


def test_main_init_accepts_split_level_and_val_bp(tmp_path):
    """`--init` must be able to create a row-level catalog with a validation
    band directly -- routing through `catalog.migrate` right after `--init`
    would be the only way to reach split_level="row" or val_bp>0 otherwise."""
    root = tmp_path / "catalog"
    directory = tmp_path / "a"
    write_csv(
        directory / "final_translations.csv",
        [{"id": "1:0", "en": "hello", "fa": "سلام", "domain": "math"}],
    )
    code = main(
        [
            "--catalog",
            str(root),
            "--instance",
            f"a={directory}",
            "--init",
            "--salt",
            "salt-v1",
            "--split-level",
            "row",
            "--val-bp",
            "250",
        ]
    )
    assert code == 0
    manifest = read_manifest(root)
    assert manifest["split_level"] == "row"
    assert manifest["val_bp"] == 250


def test_main_init_defaults_split_level_and_val_bp(tmp_path):
    root = tmp_path / "catalog"
    directory = tmp_path / "a"
    write_csv(
        directory / "final_translations.csv",
        [{"id": "1:0", "en": "hello", "fa": "سلام", "domain": "math"}],
    )
    code = main(
        [
            "--catalog",
            str(root),
            "--instance",
            f"a={directory}",
            "--init",
            "--salt",
            "salt-v1",
        ]
    )
    assert code == 0
    manifest = read_manifest(root)
    assert manifest["split_level"] == "document"
    assert manifest["val_bp"] == 0


def test_main_rejects_invalid_split_level(tmp_path):
    root = tmp_path / "catalog"
    directory = tmp_path / "a"
    write_csv(
        directory / "final_translations.csv",
        [{"id": "1:0", "en": "hello", "fa": "سلام", "domain": "math"}],
    )
    with pytest.raises(SystemExit):
        main(
            [
                "--catalog",
                str(root),
                "--instance",
                f"a={directory}",
                "--init",
                "--salt",
                "salt-v1",
                "--split-level",
                "not-a-level",
            ]
        )


def test_default_ingest_run_is_collision_resistant():
    """Two default ids minted back-to-back (same second) must not collide.

    A same-second collision would make `append_rows` overwrite the earlier
    run's partition, silently losing its rows.
    """
    first = _default_ingest_run()
    second = _default_ingest_run()
    assert first != second
    assert all(ch.isalnum() or ch in "-_" for ch in first)
    assert all(ch.isalnum() or ch in "-_" for ch in second)


def test_ingest_rejects_reused_ingest_run(tmp_path):
    """Finding 2: an explicit --ingest-run reuse must fail loudly, not
    silently delete the prior run's rows."""
    root = tmp_path / "catalog"
    init_catalog(root, salt="s", test_bp=500)
    spec = instance(
        tmp_path, "a", [{"id": "1:0", "en": "hello", "fa": "سلام", "domain": "math"}]
    )
    ingest(root, [spec], "run-1")

    other = instance(
        tmp_path,
        "b",
        [{"id": "2:0", "en": "second", "fa": "دوم", "domain": "math"}],
    )
    with pytest.raises(IngestRunExistsError):
        ingest(root, [other], "run-1")

    assert read_rows(root).num_rows == 1


def test_main_init_on_existing_catalog_fails_and_preserves_rows(tmp_path):
    """Finding 1: `--init` on an existing catalog must not regenerate the
    salt or wipe the ingest history -- reachable by copy-pasting the
    operator guide's "Creating a catalog" block a second time."""
    root = tmp_path / "catalog"
    directory = tmp_path / "a"
    write_csv(
        directory / "final_translations.csv",
        [{"id": "1:0", "en": "hello", "fa": "سلام", "domain": "math"}],
    )
    code = main(
        [
            "--catalog",
            str(root),
            "--instance",
            f"a={directory}",
            "--init",
            "--salt",
            "salt-one",
        ]
    )
    assert code == 0
    original_manifest = read_manifest(root)

    code = main(
        [
            "--catalog",
            str(root),
            "--instance",
            f"a={directory}",
            "--init",
            "--salt",
            "salt-two",
        ]
    )
    assert code != 0
    after = read_manifest(root)
    assert after["salt"] == original_manifest["salt"] == "salt-one"
    assert after["ingest_runs"] == original_manifest["ingest_runs"]
    assert read_rows(root).num_rows == 1


def test_ingest_refuses_pre_split_manifest_and_leaves_rows_untouched(tmp_path):
    """Finding 2: `existing_row_keys` only projects `row_key`, so it survives
    a pre-branch manifest that has no `doc_key` column. Ingesting into it
    would complete with rc=0 and then brick every later read with a duckdb
    schema-mismatch error. Refuse before any write instead."""
    root = tmp_path / "catalog"
    init_catalog(root, salt="s", test_bp=500)
    manifest = read_manifest(root)
    del manifest["split_level"]
    write_manifest(root, manifest)

    spec = instance(
        tmp_path, "a", [{"id": "1:0", "en": "hello", "fa": "سلام", "domain": "math"}]
    )
    with pytest.raises(CatalogError):
        ingest(root, [spec], "run-1")

    assert read_rows(root).num_rows == 0
    assert read_manifest(root)["ingest_runs"] == []


def test_main_init_with_invalid_bands_reports_error_not_traceback(tmp_path):
    """Finding 3: `init_catalog` raises bare ValueError for invalid bands;
    `main` must catch it like `catalog.migrate` does, not let it propagate
    as an uncaught traceback."""
    root = tmp_path / "catalog"
    directory = tmp_path / "a"
    write_csv(
        directory / "final_translations.csv",
        [{"id": "1:0", "en": "hello", "fa": "سلام", "domain": "math"}],
    )
    code = main(
        [
            "--catalog",
            str(root),
            "--instance",
            f"a={directory}",
            "--init",
            "--salt",
            "salt-v1",
            "--test-bp",
            "9999",
            "--val-bp",
            "9999",
        ]
    )
    assert code != 0
    assert not (root / "manifest.json").is_file()


def test_main_rejects_split_flags_without_init(tmp_path):
    """Finding 4: --split-level/--test-bp/--val-bp only take effect at
    --init time; supplying them without --init must fail loudly rather than
    silently proceeding against the catalog's existing manifest."""
    root = tmp_path / "catalog"
    init_catalog(root, salt="s", test_bp=500, split_level="document")
    directory = tmp_path / "a"
    write_csv(
        directory / "final_translations.csv",
        [{"id": "1:0", "en": "hello", "fa": "سلام", "domain": "math"}],
    )
    original_manifest = read_manifest(root)

    code = main(
        [
            "--catalog",
            str(root),
            "--instance",
            f"a={directory}",
            "--split-level",
            "row",
            "--test-bp",
            "9999",
            "--val-bp",
            "9999",
        ]
    )

    assert code != 0
    assert read_manifest(root) == original_manifest
    assert read_rows(root).num_rows == 0


def test_main_rejects_unknown_language(tmp_path):
    root = tmp_path / "catalog"
    init_catalog(root, salt="s", test_bp=500)
    directory = tmp_path / "a"
    write_csv(
        directory / "final_translations.csv",
        [{"id": "1:0", "en": "hello", "fa": "سلام", "domain": "math"}],
    )
    code = main(["--catalog", str(root), "--instance", f"a={directory}:en:klingon"])
    assert code != 0


def test_ingest_populates_doc_key_from_sha_column(tmp_path):
    """Same PDF from two instances resolves to one document."""
    root = tmp_path / "catalog"
    init_catalog(root, salt="s", test_bp=500)
    header = ["id", "en", "fa", "domain", "source_sha256"]
    for name, doc_id in (("a", "1"), ("b", "77")):
        directory = tmp_path / name
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / "final_translations.csv").open(
            "w", newline="", encoding="utf-8-sig"
        ) as handle:
            writer = csv.DictWriter(handle, fieldnames=header)
            writer.writeheader()
            writer.writerow(
                {
                    "id": f"{doc_id}:0",
                    "en": f"text from {name}",
                    "fa": "متن",
                    "domain": "math",
                    "source_sha256": "SHA-SAME",
                }
            )
    specs = [
        InstanceSpec(name="a", path=tmp_path / "a"),
        InstanceSpec(name="b", path=tmp_path / "b"),
    ]
    ingest(root, specs, "run-1")
    rows = read_rows(root).to_pylist()
    assert len(rows) == 2
    assert len({r["doc_key"] for r in rows}) == 1
    assert all(r["source_sha256"] == "SHA-SAME" for r in rows)


def test_ingest_without_sha_column_falls_back_to_instance_scope(tmp_path):
    root = tmp_path / "catalog"
    init_catalog(root, salt="s", test_bp=500)
    spec = instance(
        tmp_path, "a", [{"id": "5:0", "en": "hello", "fa": "سلام", "domain": "math"}]
    )
    ingest(root, [spec], "run-1")
    record = read_rows(root).to_pylist()[0]
    assert record["source_sha256"] == ""
    assert record["doc_key"]
    assert record["doc_key"] != record["src_key"]


def test_ingest_groups_chunks_of_one_document(tmp_path):
    root = tmp_path / "catalog"
    init_catalog(root, salt="s", test_bp=500)
    rows = [
        {"id": "5:0", "en": "chunk zero", "fa": "صفر", "domain": "math"},
        {"id": "5:1", "en": "chunk one", "fa": "یک", "domain": "math"},
        {"id": "6:0", "en": "other doc", "fa": "دیگر", "domain": "math"},
    ]
    ingest(root, [instance(tmp_path, "a", rows)], "run-1")
    records = read_rows(root).to_pylist()
    by_doc = {}
    for record in records:
        by_doc.setdefault(record["source_doc"], set()).add(record["doc_key"])
    assert by_doc["5"] == by_doc["5"] and len(by_doc["5"]) == 1
    assert by_doc["5"] != by_doc["6"]


def test_export_translations_header_includes_source_sha256():
    """The pipeline exporter must emit the column ingest reads for doc identity."""
    import export_translations

    source = Path(export_translations.__file__).read_text(encoding="utf-8")
    assert '"source_sha256"' in source
    assert '["id", "en", "fa", "domain", "source_sha256"]' in source


def test_translation_postprocess_raw_fields_matches_exporter_header():
    """The daemon-side appender must accept the header the exporter writes.

    export_translations.py and translation_postprocess.py both append to the
    same live final_translations.csv. If their headers diverge, the daemon's
    hard header-mismatch check bricks the pipeline on the next commit.
    """
    import translation_postprocess

    assert translation_postprocess.RAW_FIELDS == [
        "id",
        "en",
        "fa",
        "domain",
        "source_sha256",
    ]
