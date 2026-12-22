"""Instance rollout tooling: the byte-exact parts of phase 4.

The replacement of a served CSV is irreversible from the instance's point of
view, so the helpers that decide "is this the same file" and "is this backup
stale" are tested directly. `dry_run` is exercised with the preprocess subprocess
stubbed: the real run is the one the canary does on the host, not in a unit test.
"""

import csv
import json
from pathlib import Path

import yaml

from scripts import rollout_instance as rollout

HEADER = ["id", "en", "fa", "domain"]


def write_csv(path: Path, rows: list[tuple[str, str, str, str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(HEADER)
        writer.writerows(rows)


def make_instance(tmp_path: Path) -> Path:
    instance = tmp_path / "zh_papers_pipeline"
    instance.mkdir()
    (instance / ".env").write_text(
        "POSTGRES_URL=postgresql+psycopg://pguser:secret@localhost:5432/zh_papers_db\n",
        encoding="utf-8",
    )
    (instance / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "source": {"normalize": {"enabled": False}},
                "translate": {"source_language": "zh", "target_language": "fa"},
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    (instance / "preprocess_translations.yaml").write_text(
        yaml.safe_dump(
            {
                "output": {"directory": ".", "prefix": "preprocessed_translations"},
                "filters": {"publication_metadata": {"enabled": True}},
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    write_csv(
        instance / "preprocessed_translations.csv",
        [("1:1", "正文" * 40, "متن" * 40, "Physics")],
    )
    write_csv(
        instance / "final_translations.csv",
        [("1:1", "正文" * 40, "متن" * 40, "Physics")],
    )
    (instance / "backup").mkdir()
    return instance


def test_csv_stats_counts_rows_not_physical_lines(tmp_path):
    path = tmp_path / "served.csv"
    write_csv(
        path,
        [
            ("1:1", "line one\nline two", "یک\nدو", "Physics"),
            ("1:2", "中文", "فارسی", "Mathematics"),
        ],
    )
    stats = rollout.csv_stats(path)
    assert stats["rows"] == 2
    assert stats["columns"] == HEADER
    assert stats["source_chars"] == len("line one\nline two") + len("中文")
    assert stats["domains"] == {"Mathematics": 1, "Physics": 1}
    assert stats["duplicate_ids"] == 0


def test_compare_reports_removed_rows_and_domain_delta(tmp_path):
    baseline = tmp_path / "before.csv"
    candidate = tmp_path / "after.csv"
    write_csv(
        baseline,
        [
            ("1:1", "keep this source", "نگه", "Physics"),
            ("1:2", "drop this masthead", "حذف", "Physics"),
            ("1:3", "keep too", "بله", "Mathematics"),
        ],
    )
    write_csv(
        candidate,
        [
            ("1:1", "keep this source", "نگه", "Physics"),
            ("1:3", "keep too", "بله", "Mathematics"),
        ],
    )
    result = rollout.compare_csvs(baseline, candidate)
    assert result["row_delta"] == -1
    assert result["removed_ids"] == ["1:2"]
    assert result["added_ids"] == []
    assert result["domains"]["Physics"] == {"before": 2, "after": 1, "delta": -1}
    assert "drop this masthead" not in rollout.comparison_markdown(result)


def test_compare_reports_cross_cycle_duplicate_pairs(tmp_path):
    """A per-cycle clean cannot see duplicates that span cycles; a full pass can."""
    baseline = tmp_path / "served.csv"
    candidate = tmp_path / "regen.csv"
    write_csv(
        baseline,
        [
            ("1:1", "TABLE DES MATIERES", "فهرست", "Physics"),
            ("1:2", "TABLE DES MATIERES", "فهرست", "Physics"),
            ("1:3", "different source", "دیگر", "Physics"),
        ],
    )
    write_csv(
        candidate,
        [
            ("1:1", "TABLE DES MATIERES", "فهرست", "Physics"),
            ("1:3", "different source", "دیگر", "Physics"),
        ],
    )
    result = rollout.compare_csvs(baseline, candidate)
    assert result["baseline"]["duplicate_pairs"] == 1
    assert result["candidate"]["duplicate_pairs"] == 0
    markdown = rollout.comparison_markdown(result)
    assert "duplicate `(en, fa)` rows: before **1**, after **0**" in markdown


def test_backup_records_hashes_and_restores_exactly(tmp_path):
    instance = make_instance(tmp_path)
    deleted = instance / "preprocessed_translations.csv"
    original_sha = rollout.sha256_file(deleted)

    backup = rollout.backup_instance(instance, "c1_test", db_container=None)
    manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["files"]["preprocessed_translations.csv"]["sha256"] == original_sha
    assert manifest["files"]["config.yaml"]["present"] is True
    assert manifest["dirs"]["translate_chunks"]["present"] is False

    deleted.write_text("other content", encoding="utf-8")
    result = rollout.rollback_verify(backup, tmp_path / "scratch")
    assert result["exact"] is True
    assert result["expected_sha256"] == original_sha
    assert not (tmp_path / "scratch").exists()


def test_swap_refuses_a_stale_backup(tmp_path):
    instance = make_instance(tmp_path)
    backup = rollout.backup_instance(instance, "c1_test", db_container=None)
    # The corpus moved after the backup: a swap now would have no restore point.
    write_csv(
        instance / "preprocessed_translations.csv",
        [("9:9", "newer output", "جدید", "Physics")],
    )
    candidate = tmp_path / "candidate.csv"
    write_csv(candidate, [("1:1", "clean", "پاک", "Physics")])
    try:
        rollout.swap_served(instance, candidate, backup)
    except SystemExit as error:
        assert "changed since the backup" in str(error)
    else:
        raise AssertionError("swap must refuse a stale backup")


def test_swap_is_atomic_and_verifies_the_candidate_sha(tmp_path):
    instance = make_instance(tmp_path)
    backup = rollout.backup_instance(instance, "c1_test", db_container=None)
    candidate = tmp_path / "candidate.csv"
    write_csv(
        candidate,
        [
            ("1:1", "正文" * 40, "متن" * 40, "Physics"),
            ("1:2", "短文" * 20, "کوتاه" * 20, "Mathematics"),
        ],
    )
    record = rollout.swap_served(instance, candidate, backup)
    served = instance / "preprocessed_translations.csv"
    assert record["served_sha256"] == rollout.sha256_file(candidate)
    assert rollout.sha256_file(served) == rollout.sha256_file(candidate)
    assert record["previous_rows"] == 1 and record["served_rows"] == 2
    assert not list(instance.glob("*.rollout.tmp"))


def test_dry_run_writes_a_candidate_config_into_the_work_dir(tmp_path, monkeypatch):
    instance = make_instance(tmp_path)
    out_dir = tmp_path / "dryrun"
    captured = {}

    def fake_run(command, cwd, log_path=None):
        captured["command"] = command
        stamp_config = Path(command[command.index("--config") + 1])
        config = yaml.safe_load(stamp_config.read_text(encoding="utf-8"))
        captured["config"] = config
        candidate = out_dir / (
            config["output"]["prefix"] + "_20260101_000000_000000.csv"
        )
        write_csv(candidate, [("1:1", "正文" * 40, "متن" * 40, "Physics")])
        return 0

    monkeypatch.setattr(rollout, "run_logged", fake_run)
    result = rollout.dry_run(instance, out_dir, input_path=None)
    assert captured["config"]["output"]["directory"] == str(out_dir)
    assert captured["command"][-2:] == ["--source-language", "zh"]
    assert result["row_delta"] == 0
    assert (out_dir / "compare.json").is_file()
    assert "baseline" in (out_dir / "compare.md").read_text(encoding="utf-8")


def test_inventory_flags_a_copied_preprocess_config(tmp_path):
    instance = make_instance(tmp_path)
    entry = rollout.inventory_instance(instance, sha=True)
    assert entry["database"] == "zh_papers_db"
    assert entry["source_language"] == "zh"
    assert entry["normalize_enabled"] is False
    assert entry["own_preprocess_config"] is True
    assert entry["preprocess_has_phase2_rules"] is True
    assert entry["served_csv"]["rows"] == 1

    (instance / "preprocess_translations.yaml").write_text(
        yaml.safe_dump({"filters": {"furniture_dominated": {"enabled": True}}}),
        encoding="utf-8",
    )
    entry = rollout.inventory_instance(instance, sha=True)
    assert entry["preprocess_has_phase2_rules"] is False
    markdown = rollout.inventory_markdown([entry], root=tmp_path)
    assert "does not reach it" in markdown


# ------------------------------------------------------- promote after backfill

def make_staged_instance(tmp_path: Path) -> Path:
    """An instance whose postprocess writes to staging names (backfill mode)."""
    instance = make_instance(tmp_path)
    (instance / "config.yaml").write_text(
        "translate:\n"
        "  postprocess:\n"
        "    enabled: true\n"
        "    export_path: final_translations.backfill.csv\n"
        "    preprocessed_path: preprocessed_translations.backfill.csv\n",
        encoding="utf-8",
    )
    write_csv(
        instance / "final_translations.backfill.csv",
        [("1:1", "正文" * 40, "متن" * 40, "Physics")],
    )
    write_csv(
        instance / "preprocessed_translations.backfill.csv",
        [("1:1", "正文" * 40, "متن" * 40, "Physics")],
    )
    return instance


def test_promote_replaces_the_served_files_and_archives_the_old_ones(tmp_path):
    instance = make_staged_instance(tmp_path)
    old_served = (instance / "preprocessed_translations.csv").read_bytes()

    record = rollout.promote_staging(instance)

    assert not (instance / "preprocessed_translations.backfill.csv").exists()
    assert (instance / "preprocessed_translations.csv").stat().st_size > 0
    assert record["replaced"]["preprocessed_path"]["rows"] == 1
    archived = Path(record["previous_served_archived"]["preprocessed_path"])
    assert archived.read_bytes() == old_served
    config = (instance / "config.yaml").read_text(encoding="utf-8")
    assert "backfill.csv" not in config
    assert "export_path: final_translations.csv" in config
    assert (instance / "backup" / f"{record['promoted_at']}_promote.json").is_file()


def test_promote_refuses_when_nothing_was_staged(tmp_path):
    instance = make_instance(tmp_path)
    try:
        rollout.promote_staging(instance)
    except SystemExit as exc:
        assert "nothing was staged" in str(exc)
    else:  # pragma: no cover - the refusal is the asserted behaviour
        raise AssertionError("promote accepted an instance with no staging files")


def test_promote_refuses_staging_with_duplicate_ids(tmp_path):
    instance = make_staged_instance(tmp_path)
    write_csv(
        instance / "preprocessed_translations.backfill.csv",
        [("1:1", "a", "ب", "Physics"), ("1:1", "a", "ب", "Physics")],
    )
    try:
        rollout.promote_staging(instance)
    except SystemExit as exc:
        assert "duplicate id" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("promote accepted duplicate ids")


def test_promote_warns_about_duplicate_pairs(tmp_path, capsys):
    """The staged CSV keeps cross-cycle duplicates; promote must say so."""
    instance = make_staged_instance(tmp_path)
    write_csv(
        instance / "preprocessed_translations.backfill.csv",
        [
            ("1:1", "正文" * 40, "متن" * 40, "Physics"),
            ("1:2", "正文" * 40, "متن" * 40, "Physics"),
        ],
    )

    record = rollout.promote_staging(instance)

    assert record["staged"]["preprocessed_path"]["duplicate_pairs"] == 1
    assert "duplicate" in capsys.readouterr().err


def test_promote_leaves_everything_alone_when_a_staging_file_is_missing(tmp_path):
    instance = make_staged_instance(tmp_path)
    (instance / "preprocessed_translations.backfill.csv").unlink()
    before = (instance / "final_translations.csv").read_bytes()
    try:
        rollout.promote_staging(instance)
    except SystemExit as exc:
        assert "staging CSV missing" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("promote accepted a missing staging file")
    assert (instance / "final_translations.csv").read_bytes() == before
    assert (instance / "final_translations.backfill.csv").exists()
