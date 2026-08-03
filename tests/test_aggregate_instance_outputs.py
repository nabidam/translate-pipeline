import csv
import json
import os
from pathlib import Path
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts.aggregate_instance_outputs import (
    Instance,
    aggregate_csvs,
    main,
    sample_tsv_rows,
    validate_instances,
)


def write_csv(path: Path, header: list[str], rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as output:
        writer = csv.DictWriter(output, fieldnames=header)
        writer.writeheader()
        writer.writerows(rows)


def test_aggregate_csvs_preserves_rows_and_adds_source_instance(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    header = ["id", "en", "fa", "domain"]
    write_csv(
        first / "final_translations.csv",
        header,
        [{"id": "1:0", "en": "a", "fa": "الف", "domain": "math"}],
    )
    write_csv(
        second / "final_translations.csv",
        header,
        [{"id": "1:0", "en": "b", "fa": "ب", "domain": "bio"}],
    )

    output = tmp_path / "aggregate" / "final_translations_aggregated.csv"
    count, columns = aggregate_csvs(
        [Instance("math-worker", first), Instance("bio-worker", second)],
        "final_translations.csv",
        output,
    )

    with output.open(newline="", encoding="utf-8-sig") as source:
        rows = list(csv.DictReader(source))
    assert count == 2
    assert columns == ["source_instance", *header]
    assert [(row["source_instance"], row["id"]) for row in rows] == [
        ("math-worker", "1:0"),
        ("bio-worker", "1:0"),
    ]


def test_aggregate_csvs_ignores_non_required_columns(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    required = ["id", "en", "fa", "domain"]
    write_csv(
        first / "final_translations.csv",
        required,
        [{"id": "1:0", "en": "one", "fa": "یک", "domain": "math"}],
    )
    write_csv(
        second / "final_translations.csv",
        [*required, "math_parse_status", "math_span_count", "math_match_status"],
        [
            {
                "id": "2:0",
                "en": "two",
                "fa": "دو",
                "domain": "physics",
                "math_parse_status": "valid",
                "math_span_count": "1",
                "math_match_status": "match",
            }
        ],
    )
    output = tmp_path / "final_translations_aggregated.csv"

    aggregate_csvs(
        [Instance("one", first), Instance("two", second)],
        "final_translations.csv",
        output,
    )

    with output.open(newline="", encoding="utf-8-sig") as source:
        reader = csv.DictReader(source)
        rows = list(reader)
    assert reader.fieldnames == ["source_instance", *required]
    assert rows[1] == {
        "source_instance": "two",
        "id": "2:0",
        "en": "two",
        "fa": "دو",
        "domain": "physics",
    }


def test_aggregate_csvs_passes_through_source_sha256_when_all_instances_have_it(
    tmp_path,
):
    first = tmp_path / "first"
    second = tmp_path / "second"
    header = ["id", "en", "fa", "domain", "source_sha256"]
    write_csv(
        first / "final_translations.csv",
        header,
        [
            {
                "id": "12:0",
                "en": "a",
                "fa": "الف",
                "domain": "math",
                "source_sha256": "aaa",
            }
        ],
    )
    write_csv(
        second / "final_translations.csv",
        header,
        [{"id": "12:0", "en": "b", "fa": "ب", "domain": "bio", "source_sha256": "bbb"}],
    )
    output = tmp_path / "aggregate" / "final_translations_aggregated.csv"

    count, columns = aggregate_csvs(
        [Instance("math-worker", first), Instance("bio-worker", second)],
        "final_translations.csv",
        output,
    )

    with output.open(newline="", encoding="utf-8-sig") as source:
        rows = list(csv.DictReader(source))
    assert count == 2
    assert columns == ["source_instance", *header]
    # Two different instances' bare id "12" must not collapse to the same
    # doc_key downstream: distinct source_sha256 values are what keeps them
    # apart at the catalog's document-identity layer.
    assert [row["source_sha256"] for row in rows] == ["aaa", "bbb"]


def test_aggregate_csvs_backfills_source_sha256_per_row_when_some_instances_lack_it(
    tmp_path,
):
    """A legacy instance without source_sha256 must not degrade its
    sha-carrying sibling's rows to tier-2 identity too: the column is
    included because SOME instance has it, and only the legacy instance's
    own rows fall back to "" -- exactly the per-row "no hash" signal
    catalog.ingest already reads as `(row.get("source_sha256") or "")`."""
    first = tmp_path / "first"
    second = tmp_path / "second"
    with_sha = ["id", "en", "fa", "domain", "source_sha256"]
    without_sha = ["id", "en", "fa", "domain"]
    write_csv(
        first / "final_translations.csv",
        with_sha,
        [
            {
                "id": "1:0",
                "en": "a",
                "fa": "الف",
                "domain": "math",
                "source_sha256": "aaa",
            }
        ],
    )
    write_csv(
        second / "final_translations.csv",
        without_sha,
        [{"id": "2:0", "en": "b", "fa": "ب", "domain": "bio"}],
    )
    output = tmp_path / "aggregate" / "final_translations_aggregated.csv"

    count, columns = aggregate_csvs(
        [Instance("math-worker", first), Instance("bio-worker", second)],
        "final_translations.csv",
        output,
    )

    with output.open(newline="", encoding="utf-8-sig") as source:
        rows = list(csv.DictReader(source))
    assert count == 2
    assert columns == ["source_instance", "id", "en", "fa", "domain", "source_sha256"]
    by_instance = {row["source_instance"]: row["source_sha256"] for row in rows}
    assert by_instance == {"math-worker": "aaa", "bio-worker": ""}


def test_aggregate_csvs_omits_source_sha256_when_no_instance_has_it(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    header = ["id", "en", "fa", "domain"]
    write_csv(
        first / "final_translations.csv",
        header,
        [{"id": "1:0", "en": "a", "fa": "الف", "domain": "math"}],
    )
    write_csv(
        second / "final_translations.csv",
        header,
        [{"id": "2:0", "en": "b", "fa": "ب", "domain": "bio"}],
    )
    output = tmp_path / "aggregate" / "final_translations_aggregated.csv"

    count, columns = aggregate_csvs(
        [Instance("math-worker", first), Instance("bio-worker", second)],
        "final_translations.csv",
        output,
    )

    with output.open(newline="", encoding="utf-8-sig") as source:
        rows = list(csv.DictReader(source))
    assert count == 2
    assert columns == ["source_instance", "id", "en", "fa", "domain"]
    assert "source_sha256" not in rows[0]


def test_aggregate_csvs_rejects_missing_required_columns_without_replacing_output(
    tmp_path,
):
    instance = tmp_path / "instance"
    write_csv(instance / "final_translations.csv", ["id", "en"], [])
    output = tmp_path / "final_translations_aggregated.csv"
    output.write_text("previous output", encoding="utf-8")

    with pytest.raises(ValueError, match="missing required column"):
        aggregate_csvs([Instance("one", instance)], "final_translations.csv", output)

    assert output.read_text(encoding="utf-8") == "previous output"


def test_validate_instances_rejects_reused_instance_names(tmp_path):
    with pytest.raises(ValueError, match="duplicate instance"):
        validate_instances([Instance("same", tmp_path), Instance("same", tmp_path)])


def test_sample_tsv_rows_uses_stable_line_based_ids_and_is_seeded(tmp_path):
    source = tmp_path / "translations.tsv"
    source.write_text("one\tیک\ntwo\tدو\nthree\tسه\nfour\tچهار\n", encoding="utf-8")

    first = sample_tsv_rows(source, count=2, seed=42, id_prefix="external")
    second = sample_tsv_rows(source, count=2, seed=42, id_prefix="external")

    assert first == second
    assert all(row.identifier == f"external:{row.line_number}" for row in first)
    assert all(len(row.pair_sha256) == 64 for row in first)


def test_main_adds_sampled_tsv_rows_only_to_clean_aggregate_and_writes_manifest(
    tmp_path,
):
    instance = tmp_path / "pipeline"
    header = ["id", "en", "fa", "domain"]
    row = {"id": "1:0", "en": "pipeline", "fa": "خط لوله", "domain": "physics"}
    write_csv(instance / "final_translations.csv", header, [row])
    write_csv(instance / "preprocessed_translations.csv", header, [row])
    tsv_path = tmp_path / "translations.tsv"
    tsv_path.write_text("one\tیک\ntwo\tدو\nthree\tسه\n", encoding="utf-8")
    output_dir = tmp_path / "aggregate"

    result = main(
        [
            "--instance",
            f"pipeline={instance}",
            "--output-dir",
            str(output_dir),
            "--tsv-sample-path",
            str(tsv_path),
            "--tsv-sample-rows",
            "2",
            "--tsv-sample-seed",
            "9",
            "--tsv-id-prefix",
            "external",
            "--log-file",
            str(tmp_path / "aggregate.log"),
        ]
    )

    assert result == 0
    with (output_dir / "final_translations_aggregated.csv").open(
        newline="", encoding="utf-8-sig"
    ) as source:
        raw_rows = list(csv.DictReader(source))
    with (output_dir / "preprocessed_translations_aggregated.csv").open(
        newline="", encoding="utf-8-sig"
    ) as source:
        clean_rows = list(csv.DictReader(source))
    manifest = json.loads(
        (output_dir / "tsv_sample_ids.json").read_text(encoding="utf-8")
    )

    assert len(raw_rows) == 1
    assert len(clean_rows) == 3
    added_rows = clean_rows[1:]
    assert {row["source_instance"] for row in added_rows} == {"shenasa"}
    assert {row["domain"] for row in added_rows} == {"shenasa"}
    assert manifest["ids"] == [row["id"] for row in added_rows]
    assert [entry["line_number"] for entry in manifest["rows"]] == [
        int(row["id"].split(":")[1]) for row in added_rows
    ]
