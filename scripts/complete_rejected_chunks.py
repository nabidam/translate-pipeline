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
- A run is resumable: the store claims `kept_repaired` only after the
  database commit succeeds. If a commit fails after the chunk cache file
  was rewritten, the store still says `rejected` (with the repair attempt
  persisted) and the retry reuses the exact cached text — no new LLM call,
  no duplicate cache text, no duplicate chunk row.
- COMPLETED documents are recoverable: appending a new PENDING chunk
  reactivates the document (status -> ACTIVE) in the same transaction.
  If nothing is appended (all repairs still fail, or the repaired text
  already has a chunk row), a completed document stays completed.
- Documents that were fully rejected (quarantined, no ACTIVE or COMPLETED
  row) are skipped: they must be re-ingested with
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
from ocr_quality_gate import OcrQualityGate, resolve_gate_enabled  # noqa: E402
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
    ocr_enabled = bool(ocr_cfg.get("enabled", False))
    # Same default as the ingester: an omitted gate flag follows OCR
    # enablement; an explicit value wins.
    if not resolve_gate_enabled(qg_cfg, ocr_enabled):
        if ocr_enabled:
            print(
                "quality gate is explicitly disabled in this config; "
                "nothing to complete"
            )
        else:
            print(
                "source.ocr is disabled and no explicit quality-gate "
                "enablement; nothing to complete"
            )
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
            # A partially rejected document's surviving chunks can all
            # reach terminal state, at which point worker_syncer marks the
            # document COMPLETED — the stored rejects do not prevent that.
            # COMPLETED documents are recoverable here; appending a new
            # PENDING chunk reactivates them (see below).
            doc = (
                session.query(Document)
                .filter(
                    Document.sha256 == sha,
                    Document.status.in_(
                        [DocumentStatus.ACTIVE, DocumentStatus.COMPLETED]
                    ),
                )
                .first()
            )
            if doc is None:
                skipped += len(rejected)
                rel = next((r.get("rel_path") for r in records if r.get("rel_path")), "?")
                print(
                    f"  SKIP  {sha[:12]}  {rel} — no ACTIVE or COMPLETED document "
                    "row (quarantined or missing); re-ingest it instead "
                    "(scripts/reingest_no_text_layer.py "
                    "--reason-prefix ocr_quality_gate)"
                )
                continue

            cache_file = cache_path(chunks_dir, doc.id)
            texts = load_chunk_texts(cache_file).get(str(doc.id))
            if texts is None:
                skipped += len(rejected)
                rel = next(
                    (r.get("rel_path") for r in records if r.get("rel_path")), "?"
                )
                print(
                    f"  SKIP  {sha[:12]}  {rel} — chunk cache file {cache_file} "
                    "missing; investigate before completing"
                )
                continue
            texts = list(texts)

            # Rows staged earlier in this run are not visible to the dedup
            # query below (DBManager runs with autoflush=False), so dedup
            # within the run against a local set as well.
            staged_hashes = set()
            # Records whose chunk rows were staged but not yet committed:
            # the store may claim them only after session.commit().
            pending_kept = []
            for r in rejected:
                rel_path = r.get("rel_path", f"store:{sha[:12]}")
                idx = r["chunk_idx"]
                # A previous run may have appended this record's repair to
                # the cache file but failed the database commit; the store
                # still says "rejected". Reuse that exact text — a fresh LLM
                # attempt would orphan the cached entry and could produce a
                # different repair.
                prev = r.get("repaired_text")
                if isinstance(prev, str) and prev in texts:
                    ok, fixed, verdict, reason = True, prev, r.get("verify"), None
                else:
                    ok, fixed, verdict, reason = gate.try_repair(
                        rel_path, idx, r["text"]
                    )
                if not ok:
                    still_rejected += 1
                    r["reject_reason"] = reason
                    if fixed is not None:
                        r["repaired_text"] = fixed
                    if verdict is not None:
                        r["verify"] = verdict
                    r["reprocessed_at"] = now
                    # A failed attempt claims nothing; persisting it before
                    # the (unaffected) commit is safe.
                    gate.upsert_store(sha, [r])
                    print(
                        f"  STILL {sha[:12]}  {rel_path} chunk {idx} — {reason}"
                    )
                    continue

                source_hash = en_dedup_hash(fixed)
                in_run = source_hash in staged_hashes
                already = (
                    session.query(Chunk)
                    .filter(
                        Chunk.document_id == doc.id,
                        Chunk.source_hash == source_hash,
                    )
                    .count()
                )
                if in_run or already:
                    # The repaired text already has a durable chunk row
                    # (staged in this run or by an earlier one), so the
                    # claim is valid without any database change.
                    completed += 1
                    r["status"] = "kept_repaired"
                    r["final_text"] = fixed
                    r["repaired_text"] = fixed
                    if verdict is not None:
                        r["verify"] = verdict
                    r["reject_reason"] = None
                    r["reprocessed_at"] = now
                    gate.upsert_store(sha, [r])
                    print(
                        f"  OK    {sha[:12]} chunk {idx} — already in corpus (dedup)"
                    )
                    continue

                if fixed in texts:
                    # Orphaned cache entry left by a failed commit: point
                    # the new row at it instead of appending a duplicate.
                    new_idx = texts.index(fixed)
                    append_new = False
                else:
                    texts.append(fixed)
                    new_idx = len(texts) - 1
                    append_new = True

                # Persist the attempt to the store BEFORE the cache file is
                # touched, so a crash between the two still leaves the
                # repaired text findable in the store. The status stays
                # "rejected" until the chunk row has committed.
                r["repaired_text"] = fixed
                if verdict is not None:
                    r["verify"] = verdict
                r["reprocessed_at"] = now
                gate.upsert_store(sha, [r])
                if append_new:
                    tmp = cache_file + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        f.write(
                            json.dumps(
                                {"corpus_id": str(doc.id), "chunks": texts},
                                ensure_ascii=False,
                            )
                            + "\n"
                        )
                    os.replace(tmp, cache_file)
                session.add(
                    Chunk(
                        document_id=doc.id,
                        chunk_idx=new_idx,
                        domain=doc.domain,
                        subfield=doc.subfield,
                        status=ChunkStatus.PENDING,
                        attempts=0,
                        source_hash=source_hash,
                    )
                )
                staged_hashes.add(source_hash)
                pending_kept.append(r)
                print(
                    f"  OK    {sha[:12]}  {rel_path} chunk {idx} "
                    f"-> appended as chunk {new_idx}"
                )

            # A new PENDING chunk means the document has work again; a
            # COMPLETED document must be reactivated in the same
            # transaction or the submitter will never pick the chunk up.
            # (Dedup completions add no row and leave the status alone.)
            if pending_kept and doc.status == DocumentStatus.COMPLETED:
                doc.status = DocumentStatus.ACTIVE
            session.commit()

            # The chunk rows are durable now; only then may the store claim
            # success for the appended chunks.
            if pending_kept:
                for r in pending_kept:
                    r["status"] = "kept_repaired"
                    r["final_text"] = r["repaired_text"]
                    r["reject_reason"] = None
                gate.upsert_store(sha, pending_kept)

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
