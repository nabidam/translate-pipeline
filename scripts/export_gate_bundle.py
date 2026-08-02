#!/usr/bin/env python3
"""Export a portable, read-only bundle of one or more documents' gate evidence.

Gate verdicts are never persisted: ``worker_approver`` calls
``source_gate_reason`` and keeps only ``approved=False`` plus a DEBUG log line.
So a rejection reason seen on a production box cannot be queried later -- it has
to be *replayed* from the frozen chunk-cache text using that box's config and
code revision.

This script captures exactly the inputs that make a replay reproducible on
another machine:

  * the chunk-cache JSONL (chunk identity is frozen at ingest, so this text --
    not a re-extraction -- is what the approver actually judged),
  * the DB rows (status / approved / translation-request verdict),
  * a gate replay done *here*, with this box's config and code,
  * both config files and the git revision, so a divergence can be attributed
    to data, config, or code rather than guessed at.

Read-only: opens one session, issues SELECTs, writes only under --output.

Usage on the production box:

    uv run python scripts/export_gate_bundle.py --match rpp2024-rev-nu-beams
    uv run python scripts/export_gate_bundle.py --document-id 42 --reason reference_like
    uv run python scripts/export_gate_bundle.py --all --reason-only --no-text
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
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Running ``python scripts/<name>.py`` puts ``scripts/`` on sys.path, not the
# project root. Resolve imports from the checkout so this stays a one-file CLI.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import yaml  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

import preprocess_translations as pp  # noqa: E402
from chunk_cache import cache_path, load_chunk_texts  # noqa: E402
from db_manager import DBManager  # noqa: E402
from models import Chunk, Document, TranslationRequest  # noqa: E402
from source_gate import source_gate_reason  # noqa: E402
from worker_extractor import resolve_math_protection_config  # noqa: E402

TEXT_PREVIEW = 240


def enum_value(value: Any) -> str | None:
    """Enum members and plain strings both reach here; normalize to a string."""
    if value is None:
        return None
    return getattr(value, "value", str(value))


def git_revision() -> dict[str, Any]:
    """Identify the running code. A config diff is meaningless without it."""

    def run(*args: str) -> str | None:
        try:
            out = subprocess.run(
                args,
                cwd=PROJECT_ROOT,
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return out.stdout.strip() if out.returncode == 0 else None

    return {
        "head": run("git", "rev-parse", "HEAD"),
        "branch": run("git", "rev-parse", "--abbrev-ref", "HEAD"),
        "dirty": bool(run("git", "status", "--porcelain")),
        "describe": run("git", "describe", "--always", "--dirty"),
    }


def sha256_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def load_yaml(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        return yaml.safe_load(handle) or {}


def resolve_path(value: str, config_path: Path) -> Path:
    """Config paths are relative to the config file, matching the pipeline."""
    candidate = Path(value)
    return candidate if candidate.is_absolute() else config_path.parent / candidate


def select_documents(db: DBManager, args: argparse.Namespace) -> list[dict[str, Any]]:
    with db.get_session() as session:
        query = session.query(Document)
        if args.document_id:
            query = query.filter(Document.id.in_(args.document_id))
        elif args.match:
            query = query.filter(Document.rel_path.ilike(f"%{args.match}%"))
        rows = query.order_by(Document.id).all()
        return [
            {
                "id": doc.id,
                "rel_path": doc.rel_path,
                "sha256": doc.sha256,
                "domain": doc.domain,
                "status": enum_value(doc.status),
                "quarantine_reason": doc.quarantine_reason,
                "page_count": doc.page_count,
                "created_at": doc.created_at.isoformat() if doc.created_at else None,
            }
            for doc in rows
        ]


def fetch_chunk_rows(db: DBManager, document_id: int) -> list[dict[str, Any]]:
    """DB state per chunk, plus the latest translation request verdict."""
    with db.get_session() as session:
        chunks = (
            session.query(Chunk)
            .filter(Chunk.document_id == document_id)
            .order_by(Chunk.chunk_idx)
            .all()
        )
        latest: dict[int, TranslationRequest] = {}
        chunk_ids = [chunk.id for chunk in chunks]
        if chunk_ids:
            requests = (
                session.query(TranslationRequest)
                .filter(TranslationRequest.chunk_id.in_(chunk_ids))
                .order_by(
                    TranslationRequest.chunk_id,
                    TranslationRequest.request_no.desc(),
                )
                .all()
            )
            for request in requests:
                latest.setdefault(request.chunk_id, request)
        return [
            {
                "id": chunk.id,
                "chunk_idx": chunk.chunk_idx,
                "status": enum_value(chunk.status),
                "approved": chunk.approved,
                "attempts": chunk.attempts or 0,
                "source_hash": chunk.source_hash,
                "has_fa": bool(chunk.fa_text),
                "request_status": enum_value(latest[chunk.id].status)
                if chunk.id in latest
                else None,
                "request_reason": latest[chunk.id].validation_reason
                if chunk.id in latest
                else None,
            }
            for chunk in chunks
        ]


def replay_gate(
    texts: list[str],
    gate_cfg: dict[str, Any],
    math_protection_enabled: bool,
) -> list[str | None]:
    return [
        source_gate_reason(
            text,
            gate_cfg,
            math_protection_enabled=math_protection_enabled,
        )
        for text in texts
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    selector = parser.add_mutually_exclusive_group(required=True)
    selector.add_argument(
        "--match",
        help="case-insensitive substring of documents.rel_path",
    )
    selector.add_argument(
        "--document-id",
        type=int,
        nargs="+",
        help="explicit document ids",
    )
    selector.add_argument(
        "--all",
        action="store_true",
        help="every document (use with --reason to keep the bundle small)",
    )
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--gate-config", default=None, help="defaults to the approver's configured gate config")
    parser.add_argument("--db-url", help="defaults to POSTGRES_URL from environment/.env")
    parser.add_argument("--output", help="bundle directory (default scripts/out/gate-bundle-<UTC>)")
    parser.add_argument(
        "--reason",
        action="append",
        help="keep only chunks whose replayed reason matches (repeatable)",
    )
    parser.add_argument(
        "--reason-only",
        action="store_true",
        help="drop chunks the replay accepts; keeps rejects only",
    )
    parser.add_argument(
        "--no-text",
        action="store_true",
        help="omit chunk text; export counts and previews only (loses the evidence)",
    )
    parser.add_argument("--no-archive", action="store_true", help="skip the .tar.gz")
    args = parser.parse_args()

    load_dotenv()
    db_url = args.db_url or os.getenv("POSTGRES_URL")
    if not db_url:
        print("error: set POSTGRES_URL or pass --db-url", file=sys.stderr)
        return 2

    config_path = Path(args.config).resolve()
    config = load_yaml(config_path)
    # Mirror main.py: the workers receive the `translate:` section, and the
    # approver reads its gate settings from `translate.approval.source_gate`.
    translate_cfg = config.get("translate", {})
    source_cfg = config.get("source", {})
    chunks_dir = resolve_path(
        translate_cfg.get("chunks_dir", "translate_chunks"), config_path
    )
    source_root = resolve_path(source_cfg.get("input_root", "."), config_path)

    gate_cfg_section = translate_cfg.get("approval", {}).get("source_gate", {})
    gate_config_path = Path(
        args.gate_config or gate_cfg_section.get("config", "preprocess_translations.yaml")
    )
    # The approver resolves this path against the process CWD, not against
    # config.yaml; match that so the replay uses the file prod actually read.
    if not gate_config_path.is_absolute() and not gate_config_path.is_file():
        gate_config_path = config_path.parent / gate_config_path
    gate_config_path = gate_config_path.resolve()
    gate_cfg = pp.load_config(str(gate_config_path))
    math_protection_enabled = bool(
        resolve_math_protection_config(translate_cfg).get("enabled", False)
    )

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = Path(args.output or PROJECT_ROOT / "scripts" / "out" / f"gate-bundle-{stamp}")
    (out_dir / "chunks").mkdir(parents=True, exist_ok=True)

    db = DBManager(db_url)
    documents = select_documents(db, args)
    if not documents:
        print("error: selector matched no documents", file=sys.stderr)
        return 1

    keep_reasons = set(args.reason or ())
    summary_rows: list[dict[str, Any]] = []
    per_document: list[dict[str, Any]] = []

    for doc in documents:
        cache_file = Path(cache_path(str(chunks_dir), doc["id"]))
        texts = load_chunk_texts(str(cache_file)).get(str(doc["id"]), [])
        chunk_rows = fetch_chunk_rows(db, doc["id"])
        reasons = replay_gate(texts, gate_cfg, math_protection_enabled)

        rows_by_idx = {row["chunk_idx"]: row for row in chunk_rows}
        exported: list[dict[str, Any]] = []
        reason_counts: dict[str, int] = {}
        for idx, text in enumerate(texts):
            reason = reasons[idx]
            reason_counts[reason or "ACCEPTED"] = (
                reason_counts.get(reason or "ACCEPTED", 0) + 1
            )
            if keep_reasons and reason not in keep_reasons:
                continue
            if args.reason_only and reason is None:
                continue
            row = rows_by_idx.get(idx, {})
            record = {
                "chunk_idx": idx,
                "replayed_reason": reason,
                "chars": len(text),
                "db_status": row.get("status"),
                "db_approved": row.get("approved"),
                "source_hash": row.get("source_hash"),
                "request_status": row.get("request_status"),
                "request_reason": row.get("request_reason"),
                "preview": " ".join(text.split())[:TEXT_PREVIEW],
            }
            if not args.no_text:
                record["text"] = text
            exported.append(record)
            summary_rows.append(
                {
                    "document_id": doc["id"],
                    "rel_path": doc["rel_path"],
                    **{k: v for k, v in record.items() if k != "text"},
                }
            )

        pdf_path = source_root / doc["rel_path"]
        per_document.append(
            {
                "document": doc,
                "pdf": {
                    "path": str(pdf_path),
                    "exists": pdf_path.is_file(),
                    "bytes": pdf_path.stat().st_size if pdf_path.is_file() else None,
                    "sha256_on_disk": sha256_file(pdf_path),
                    "sha256_in_db": doc["sha256"],
                },
                "cache_file": str(cache_file),
                "cache_present": cache_file.is_file(),
                "cache_chunk_count": len(texts),
                "db_chunk_count": len(chunk_rows),
                "replay_reason_counts": dict(sorted(reason_counts.items())),
                "exported_chunk_count": len(exported),
                "chunks": exported,
            }
        )
        # Ship the raw cache file too: the replay above is this box's verdict,
        # the JSONL is the input needed to reproduce any other verdict.
        if cache_file.is_file() and not args.no_text:
            shutil.copy2(cache_file, out_dir / "chunks" / cache_file.name)

    manifest = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "hostname": os.uname().nodename,
        "python": sys.version.split()[0],
        "git": git_revision(),
        "config_path": str(config_path),
        "gate_config_path": str(gate_config_path),
        "chunks_dir": str(chunks_dir),
        "source_root": str(source_root),
        "math_protection_enabled": math_protection_enabled,
        "extractor": source_cfg.get("extractor"),
        "extractor_options": source_cfg.get("extractor_options"),
        "extraction_fallback": source_cfg.get("extraction_fallback"),
        "min_chars_per_page": source_cfg.get("min_chars_per_page"),
        "chunk_max_chars": translate_cfg.get("max_chars"),
        "source_gate_enabled": gate_cfg_section.get("enabled", True),
        "approval_llm": translate_cfg.get("approval", {}).get("llm"),
        "selector": {
            "match": args.match,
            "document_id": args.document_id,
            "all": args.all,
            "reason": sorted(keep_reasons) or None,
            "reason_only": args.reason_only,
            "no_text": args.no_text,
        },
        "documents": [
            {k: v for k, v in entry.items() if k != "chunks"} for entry in per_document
        ],
    }

    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    (out_dir / "documents.json").write_text(
        json.dumps(per_document, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    shutil.copy2(config_path, out_dir / "config.snapshot.yaml")
    shutil.copy2(gate_config_path, out_dir / "gate_config.snapshot.yaml")

    if summary_rows:
        fields = list(summary_rows[0].keys())
        with (out_dir / "chunks.csv").open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            writer.writerows(summary_rows)

    archive = None
    if not args.no_archive:
        archive = out_dir.with_suffix(".tar.gz")
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(out_dir, arcname=out_dir.name)

    total_chunks = sum(entry["cache_chunk_count"] for entry in per_document)
    print(f"documents: {len(per_document)}  cache chunks: {total_chunks}  exported: {len(summary_rows)}")
    for entry in per_document:
        doc = entry["document"]
        print(f"  [{doc['id']}] {doc['rel_path']}")
        print(f"      cache={entry['cache_chunk_count']} db={entry['db_chunk_count']} exported={entry['exported_chunk_count']}")
        print(f"      replay: {entry['replay_reason_counts']}")
    print(f"\nbundle: {out_dir}")
    if archive:
        print(f"archive: {archive}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
