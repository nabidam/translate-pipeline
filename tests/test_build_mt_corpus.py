"""Tests for scripts/build_mt_corpus.py.

The corpus builder reuses the shipped ``preprocess_translations`` filters for a
whole-file pass and then adds one rule: a short Han run left in the Persian
target. These tests pin the rule's quoting/maths behaviour and the end-to-end
plumbing (raw export in, train + drops + report out) against a stripped config,
so they do not depend on the production filter thresholds.
"""

import csv
import importlib.util
import json
import os
import sys

import pytest
import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def load_script(name):
    path = os.path.join(ROOT, "scripts", name)
    spec = importlib.util.spec_from_file_location("build_mt_corpus", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bmc = load_script("build_mt_corpus.py")


@pytest.fixture
def loose_config(tmp_path):
    """A config with the production thresholds switched off, dedup kept on."""
    path = tmp_path / "loose.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "source_language": "zh",
                "deduplication": {
                    "enabled": True,
                    "by_id": True,
                    "by_exact_pair": True,
                },
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    return str(path)


def write_input(path, rows):
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=["id", "en", "fa", "domain", "source_sha256"]
        )
        writer.writeheader()
        for row in rows:
            writer.writerow(
                {
                    "id": row["id"],
                    "en": row["en"],
                    "fa": row["fa"],
                    "domain": row.get("domain", "general"),
                    "source_sha256": row.get("source_sha256", "abc"),
                }
            )
    return str(path)


def test_residual_han_run_flags_untranslated_prose():
    assert bmc.residual_han_run("این 控制系统 است.", 2, False) == "控制系统"


def test_residual_han_run_exempts_quoted_gloss():
    text = "واژهٔ «個體» در این مقاله بررسی می‌شود."
    assert bmc.residual_han_run(text, 2, False) is None
    assert bmc.residual_han_run(text, 2, True) == "個體"


def test_residual_han_run_ignores_math_and_urls():
    text = r"مقدار $x_{\text{条带}}$ در https://example.org/国家 محاسبه شد."
    assert bmc.residual_han_run(text, 2, False) is None


def test_residual_han_run_respects_min_run():
    text = "این 加工 است."
    assert bmc.residual_han_run(text, 2, False) == "加工"
    assert bmc.residual_han_run(text, 3, False) is None


def test_build_corpus_filters_and_reports(tmp_path, loose_config):
    source = write_input(
        tmp_path / "final_translations.csv",
        [
            {"id": "1:1", "en": "好的。", "fa": "خوب است."},
            {"id": "1:2", "en": "好的。", "fa": "خوب است."},  # exact duplicate pair
            {"id": "1:3", "en": "控制系统。", "fa": "این 控制系统 است."},
        ],
    )
    out_dir = tmp_path / "out"
    report = bmc.build_corpus(source, "zh", str(out_dir), loose_config, 2, False, False)

    assert report["input"]["rows"] == 3
    assert report["preprocess"]["accepted"] == 2
    assert report["preprocess"]["rejection_reasons"]["duplicate_exact_pair"] == 1
    assert report["han_rule"]["dropped"] == 1
    assert report["output"]["train_rows"] == 1

    with open(out_dir / "train.csv", newline="", encoding="utf-8") as handle:
        train = list(csv.DictReader(handle))
    assert [row["id"] for row in train] == ["1:1"]
    assert train[0]["source_sha256"] == "abc"

    with open(out_dir / "drops.csv", newline="", encoding="utf-8") as handle:
        drops = list(csv.DictReader(handle))
    assert drops == [{"id": "1:3", "rule": "residual_han_short", "detail": "控制系统"}]

    saved = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    assert saved["han_rule"]["min_run"] == 2
    assert saved["output"]["train_rows"] == 1


def test_build_corpus_dry_run_writes_nothing(tmp_path, loose_config):
    source = write_input(
        tmp_path / "final_translations.csv",
        [{"id": "1:1", "en": "好的。", "fa": "خوب است."}],
    )
    out_dir = tmp_path / "out"
    report = bmc.build_corpus(source, "zh", str(out_dir), loose_config, 2, False, True)

    assert report.get("dry_run") is True
    assert report["output"]["train_rows"] == 1
    assert not out_dir.exists()


def test_build_corpus_rejects_unexpected_export(tmp_path, loose_config):
    source = tmp_path / "wrong.csv"
    source.write_text("id,en,fa\n1:1,a,b\n", encoding="utf-8")
    with pytest.raises(ValueError, match="missing column"):
        bmc.build_corpus(
            str(source), "zh", str(tmp_path / "out"), loose_config, 2, False, True
        )


def test_han_rule_skipped_for_french(loose_config, tmp_path):
    source = write_input(
        tmp_path / "final_translations.csv",
        [{"id": "1:1", "en": "Bonjour.", "fa": "این 控制系统 است."}],
    )
    report = bmc.build_corpus(
        source, "fr", str(tmp_path / "out"), loose_config, 2, False, True
    )
    assert report["han_rule"]["applies"] is False
    assert report["han_rule"]["dropped"] == 0
