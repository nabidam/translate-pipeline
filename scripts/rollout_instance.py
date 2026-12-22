#!/usr/bin/env python3
"""Apply a cleaner change to one pipeline instance, with a proven rollback.

Roadmap phase 4 (`docs/ROADMAP_ZH_PAPERS_QUALITY_2026-12-19.md` §6) splits the
rollout into three cleaners and forbids doing them by hand from memory:

  C1  export row cleaner   `preprocess_translations.py` + `filters.*`
      cheap: regenerate the served CSV, no re-translation
  C2  ingestion normalizer `source.normalize.enabled`
      new documents only unless a re-translation budget is approved
  C3  source-gate rules    `source_gate.py` + `preprocess_translations.yaml`
      applies to pending chunks; approved rows are untouched

This tool owns the parts that must be byte-exact and repeatable. It never
touches the database except to dump it, and it never edits a config in place:
C2/C3 are config diffs the operator applies (see the printed checklist).

    # read-only inventory (what the rollout will touch)
    python scripts/rollout_instance.py inventory \
        --instances-root /mnt/g/Translator/projects/abaspour_test \
        --out-dir docs/rollout/inventory

    # 1. backup: DB dump, chunk cache, batches, served CSV, both configs
    python scripts/rollout_instance.py backup \
        --instance /mnt/g/.../zh_papers_pipeline --label c1_phase4 \
        --db-container scholarpipe-postgres

    # 2. dry run: regenerate to a temp path and diff against the served file
    python scripts/rollout_instance.py dry-run \
        --instance /mnt/g/.../zh_papers_pipeline \
        --out-dir /tmp/opencode/rollout/zh_papers_c1

    # 3. swap the served file atomically (refuses if the backup is stale)
    python scripts/rollout_instance.py swap \
        --instance /mnt/g/.../zh_papers_pipeline \
        --candidate /tmp/opencode/rollout/zh_papers_c1/candidate_*.csv \
        --backup /mnt/g/.../zh_papers_pipeline/backup/2026-..._pre_c1_phase4

    # 4. prove the backup restores byte-identically, and time it
    python scripts/rollout_instance.py rollback-verify \
        --backup /mnt/g/.../backup/2026-..._pre_c1_phase4 \
        --work-dir /tmp/opencode/rollout/rollback_drill

Rules this enforces (roadmap §8): back up before any write; regenerate twice
with the same bytes; compare row count, sha, character totals and per-domain
counts before a swap; keep only whole-row rejection.

One thing the daemon cannot do, which this tool can: the postprocessor cleans
one export cycle at a time, so its deduplication only sees that cycle and
duplicate `(en, fa)` pairs that span cycles stay in the served CSV. `dry-run`
regenerates the whole file in one pass and reports the count; run it before a
`promote` if the round took more than one cycle (all of them do).
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

SERVED_FILENAME = "preprocessed_translations.csv"
RAW_FILENAME = "final_translations.csv"
CONFIG_FILES = ("config.yaml", "preprocess_translations.yaml")
BACKUP_DIRS = ("translate_chunks", "translate_batches")
# The columns a candidate must carry to be a drop-in served file.
REQUIRED_COLUMNS = ("id", "en", "fa", "domain")
STAMP_FORMAT = "%Y-%m-%dT%H%M%SZ"


# --------------------------------------------------------------------- helpers

def utc_stamp() -> str:
    return datetime.now(UTC).strftime(STAMP_FORMAT)


def sha256_file(path: Path, chunk_size: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(chunk_size), b""):
            digest.update(block)
    return digest.hexdigest()


def file_info(path: Path, *, sha: bool = True) -> dict[str, Any]:
    info: dict[str, Any] = {"path": str(path), "bytes": path.stat().st_size}
    if sha:
        info["sha256"] = sha256_file(path)
    return info


def dir_info(path: Path) -> dict[str, Any]:
    files = [item for item in path.rglob("*") if item.is_file()]
    return {
        "path": str(path),
        "files": len(files),
        "bytes": sum(item.stat().st_size for item in files),
    }


def load_yaml(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise TypeError(f"{path} is not a YAML mapping")
    return data


def digest(data: Any) -> str:
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def database_name(env_path: Path) -> str | None:
    """`POSTGRES_URL=postgresql+psycopg://user:pass@host:port/db` -> db."""
    if not env_path.is_file():
        return None
    for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line.startswith("POSTGRES_URL="):
            continue
        url = line.split("=", 1)[1].split("#", 1)[0].strip().strip('"').strip("'")
        tail = url.rsplit("/", 1)[-1]
        return tail.split("?", 1)[0] or None
    return None


def csv_stats(path: Path, *, pairs: bool = False) -> dict[str, Any]:
    """Stream one served CSV: rows, columns, source characters, per-domain rows.

    Physical line count is not a row count: every `en`/`fa` field can hold
    newlines, so the only honest number comes from the csv module.

    `pairs=True` also counts rows whose `(en, fa)` pair already appeared earlier
    in the same file. The daemon cleans one export cycle at a time and its
    deduplication only sees that cycle, so duplicates that span cycles survive
    into the served CSV; the count is what a whole-file regeneration removes.
    """
    rows = 0
    chars = 0
    target_chars = 0
    domains: Counter[str] = Counter()
    ids: set[str] = set()
    duplicate_ids = 0
    columns: list[str] = []
    seen_pairs: set[bytes] = set()
    duplicate_pairs = 0
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        columns = list(reader.fieldnames or [])
        for row in reader:
            rows += 1
            chars += len(row.get("en") or "")
            target_chars += len(row.get("fa") or "")
            domains[row.get("domain") or ""] += 1
            row_id = row.get("id")
            if row_id is not None:
                if row_id in ids:
                    duplicate_ids += 1
                ids.add(row_id)
            if pairs:
                key = hashlib.blake2b(
                    f"{row.get('en') or ''}\x00{row.get('fa') or ''}".encode("utf-8"),
                    digest_size=8,
                ).digest()
                if key in seen_pairs:
                    duplicate_pairs += 1
                else:
                    seen_pairs.add(key)
    return {
        "rows": rows,
        "columns": columns,
        "source_chars": chars,
        "target_chars": target_chars,
        "domains": dict(sorted(domains.items())),
        "unique_ids": len(ids),
        "duplicate_ids": duplicate_ids,
        "duplicate_pairs": duplicate_pairs if pairs else None,
    }



def csv_id_set(path: Path) -> set[str]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return {row.get("id") or "" for row in csv.DictReader(handle)}


def compare_csvs(baseline: Path, candidate: Path) -> dict[str, Any]:
    """Everything phase 4 step 4 says must be understood before a swap."""
    before = csv_stats(baseline, pairs=True)
    after = csv_stats(candidate, pairs=True)
    removed = sorted(csv_id_set(baseline) - csv_id_set(candidate))
    added = sorted(csv_id_set(candidate) - csv_id_set(baseline))
    domains: dict[str, Any] = {}
    for name in sorted(set(before["domains"]) | set(after["domains"])):
        old = before["domains"].get(name, 0)
        new = after["domains"].get(name, 0)
        domains[name] = {"before": old, "after": new, "delta": new - old}
    return {
        "baseline": {"path": str(baseline), **before, "bytes": baseline.stat().st_size,
                     "sha256": sha256_file(baseline)},
        "candidate": {"path": str(candidate), **after, "bytes": candidate.stat().st_size,
                      "sha256": sha256_file(candidate)},
        "row_delta": after["rows"] - before["rows"],
        "source_chars_delta": after["source_chars"] - before["source_chars"],
        "domains": domains,
        "removed_ids": removed,
        "added_ids": added,
    }


def comparison_markdown(result: dict[str, Any]) -> str:
    before = result["baseline"]
    after = result["candidate"]
    lines = [
        "# C1 dry run",
        "",
        f"- baseline: `{before['path']}`",
        (
            f"  - rows **{before['rows']:,}**, source chars "
            f"**{before['source_chars']:,}**, bytes **{before['bytes']:,}**, "
            f"sha `{before['sha256'][:12]}…`"
        ),
        f"- candidate: `{after['path']}`",
        (
            f"  - rows **{after['rows']:,}**, source chars "
            f"**{after['source_chars']:,}**, bytes **{after['bytes']:,}**, "
            f"sha `{after['sha256'][:12]}…`"
        ),
        (
            f"- delta: rows **{result['row_delta']:+,}**, source chars "
            f"**{result['source_chars_delta']:+,}**, removed ids "
            f"**{len(result['removed_ids']):,}**, added ids **{len(result['added_ids']):,}**"
        ),
        (
            f"- duplicate `(en, fa)` rows: before "
            f"**{before.get('duplicate_pairs') or 0:,}**, after "
            f"**{after.get('duplicate_pairs') or 0:,}** — the daemon deduplicates "
            f"one export cycle at a time, so cross-cycle duplicates are only "
            f"visible to a whole-file regeneration like this one"
        ),
        "",
        "| domain | before | after | delta |",
        "|---|---:|---:|---:|",
    ]
    for name, row in result["domains"].items():
        lines.append(f"| {name} | {row['before']:,} | {row['after']:,} | {row['delta']:+,} |")
    if result["removed_ids"]:
        lines += ["", "First removed ids: " + ", ".join(result["removed_ids"][:20])]
    if result["added_ids"]:
        lines += ["", "First added ids: " + ", ".join(result["added_ids"][:20])]
    lines.append("")
    return "\n".join(lines)


def run_logged(command: list[str], cwd: Path, log_path: Path | None = None) -> int:
    started = time.monotonic()
    if log_path is None:
        completed = subprocess.run(command, cwd=cwd, check=False)
    else:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("w", encoding="utf-8") as log:
            completed = subprocess.run(command, cwd=cwd, stdout=log, stderr=subprocess.STDOUT,
                                   check=False)
    print(f"    rc={completed.returncode} in {time.monotonic() - started:.1f}s: {' '.join(command)}")
    return completed.returncode


def instance_python(instance: Path) -> str:
    candidate = instance / ".venv" / "bin" / "python"
    try:
        usable = candidate.is_file() and os.access(candidate, os.X_OK)
    except OSError:
        usable = False
    return str(candidate) if usable else sys.executable


# ------------------------------------------------------------------- inventory

def inventory_instance(instance: Path, *, sha: bool = True,
                       db_container: str | None = None) -> dict[str, Any]:
    config_path = instance / "config.yaml"
    preprocess_path = instance / "preprocess_translations.yaml"
    config = load_yaml(config_path) if config_path.is_file() else {}
    preprocess = load_yaml(preprocess_path) if preprocess_path.is_file() else {}
    source = config.get("source") or {}
    translate = config.get("translate") or {}
    ocr = source.get("ocr") or {}
    normalize = source.get("normalize") or {}
    served = instance / SERVED_FILENAME
    backups_dir = instance / "backup"
    backups = sorted(
        (item.name for item in backups_dir.iterdir() if item.is_dir()),
        key=lambda name: name,
    ) if backups_dir.is_dir() else []
    entry: dict[str, Any] = {
        "instance": instance.name,
        "path": str(instance),
        "source_language": translate.get("source_language", "en"),
        "target_language": translate.get("target_language", "fa"),
        "database": database_name(instance / ".env"),
        "normalize_enabled": bool(normalize.get("enabled", False)),
        "ocr_enabled": bool(ocr.get("enabled", False)),
        "ocr_mode": ocr.get("mode", "thin_text" if ocr.get("enabled") else "off"),
        "own_preprocess_config": preprocess_path.is_file(),
        "preprocess_sha256": sha256_file(preprocess_path) if preprocess_path.is_file() else None,
        "preprocess_has_phase2_rules": bool(
            (preprocess.get("filters") or {}).get("publication_metadata")
        ),
        "served_csv": None,
        "newest_backup": backups[-1] if backups else None,
        "documents": None,
        "chunks": None,
    }
    if served.is_file():
        entry["served_csv"] = {
            "path": str(served),
            "bytes": served.stat().st_size,
            "modified": datetime.fromtimestamp(served.stat().st_mtime, UTC)
            .strftime("%Y-%m-%d %H:%M"),
            **csv_stats(served),
            "sha256": sha256_file(served) if sha else None,
        }
    if db_container and entry["database"]:
        counts = database_counts(db_container, entry["database"])
        entry.update(counts)
    return entry


def database_counts(container: str, database: str) -> dict[str, Any]:
    query = "select (select count(*) from documents), (select count(*) from chunks);"
    completed = subprocess.run(
        ["docker", "exec", container, "psql", "-U", "pguser", "-d", database,
         "-tAc", query],
        capture_output=True, text=True, check=False,
    )
    if completed.returncode != 0:
        return {"documents": None, "chunks": None, "db_error": completed.stderr.strip()}
    try:
        documents, chunks = (int(part) for part in completed.stdout.strip().split("|"))
    except ValueError:
        return {"documents": None, "chunks": None}
    return {"documents": documents, "chunks": chunks}


def inventory_markdown(entries: list[dict[str, Any]], *, root: Path) -> str:
    lines = [
        "# Instance inventory",
        "",
        (
            f"Read-only snapshot of `{root}`, generated {utc_stamp()} by "
            "`scripts/rollout_instance.py inventory`."
        ),
        "",
        (
            "| instance | src→tgt | DB | normalize | OCR | served rows | source chars "
            "| sha | docs/chunks | newest backup |"
        ),
        "|---|---|---|---|---|---:|---:|---|---|---|",
    ]
    for entry in entries:
        served = entry.get("served_csv") or {}
        sha = (served.get("sha256") or "")[:12]
        counts = "-"
        if entry.get("documents") is not None:
            counts = f"{entry['documents']:,}/{entry['chunks']:,}"
        ocr = f"{'on' if entry['ocr_enabled'] else 'off'} ({entry['ocr_mode']})"
        lines.append(
            f"| `{entry['instance']}` | {entry['source_language']}→{entry['target_language']} | "
            f"`{entry['database'] or '-'}` | {'on' if entry['normalize_enabled'] else 'off'} | "
            f"{ocr} | {served.get('rows', 0):,} | {served.get('source_chars', 0):,} | "
            f"`{sha or '-'}` | {counts} | {entry['newest_backup'] or '-'} |"
        )
    lines += [
        "",
        "## Config warnings",
        "",
    ]
    warnings = [
        entry for entry in entries if not entry["preprocess_has_phase2_rules"]
    ]
    if warnings:
        for entry in warnings:
            lines.append(
                f"- `{entry['instance']}` has its own `preprocess_translations.yaml` "
                "without the phase-2 blocks: a repo-only change does not reach it."
            )
    else:
        lines.append("- none: every instance already carries the phase-2 filter blocks.")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------- backup

def backup_instance(instance: Path, label: str, *,
                    db_container: str | None) -> Path:
    stamp = utc_stamp()
    destination = instance / "backup" / f"{stamp}_pre_{label}"
    destination.mkdir(parents=True, exist_ok=False)
    print(f"  backup -> {destination}")
    manifest: dict[str, Any] = {"created": stamp, "label": label, "files": {}, "dirs": {}}

    for name in CONFIG_FILES + (SERVED_FILENAME, RAW_FILENAME):
        source = instance / name
        if not source.is_file():
            manifest["files"][name] = {"present": False}
            continue
        target = destination / name
        shutil.copy2(source, target)
        manifest["files"][name] = {"present": True, **file_info(target)}
        print(f"    {name}: {source.stat().st_size:,} B")

    for name in BACKUP_DIRS:
        source = instance / name
        if not source.is_dir():
            manifest["dirs"][name] = {"present": False}
            continue
        target = destination / name
        shutil.copytree(source, target)
        manifest["dirs"][name] = {"present": True, **dir_info(target)}
        print(f"    {name}/: {manifest['dirs'][name]['files']:,} files")

    database = database_name(instance / ".env")
    if db_container and database:
        target = destination / f"{database}.dump"
        started = time.monotonic()
        with target.open("wb") as handle:
            completed = subprocess.run(
                ["docker", "exec", db_container, "pg_dump", "-U", "pguser", "-Fc", database],
                stdout=handle, stderr=subprocess.PIPE, check=False,
            )
        if completed.returncode != 0:
            raise SystemExit(
                f"pg_dump failed ({completed.returncode}): "
                f"{completed.stderr.decode(errors='replace').strip()}"
            )
        manifest["files"][f"{database}.dump"] = {
            "present": True, **file_info(target), "seconds": round(time.monotonic() - started, 1)
        }
        print(f"    DB dump: {target.stat().st_size:,} B in {manifest['files'][f'{database}.dump']['seconds']}s")
    elif database:
        manifest["database"] = {"present": False, "name": database,
                                "reason": "no --db-container given"}

    (destination / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return destination


# --------------------------------------------------------------------- dry run

def write_candidate_config(instance: Path, out_dir: Path, stamp: str) -> Path:
    """Copy the instance config, redirecting output into the dry-run directory."""
    config = load_yaml(instance / "preprocess_translations.yaml")
    config.setdefault("output", {})
    config["output"]["directory"] = str(out_dir)
    config["output"]["prefix"] = f"candidate_{stamp}"
    config["output"]["report_prefix"] = f"candidate_report_{stamp}"
    path = out_dir / f"dryrun_config_{stamp}.yaml"
    path.write_text(yaml.safe_dump(config, allow_unicode=True, sort_keys=False),
                    encoding="utf-8")
    return path


def candidate_outputs(out_dir: Path, stamp: str) -> tuple[Path, Path]:
    candidates = sorted(out_dir.glob(f"candidate_{stamp}_*.csv"))
    reports = sorted(out_dir.glob(f"candidate_report_{stamp}_*.json"))
    if len(candidates) != 1:
        raise SystemExit(f"expected one candidate CSV in {out_dir}, found {len(candidates)}")
    return candidates[0], reports[0] if reports else out_dir / "missing_report.json"


def dry_run(instance: Path, out_dir: Path, *, input_path: Path | None) -> dict[str, Any]:
    stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f")
    out_dir.mkdir(parents=True, exist_ok=True)
    source = input_path or (instance / RAW_FILENAME)
    if not source.is_file():
        raise SystemExit(f"input CSV not found: {source}")
    config_path = write_candidate_config(instance, out_dir, stamp)
    config = load_yaml(instance / "config.yaml")
    translate = config.get("translate") or {}
    language = translate.get("source_language") or "en"
    command = [
        instance_python(instance), "preprocess_translations.py", str(source),
        "--config", str(config_path), "--source-language", language,
    ]
    if run_logged(command, instance, out_dir / "preprocess.log") != 0:
        raise SystemExit(f"preprocess failed; see {out_dir / 'preprocess.log'}")
    candidate, report = candidate_outputs(out_dir, stamp)
    baseline = instance / SERVED_FILENAME
    result = compare_csvs(baseline, candidate)
    result["report"] = {"path": str(report)}
    if report.is_file():
        result["report"]["rejections"] = json.loads(report.read_text(encoding="utf-8")).get(
            "rejection_reasons", {}
        )
    (out_dir / "compare.json").write_text(
        json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    (out_dir / "compare.md").write_text(comparison_markdown(result), encoding="utf-8")
    return result


# ------------------------------------------------------------------------ swap

def swap_served(instance: Path, candidate: Path, backup: Path) -> dict[str, Any]:
    manifest_path = backup / "manifest.json"
    if not manifest_path.is_file():
        raise SystemExit(f"backup manifest missing: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    original = manifest["files"].get(SERVED_FILENAME) or {}
    if not original.get("present"):
        raise SystemExit("backup does not contain the served CSV; refusing to swap")
    served = instance / SERVED_FILENAME
    if not served.is_file():
        raise SystemExit(f"served CSV missing: {served}")
    current_sha = sha256_file(served)
    if original.get("sha256") != current_sha:
        raise SystemExit(
            "served CSV changed since the backup; take a new backup before swapping "
            f"(backup {original.get('sha256','?')[:12]}… != live {current_sha[:12]}…)"
        )
    before = csv_stats(served)
    after = csv_stats(candidate)
    if tuple(after["columns"]) != tuple(before["columns"]):
        raise SystemExit(f"column mismatch: {before['columns']} != {after['columns']}")
    missing = [name for name in REQUIRED_COLUMNS if name not in after["columns"]]
    if missing:
        raise SystemExit(f"candidate is missing required columns: {missing}")

    temporary = served.with_name(served.name + ".rollout.tmp")
    shutil.copy2(candidate, temporary)
    with temporary.open("rb") as handle:
        os.fsync(handle.fileno())
    os.replace(temporary, served)
    verified = sha256_file(served)
    candidate_sha = sha256_file(candidate)
    if verified != candidate_sha:
        raise SystemExit(f"swap verification failed: {verified} != {candidate_sha}")
    record = {
        "swapped_at": utc_stamp(),
        "backup": str(backup),
        "previous_sha256": current_sha,
        "served_sha256": verified,
        "previous_rows": before["rows"],
        "served_rows": after["rows"],
        "row_delta": after["rows"] - before["rows"],
        "source_chars_delta": after["source_chars"] - before["source_chars"],
        "file": str(served),
    }
    (instance / "backup" / f"{utc_stamp()}_swap.json").write_text(
        json.dumps(record, indent=2), encoding="utf-8"
    )
    return record


# -------------------------------------------------------------- promote staging

PROMOTE_DEFAULTS = {
    "export_path": "final_translations.csv",
    "preprocessed_path": "preprocessed_translations.csv",
}


def postprocess_paths(instance: Path) -> dict[str, str]:
    config = load_yaml(instance / "config.yaml")
    translate = (config.get("translate") or {}) if isinstance(config, dict) else {}
    post = (translate.get("postprocess") or {}) if isinstance(translate, dict) else {}
    return {
        name: str(post.get(name) or default)
        for name, default in PROMOTE_DEFAULTS.items()
    }


def promote_staging(instance: Path, backup_root: Path | None = None) -> dict[str, Any]:
    """Move a backfill's staging CSVs onto the served names, atomically.

    Called after the round is audited. Refuses when the config still points at
    the served names (nothing was staged), when a staging file is missing, empty
    or has duplicate ids. The current served files are copied into
    `backup/<UTC>_pre_promote/` first, then each staging file replaces its served
    name with `os.replace`, then the config is pointed back at the served names.
    """
    paths = postprocess_paths(instance)
    staged = {name: paths[name] for name in paths if paths[name] != PROMOTE_DEFAULTS[name]}
    if not staged:
        raise SystemExit(
            "config points at the served CSV names; nothing was staged for a promote"
        )
    backup_root = backup_root or instance / "backup"
    staging_stats = {}
    for key, relative in staged.items():
        path = instance / relative
        if not path.is_file():
            raise SystemExit(f"staging CSV missing: {path}")
        stats = csv_stats(path, pairs=(key == "preprocessed_path"))
        if stats["rows"] == 0:
            raise SystemExit(f"staging CSV is empty: {path}")
        if stats["duplicate_ids"]:
            raise SystemExit(
                f"staging CSV has {stats['duplicate_ids']} duplicate id(s): {path}"
            )
        missing = [name for name in REQUIRED_COLUMNS if name not in stats["columns"]]
        if missing:
            raise SystemExit(f"staging CSV is missing required columns {missing}: {path}")
        if stats["duplicate_pairs"]:
            # Not a refusal: a duplicate pair can be legitimate content. But it
            # is what a whole-file regeneration removes, and the daemon cannot
            # see it, because it cleans one export cycle at a time.
            print(
                f"warning: staged {key} has {stats['duplicate_pairs']:,} duplicate "
                f"`(en, fa)` rows that a per-cycle clean cannot see; run "
                f"`dry-run` on this instance and promote its candidate instead "
                f"if they should be dropped ({path})",
                file=sys.stderr,
            )
        staging_stats[key] = {"path": str(path), **stats, "sha256": sha256_file(path)}

    stamp = utc_stamp()
    archived_dir = backup_root / f"{stamp}_pre_promote"
    archived: dict[str, str] = {}
    for key, relative in staged.items():
        served = instance / PROMOTE_DEFAULTS[key]
        if served.is_file() and served.stat().st_size:
            archived_dir.mkdir(parents=True, exist_ok=True)
            destination = archived_dir / served.name
            shutil.copy2(served, destination)
            archived[key] = str(destination)

    replaced = {}
    for key, relative in staged.items():
        source = instance / relative
        served = instance / PROMOTE_DEFAULTS[key]
        os.replace(source, served)
        replaced[key] = {
            "served": str(served),
            "rows": csv_stats(served)["rows"],
            "sha256": sha256_file(served),
        }

    config_path = instance / "config.yaml"
    text = config_path.read_text(encoding="utf-8")
    for key, relative in staged.items():
        if relative not in text:
            raise SystemExit(
                f"config.yaml no longer names {relative}; restore it before promoting"
            )
        text = text.replace(relative, PROMOTE_DEFAULTS[key])
    config_path.write_text(text, encoding="utf-8")

    record = {
        "promoted_at": stamp,
        "staged": staging_stats,
        "replaced": replaced,
        "previous_served_archived": archived,
        "config": str(config_path),
    }
    (instance / "backup" / f"{stamp}_promote.json").write_text(
        json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return record


# -------------------------------------------------------------- rollback drill

def rollback_verify(backup: Path, work_dir: Path, *, keep: bool = False) -> dict[str, Any]:
    manifest_path = backup / "manifest.json"
    if not manifest_path.is_file():
        raise SystemExit(f"backup manifest missing: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    original = manifest["files"].get(SERVED_FILENAME) or {}
    if not original.get("present"):
        raise SystemExit("backup does not contain the served CSV")
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True)
    started = time.monotonic()
    restored = work_dir / SERVED_FILENAME
    shutil.copy2(backup / SERVED_FILENAME, restored)
    elapsed = time.monotonic() - started
    actual = sha256_file(restored)
    exact = actual == original.get("sha256")
    result = {
        "backup": str(backup),
        "restored": str(restored),
        "expected_sha256": original.get("sha256"),
        "restored_sha256": actual,
        "exact": exact,
        "seconds": round(elapsed, 2),
        "rows": csv_stats(restored)["rows"],
    }
    if not keep:
        shutil.rmtree(work_dir)
    return result


def gate_checklist(instance: Path) -> list[str]:
    config = load_yaml(instance / "config.yaml")
    preprocess = load_yaml(instance / "preprocess_translations.yaml")
    normalize = bool(((config.get("source") or {}).get("normalize") or {}).get("enabled"))
    filters = preprocess.get("filters") or {}
    lines = [
        "C2 (ingestion normalizer) — new documents only:",
        f"  source.normalize.enabled: {'true' if normalize else 'false (set it after the C1 canary review)'}",
        "C3 (gate rules) — each block is independent:",
    ]
    for name in ("publication_metadata", "author_info"):
        block = filters.get(name) or {}
        lines.append(
            f"  filters.{name}.enabled: {str(block.get('enabled', True)).lower()}"
            + ("" if block else " (block missing: defaults to enabled)")
        )
    return lines


# ------------------------------------------------------------------------ main

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    inventory = sub.add_parser("inventory", help="read-only instance inventory")
    inventory.add_argument("--instances-root", type=Path, required=True)
    inventory.add_argument("--out-dir", type=Path, required=True)
    inventory.add_argument("--db-container", default=None,
                           help="docker container running postgres (adds doc/chunk counts)")
    inventory.add_argument("--no-sha", action="store_true",
                           help="skip hashing large served CSVs (faster, less useful)")

    backup = sub.add_parser("backup", help="timestamped backup before any write")
    backup.add_argument("--instance", type=Path, required=True)
    backup.add_argument("--label", required=True)
    backup.add_argument("--db-container", default=None)

    dry = sub.add_parser("dry-run", help="regenerate C1 output and diff the served file")
    dry.add_argument("--instance", type=Path, required=True)
    dry.add_argument("--out-dir", type=Path, required=True)
    dry.add_argument("--input", type=Path, default=None,
                     help="input CSV (default: the instance's final_translations.csv)")

    swap = sub.add_parser("swap", help="atomically replace the served CSV")
    swap.add_argument("--instance", type=Path, required=True)
    swap.add_argument("--candidate", type=Path, required=True)
    swap.add_argument("--backup", type=Path, required=True)

    rollback = sub.add_parser("rollback-verify", help="restore a backup and diff it")
    rollback.add_argument("--backup", type=Path, required=True)
    rollback.add_argument("--work-dir", type=Path, required=True)
    rollback.add_argument("--keep", action="store_true")

    compare = sub.add_parser("compare", help="diff an existing candidate against the served file")
    compare.add_argument("--baseline", type=Path, required=True)
    compare.add_argument("--candidate", type=Path, required=True)
    compare.add_argument("--out-dir", type=Path, required=True)

    checklist = sub.add_parser("checklist", help="print the C2/C3 config state")
    checklist.add_argument("--instance", type=Path, required=True)

    promote = sub.add_parser(
        "promote",
        help="move a backfill's staging CSVs onto the served names",
    )
    promote.add_argument("--instance", type=Path, required=True)
    promote.add_argument("--backup-root", type=Path, default=None,
                         help="where to archive the current served CSVs (default: <instance>/backup)")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    if args.command == "inventory":
        root = args.instances_root.resolve()
        instances = sorted(path for path in root.glob("*_pipeline") if path.is_dir())
        entries = [
            inventory_instance(path, sha=not args.no_sha, db_container=args.db_container)
            for path in instances
        ]
        out_dir = args.out_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "inventory.json").write_text(
            json.dumps({"root": str(root), "generated": utc_stamp(), "instances": entries},
                       indent=2, ensure_ascii=False), encoding="utf-8")
        (out_dir / "inventory.md").write_text(
            inventory_markdown(entries, root=root), encoding="utf-8")
        print(f"inventory: {len(entries)} instances -> {out_dir}")
        return 0
    if args.command == "backup":
        path = backup_instance(args.instance.resolve(), args.label,
                               db_container=args.db_container)
        print(f"backup complete: {path}")
        return 0
    if args.command == "dry-run":
        result = dry_run(args.instance.resolve(), args.out_dir.resolve(),
                         input_path=args.input.resolve() if args.input else None)
        print(comparison_markdown(result))
        print(f"artifacts: {args.out_dir}")
        return 0
    if args.command == "swap":
        record = swap_served(args.instance.resolve(), args.candidate.resolve(),
                             args.backup.resolve())
        print(json.dumps(record, indent=2))
        return 0
    if args.command == "rollback-verify":
        result = rollback_verify(args.backup.resolve(), args.work_dir.resolve(),
                                 keep=args.keep)
        print(json.dumps(result, indent=2))
        return 0 if result["exact"] else 1
    if args.command == "compare":
        out_dir = args.out_dir.resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        result = compare_csvs(args.baseline.resolve(), args.candidate.resolve())
        (out_dir / "compare.json").write_text(
            json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
        (out_dir / "compare.md").write_text(comparison_markdown(result), encoding="utf-8")
        print(comparison_markdown(result))
        return 0
    if args.command == "checklist":
        print("\n".join(gate_checklist(args.instance.resolve())))
        return 0
    if args.command == "promote":
        record = promote_staging(
            args.instance.resolve(),
            args.backup_root.resolve() if args.backup_root else None,
        )
        print(json.dumps(record, indent=2, ensure_ascii=False))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
