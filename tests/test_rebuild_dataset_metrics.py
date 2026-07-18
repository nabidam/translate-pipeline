import csv
import os
from pathlib import Path
import sys

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from models import Base, DatasetMetric
from preprocess_translations import OUTPUT_COLUMNS
from rebuild_dataset_metrics import RAW_COLUMNS, collect_metrics, replace_metrics


class _Database:
    def __init__(self):
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self.SessionLocal = sessionmaker(bind=self.engine)

    def get_session(self):
        return self.SessionLocal()


def _write_csv(path: Path, columns: tuple[str, ...] | list[str], rows: list[dict[str, str]]):
    with path.open("w", newline="", encoding="utf-8-sig") as output:
        writer = csv.DictWriter(output, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def test_collect_metrics_counts_current_artifacts_by_domain(tmp_path):
    raw_path = tmp_path / "raw.csv"
    clean_path = tmp_path / "clean.csv"
    _write_csv(
        raw_path,
        RAW_COLUMNS,
        [
            {"id": "1:0", "en": "one", "fa": "یک", "domain": "Physics"},
            {"id": "1:1", "en": "two", "fa": "دو", "domain": ""},
        ],
    )
    _write_csv(
        clean_path,
        OUTPUT_COLUMNS,
        [{column: "Physics" if column == "domain" else "value" for column in OUTPUT_COLUMNS}],
    )

    metrics = collect_metrics(raw_path, clean_path)

    assert metrics == {"exported": {"Physics": 1, "unknown": 1}, "clean": {"Physics": 1}}


def test_replace_metrics_replaces_stale_rows_and_records_totals(tmp_path):
    database = _Database()
    with database.get_session() as session:
        session.add_all(
            [
                DatasetMetric(dataset="exported", domain="old", count=99),
                DatasetMetric(dataset="other", domain="kept", count=7),
            ]
        )
        session.commit()

    replace_metrics(
        database,
        {"exported": {"Physics": 2}, "clean": {"Math": 3, "Physics": 1}},
    )

    with database.get_session() as session:
        rows = {
            (row.dataset, row.domain): row.count
            for row in session.query(DatasetMetric).all()
        }
    assert rows == {
        ("exported", "Physics"): 2,
        ("exported", "__all__"): 2,
        ("clean", "Math"): 3,
        ("clean", "Physics"): 1,
        ("clean", "__all__"): 4,
        ("other", "kept"): 7,
    }


def test_collect_metrics_rejects_an_unexpected_csv_schema(tmp_path):
    raw_path = tmp_path / "raw.csv"
    clean_path = tmp_path / "clean.csv"
    _write_csv(raw_path, RAW_COLUMNS, [])
    _write_csv(clean_path, ["id", "domain"], [])

    with pytest.raises(ValueError, match="expected header"):
        collect_metrics(raw_path, clean_path)
