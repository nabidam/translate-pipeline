#!/usr/bin/env python3
"""Complete previously rejected OCR chunks without re-running OCR.

The OCR quality gate (`source.ocr.quality_gate`) persists every gated chunk
of every OCR'd document to `<chunks_dir>/ocr_store/<sha256>.jsonl`: the FULL
original OCR text, status, every judge verdict, and (in repair mode) the
repair attempt plus the verifier's verdict. Rejected chunks are kept there,
so a stronger repairer/verifier configuration (a better model, a better
prompt, a future placeholder-math design) can complete them later.

This script re-runs ONLY the repair stage of the CURRENT quality-gate
config (repair -> math-span invariance -> verify) over every stored
rejected chunk, and — with --apply — appends the chunks that now pass to
their document (chunk cache file + a new `chunks` row, status PENDING, at
the next chunk index). Chunks that still fail get their new verdict and
repair attempt written back to the store, so each run iterates forward.

Notes:
- Documents that were fully rejected (quarantined, no ACTIVE row) are
  skipped: they must be re-ingested with
  `scripts/reingest_no_text_layer.py --reason-prefix ocr_quality_gate`,
  which re-runs the whole gate from the cached OCR text.
- Appended chunks land at the END of the document's chunk list (their
  original split position is not reconstructable once siblings were
  dropped); translation is per-chunk, so order is not load-bearing.
- Dry run by default: lists stored rejects, no LLM calls, no writes.
  --apply runs the LLM repair stage (Qwen @40000 is ~40 s/chunk) and
  writes.

Usage:
    python scripts/complete_rejected_chunks.py            # dry run
    python scripts/complete_rejected_chunks.py --apply
    python scripts/complete_rejected_chunks.py --sha 9f2c... --apply
"""

import argparse
import json
import os
import sys
from datetime import datetime, timezone

import yaml
from dotenv import load_dotenv

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from chunk_cache import cache_path, load_chunk_texts  # noqa: E402
from db_manager import DBManager  # noqa: E402
from models import Chunk, ChunkStatus, Document, DocumentStatus  # noqa: E402
from ocr_quality_gate import OcrQualityGate  # noqa: E402
from source_gate import en_dedup_hash  # noqa: E402


def load_cfg(path):
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def _llm_section(cfg, name):
    section = cfg.get(name, {}) or {}
    if not section:
        raise SystemExit(f"LLM section '{name}' not found in the config")
    return section


def _store_dir_for(cfg, qg_cfg):
    value = qg_cfg.get("store_dir", None)
    if value is None:
        return os.path.join(cfg.get("chunks_dir", "translate_chunks"), "ocr_store")
    return str(value).strip()


