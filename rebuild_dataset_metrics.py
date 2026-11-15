"""Reconcile durable dataset metrics with the current export CSV artifacts.

The translation database is authoritative for translations, while
``dataset_metrics`` is an operational aggregate of the raw and cleaned CSV
artifacts.  This command repairs stale aggregates after a postprocess failure
or domain relabeling migration.  It is dry-run by default and replaces (rather
than increments) both datasets only when ``--apply`` is supplied.

Safe Migration / Rebuild / Resume Sequence:
1. Stop running pipeline daemons (main.py, watch_pipeline.py).
2. Execute domain migration with scripts/fix_domain_case.py (first --dry-run, then apply).
   This updates the database and reconciles export CSV artifacts.
3. Rebuild metrics from the reconciled CSV artifacts:
     python rebuild_dataset_metrics.py --apply
4. Verify canonical caps:
     python -c "from db_manager import DBManager; from domain_limits import DomainLimitPolicy; print(DomainLimitPolicy(DBManager()).statuses())"
5. Resume daemons.
"""

from __future__ import annotations

import argparse
import csv
import os
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path

import yaml
from dotenv import load_dotenv

from db_manager import DBManager
from models import DatasetMetric
from preprocess_translations import OUTPUT_COLUMNS


# Must match export_translations.py's header exactly (source_sha256 added in
# 283cffa); the metrics pass only reads the domain column but validates the
# full schema so a stale/mis-shaped export is caught loudly.
RAW_COLUMNS = ("id", "en", "fa", "domain", "source_sha256")
METRIC_DATASETS = ("exported", "clean")


def _read_domain_counts(path: Path, expected_columns: Sequence[str]) -> Counter[str]:
    """Return per-domain row counts after validating the CSV schema."""
    try:
        with path.open("r", newline="", encoding="utf-8-sig") as source:
            reader = csv.DictReader(source)
            if reader.fieldnames != list(expected_columns):
                raise ValueError(
                    f"{path}: expected header {list(expected_columns)}, "
                    f"found {reader.fieldnames}"
                )
            counts: Counter[str] = Counter()
            for row in reader:
                counts[(row.get("domain") or "unknown").strip() or "unknown"] += 1
    except OSError as error:
        raise ValueError(f"cannot read {path}: {error.strerror or error}") from error
    return counts


def collect_metrics(exported_path: Path, clean_path: Path) -> dict[str, Counter[str]]:
    """Collect the exact metric values represented by the two CSV artifacts."""
    return {
        "exported": _read_domain_counts(exported_path, RAW_COLUMNS),
        "clean": _read_domain_counts(clean_path, OUTPUT_COLUMNS),
    }


def replace_metrics(db: DBManager, metrics: Mapping[str, Counter[str]]) -> None:
    """Atomically replace the two managed aggregate sets."""
    with db.get_session() as session:
        try:
            session.query(DatasetMetric).filter(
                DatasetMetric.dataset.in_(METRIC_DATASETS)
            ).delete(synchronize_session=False)
            for dataset in METRIC_DATASETS:
                counts = metrics[dataset]
                for domain, count in counts.items():
                    session.add(DatasetMetric(dataset=dataset, domain=domain, count=count))
                session.add(
                    DatasetMetric(
                        dataset=dataset,
                        domain="__all__",
                        count=sum(counts.values()),
                    )
                )
            session.commit()
        except Exception:
            session.rollback()
            raise


def _print_report(metrics: Mapping[str, Counter[str]], applied: bool) -> None:
    print(f"dataset_metrics rebuild | status={'APPLIED' if applied else 'DRY_RUN'}")
    for dataset in METRIC_DATASETS:
        counts = metrics[dataset]
        print(
            f"dataset={dataset} rows={sum(counts.values())} "
            f"domains={len(counts)}"
        )
        for domain, count in sorted(counts.items()):
            print(f"  domain={domain} count={count}")


def _paths_from_config(config_path: Path) -> tuple[Path, Path]:
    try:
        with config_path.open("r", encoding="utf-8") as source:
            config = yaml.safe_load(source) or {}
    except OSError as error:
        raise ValueError(f"cannot read {config_path}: {error.strerror or error}") from error
    postprocess = config.get("translate", {}).get("postprocess", {})
    return (
        Path(postprocess.get("export_path", "final_translations.csv")),
        Path(postprocess.get("preprocessed_path", "preprocessed_translations.csv")),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Rebuild dataset_metrics from current raw and cleaned CSV exports."
    )
    parser.add_argument("--config", default="config.yaml", help="pipeline config path")
    parser.add_argument("--exported-path", help="raw export CSV path")
    parser.add_argument("--clean-path", help="cleaned export CSV path")
    parser.add_argument(
        "--apply", action="store_true", help="atomically replace database metric rows"
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        config_exported, config_clean = _paths_from_config(Path(args.config))
        exported_path = Path(args.exported_path) if args.exported_path else config_exported
        clean_path = Path(args.clean_path) if args.clean_path else config_clean
        metrics = collect_metrics(exported_path, clean_path)
        _print_report(metrics, applied=args.apply)
        if not args.apply:
            print("No database rows changed. Re-run with --apply after reviewing counts.")
            return 0

        load_dotenv()
        db_url = os.getenv(
            "POSTGRES_URL", "postgresql://user:pass@localhost:5432/quick_pipeline_db"
        )
        replace_metrics(DBManager(db_url), metrics)
        print("dataset_metrics replacement committed.")
        return 0
    except ValueError as error:
        print(f"dataset_metrics rebuild failed: {error}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
