"""Incremental export and preprocessing for newly committed translations."""

import copy
import csv
import logging
import os
import tempfile
import threading
from collections import Counter

import preprocess_translations as preprocess_module


logger = logging.getLogger("translation_postprocess")

RAW_FIELDS = ["id", "en", "fa", "domain", "source_sha256"]


class TranslationPostprocessor:
    """Append one committed batch to the configured raw and cleaned datasets.

    The preprocessing implementation is deliberately reused as-is.  A temporary
    batch CSV is its input; accepted rows are then appended to the fixed output.
    """

    def __init__(self, translate_cfg, db=None):
        self.translate_cfg = translate_cfg
        cfg = translate_cfg.get("postprocess", {})
        self.enabled = cfg.get("enabled", True)
        self.export_path = cfg.get("export_path", "final_translations.csv")
        self.preprocessed_path = cfg.get(
            "preprocessed_path", "preprocessed_translations.csv"
        )
        self.preprocess_config = cfg.get(
            "preprocess_config", "preprocess_translations.yaml"
        )
        self.db = db
        self._lock = threading.Lock()

    def process(self, records):
        """Export records and append the existing cleaner's accepted output."""
        if not self.enabled or not records:
            return

        with self._lock:
            exported_rows = self._append_rows(self.export_path, records, RAW_FIELDS)
            logger.info(
                "Postprocess export summary | received=%d | appended=%d | output=%s",
                len(records),
                len(exported_rows),
                self.export_path,
            )

            with tempfile.TemporaryDirectory(prefix="s2orc-postprocess-") as directory:
                input_path = os.path.join(directory, "new_translations.csv")
                self._write_rows(input_path, records)

                preprocess_cfg = copy.deepcopy(
                    preprocess_module.load_config(self.preprocess_config)
                )
                src_lang = self.translate_cfg.get("source_language", "")
                if src_lang:
                    preprocess_cfg["source_language"] = src_lang
                preprocess_cfg.setdefault("output", {})
                preprocess_cfg["output"].update(
                    {
                        "directory": directory,
                        "prefix": "cleaned",
                        "report_prefix": "preprocess_report",
                    }
                )
                preprocess_cfg.setdefault("logging", {}).setdefault("progress", {})[
                    "enabled"
                ] = False

                output_path, _report_path, report = preprocess_module.preprocess(
                    input_path, preprocess_cfg
                )
                accepted_rows = self._read_rows(output_path)
                clean_rows = self._append_rows(
                    self.preprocessed_path,
                    accepted_rows,
                    preprocess_module.OUTPUT_COLUMNS,
                )

            self._record_metrics(exported_rows, clean_rows)

            summary = report["summary"]
            logger.info(
                "Postprocess preprocess summary | input=%d | accepted=%d | rejected=%d "
                "| output=%s",
                summary["input_rows"],
                summary["accepted"],
                summary["rejected"],
                self.preprocessed_path,
            )

    @staticmethod
    def _read_rows(path):
        with open(path, "r", newline="", encoding="utf-8-sig") as source:
            return list(csv.DictReader(source))

    @staticmethod
    def _write_rows(path, rows):
        with open(path, "w", newline="", encoding="utf-8") as output:
            writer = csv.DictWriter(output, fieldnames=RAW_FIELDS)
            writer.writeheader()
            writer.writerows(rows)

    def _append_rows(self, path, rows, fieldnames):
        if not rows:
            return []
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        needs_header = not os.path.exists(path) or os.path.getsize(path) == 0
        if not needs_header:
            with open(path, "r", newline="", encoding="utf-8-sig") as existing:
                existing_header = next(csv.reader(existing), [])
            if existing_header != list(fieldnames):
                raise ValueError(
                    f"Cannot append to {path}: expected header {list(fieldnames)}, "
                    f"found {existing_header}. Rebuild this CSV before restarting the daemon."
                )
        rows_to_append = list(rows)
        if not needs_header:
            # A CSV handoff can be replayed after a restart or an interrupted
            # worker cycle.  The dataset identity is the chunk-derived `id`,
            # so retaining an existing id is idempotent while still allowing
            # identical source text from separate chunks/domains to remain.
            with open(path, "r", newline="", encoding="utf-8-sig") as existing:
                existing_ids = {
                    row["id"] for row in csv.DictReader(existing) if row.get("id")
                }
            seen_ids = set(existing_ids)
            deduplicated_rows = []
            for row in rows_to_append:
                row_id = row.get("id")
                if row_id and row_id not in seen_ids:
                    seen_ids.add(row_id)
                    deduplicated_rows.append(row)
            dropped = len(rows_to_append) - len(deduplicated_rows)
            if dropped:
                # A replay drops a handful. A re-ingested corpus that restarted
                # its document ids drops hundreds, because every new row shares
                # an id with a stale served row, and the row is then lost for
                # good: the chunk is already DONE, so it is never re-exported.
                # scripts/reset_pipeline.py --apply archives the CSV first.
                logger.warning(
                    "Append to %s dropped %d row(s) whose id already exists "
                    "(received=%d, appended=%d). If the document ids were "
                    "restarted, archive this CSV and re-export.",
                    path,
                    dropped,
                    len(rows_to_append),
                    len(deduplicated_rows),
                )
            rows_to_append = deduplicated_rows
        if not rows_to_append:
            return []

        # Never write a BOM in the middle of an append-only CSV. It is emitted
        # only when creating the file so Windows Excel detects UTF-8 correctly.
        encoding = "utf-8-sig" if needs_header else "utf-8"
        with open(path, "a", newline="", encoding=encoding) as output:
            writer = csv.DictWriter(output, fieldnames=fieldnames)
            if needs_header:
                writer.writeheader()
            writer.writerows(rows_to_append)
        return rows_to_append

    def _record_metrics(self, exported_rows, clean_rows):
        """Update dashboard aggregates after both CSV writes have succeeded."""
        if self.db is None:
            return

        from models import DatasetMetric

        increments = {
            "exported": Counter(
                (row.get("domain") or "unknown") for row in exported_rows
            ),
            "clean": Counter((row.get("domain") or "unknown") for row in clean_rows),
        }
        with self.db.get_session() as session:
            for dataset, counts in increments.items():
                counts["__all__"] = sum(counts.values())
                for domain, increment in counts.items():
                    metric = session.get(DatasetMetric, (dataset, domain))
                    if metric is None:
                        session.add(
                            DatasetMetric(
                                dataset=dataset, domain=domain, count=increment
                            )
                        )
                    else:
                        metric.count += increment
            session.commit()