def load_store(store_dir, sha_filter):
    """List (sha, path, records) for every store file, sorted by sha."""
    if not os.path.isdir(store_dir):
        return []
    out = []
    for name in sorted(os.listdir(store_dir)):
        if not name.endswith(".jsonl"):
            continue
        sha = name[: -len(".jsonl")]
        if sha_filter and sha not in sha_filter:
            continue
        records = []
        with open(os.path.join(store_dir, name), "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    records.append(json.loads(line))
        out.append((sha, os.path.join(store_dir, name), records))
    return out


def run(cfg, db, apply=False, sha_filter=None):
    """Drive the completion pass. Returns a process exit code."""
    ocr_cfg = (cfg.get("source", {}) or {}).get("ocr", {}) or {}
    qg_cfg = ocr_cfg.get("quality_gate", {}) or {}
    if not qg_cfg.get("enabled", False):
        print("quality gate is disabled in this config; nothing to complete")
        return 0
    if str(qg_cfg.get("mode", "reject")).strip().lower() != "repair":
        print(
            "quality gate mode is 'reject' — rejected chunks are dropped on "
            "purpose. Set source.ocr.quality_gate.mode: repair (with "
            "repair_config / verify_config) to complete them."
        )
        return 0

    store_dir = _store_dir_for(cfg, qg_cfg)
    if not store_dir:
        print("quality gate store is disabled (store_dir: ''); nothing to complete")
        return 0
    store = load_store(store_dir, set(sha_filter) if sha_filter else None)
    if not store:
        print(f"no stored chunks found in {store_dir}")
        return 0

    n_rejected_total = sum(
        1 for _, _, records in store for r in records if r.get("status") == "rejected"
    )
    if n_rejected_total == 0:
        print(f"no rejected chunks in {store_dir}; nothing to do")
        return 0

    if not apply:
        print(f"stored documents with rejected chunks in {store_dir}:")
        for sha, _path, records in store:
            rejected = [r for r in records if r.get("status") == "rejected"]
            if not rejected:
                continue
            rel = next((r.get("rel_path") for r in records if r.get("rel_path")), "?")
            reasons = {}
            for r in rejected:
                reasons[r.get("reject_reason", "?")] = reasons.get(r.get("reject_reason", "?"), 0) + 1
            print(
                f"  {sha[:12]}  {rel}  — {len(rejected)}/{len(records)} "
                f"rejected  {reasons}"
            )
        print(
            f"\n{n_rejected_total} rejected chunk(s) stored. DRY RUN — no LLM "
            "calls, nothing written. Re-run with --apply to attempt repairs."
        )
        return 0

    gate = OcrQualityGate(
        _llm_section(cfg, str(qg_cfg.get("config", "local_gemma"))),
        workers=int(qg_cfg.get("workers", 8)),
        reject_log=str(qg_cfg.get("reject_log", "ocr_gate_rejects.jsonl")),
        mode="repair",
        repair_cfg=_llm_section(cfg, str(qg_cfg.get("repair_config", "local_qwen"))),
        verify_cfg=_llm_section(
            cfg,
            str(qg_cfg.get("verify_config", "")).strip()
            or str(qg_cfg.get("repair_config", "local_qwen")),
        ),
        store_dir=store_dir,
    )
    # The chunks are already judged dirty (that verdict is in the store);
    # only the repair stage is re-run.
    chunks_dir = cfg.get("chunks_dir", "translate_chunks")
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    completed = still_rejected = skipped = 0
    for sha, _path, records in store:
        rejected = [r for r in records if r.get("status") == "rejected"]
        if not rejected:
            continue
        with db.get_session() as session:
            doc = (
                session.query(Document)
                .filter(Document.sha256 == sha, Document.status == DocumentStatus.ACTIVE)
                .first()
            )
            if doc is None:
                skipped += len(rejected)
                rel = next((r.get("rel_path") for r in records if r.get("rel_path")), "?")
                print(
                    f"  SKIP  {sha[:12]}  {rel} — no ACTIVE document row; re-ingest "
                    "it instead (scripts/reingest_no_text_layer.py "
                    "--reason-prefix ocr_quality_gate)"
                )
                continue

            changed = []
            for r in rejected:
                rel_path = r.get("rel_path", f"store:{sha[:12]}")
                idx = r["chunk_idx"]
                ok, fixed, verdict, reason = gate.try_repair(rel_path, idx, r["text"])
                if ok:
                    source_hash = en_dedup_hash(fixed)
                    already = (
                        session.query(Chunk)
                        .filter(
                            Chunk.document_id == doc.id,
                            Chunk.source_hash == source_hash,
                        )
                        .count()
                    )
                    if already:
                        completed += 1
                        r["status"] = "kept_repaired"
                        r["final_text"] = fixed
                        r["repaired_text"] = fixed
                        r["verify"] = verdict
                        r["reject_reason"] = None
                        r["reprocessed_at"] = now
                        changed.append(r)
                        print(f"  OK    {sha[:12]} chunk {idx} — already in corpus (dedup)")
                        continue
                    texts = load_chunk_texts(cache_path(chunks_dir, doc.id)).get(
                        str(doc.id)
                    )
                    if texts is None:
                        skipped += 1
                        print(
                            f"  SKIP  {sha[:12]} chunk {idx} — chunk cache file "
                            "missing; investigate before appending"
                        )
                        continue
                    texts.append(fixed)
                    tmp = cache_path(chunks_dir, doc.id) + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        f.write(
                            json.dumps(
                                {"corpus_id": str(doc.id), "chunks": texts},
                                ensure_ascii=False,
                            )
                            + "\n"
                        )
                    os.replace(tmp, cache_path(chunks_dir, doc.id))
                    session.add(
                        Chunk(
                            document_id=doc.id,
                            chunk_idx=len(texts) - 1,
                            domain=doc.domain,
                            subfield=doc.subfield,
                            status=ChunkStatus.PENDING,
                            attempts=0,
                            source_hash=source_hash,
                        )
                    )
                    completed += 1
                    r["status"] = "kept_repaired"
                    r["final_text"] = fixed
                    r["repaired_text"] = fixed
                    r["verify"] = verdict
                    r["reject_reason"] = None
                    r["reprocessed_at"] = now
                    changed.append(r)
                    print(
                        f"  OK    {sha[:12]}  {r.get('rel_path', '?')} chunk {idx} "
                        f"-> appended as chunk {len(texts) - 1}"
                    )
                else:
                    still_rejected += 1
                    r["reject_reason"] = reason
                    if fixed is not None:
                        r["repaired_text"] = fixed
                    if verdict is not None:
                        r["verify"] = verdict
                    r["reprocessed_at"] = now
                    changed.append(r)
                    print(
                        f"  STILL {sha[:12]}  {r.get('rel_path', '?')} chunk {idx} "
                        f"— {reason}"
                    )
            if changed:
                gate.upsert_store(sha, changed)
            session.commit()

    print(
        f"\ndone: {completed} completed, {still_rejected} still rejected, "
        f"{skipped} skipped"
    )
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument(
        "--sha",
        action="append",
        default=None,
        help="only process this document sha256 (repeatable)",
    )
    parser.add_argument("--apply", action="store_true",
                        help="run the LLM repair stage and write (default: dry run)")
    args = parser.parse_args()

    load_dotenv()
    db_url = os.getenv(
        "POSTGRES_URL", "postgresql://user:pass@localhost:5432/quick_pipeline_db"
    )
    print(f"database: {db_url.split('@')[-1]}")
    cfg = load_cfg(args.config)
    db = DBManager(db_url)
    return run(cfg, db, apply=args.apply, sha_filter=args.sha)


if __name__ == "__main__":
    raise SystemExit(main())
