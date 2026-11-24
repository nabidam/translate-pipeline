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
  database commit succeeds (a record whose row is merely staged in this
  run, e.g. an in-run duplicate, waits for the commit too). If a commit
  fails after the chunk cache file was rewritten, the store still says
  `rejected` (with the repair attempt persisted) and the retry reuses the
  exact cached text — no new LLM call, no duplicate cache text, no
  duplicate chunk row. Reuse requires a clean verifier verdict stored with
  the CURRENT attempt (repaired text and verdict are recorded as one unit:
  a new attempt — successful or not — replaces or clears both, so a stale
  clean verdict can never validate a different repaired text) plus a
  re-check of math-span invariance against the original text; failed
  attempts (touched math, dirty verdict, unavailable verifier) are re-run
  instead.
- Two rejects that repair to the same text share one chunk row and one
  cache entry; both store records are completed after the commit.
- A cached text whose chunk index is occupied by a committed row with a
  missing (or stale) source hash is reconciled by backfilling that row's
  hash, never by inserting a duplicate index.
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
from ocr_quality_gate import (  # noqa: E402
    MATH_SPAN_RE,
    OcrQualityGate,
    resolve_gate_enabled,
)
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
                # different repair. Reuse requires evidence the attempt
                # passed for THIS original text: a clean verifier verdict
                # stored with the CURRENT attempt (a failed attempt clears
                # it, so a stale verdict from an older attempt can never
                # validate a different repaired text), plus a re-check of
                # math-span invariance against the original text (defense
                # in depth: the gate enforced it when the verdict was
                # produced, and a corrupted store must not be trusted).
                prev = r.get("repaired_text")
                prev_verify = r.get("verify")
                if (
                    isinstance(prev, str)
                    and prev in texts
                    and isinstance(prev_verify, dict)
                    and prev_verify.get("clean") is True
                    and MATH_SPAN_RE.findall(r["text"])
                    == MATH_SPAN_RE.findall(prev)
                ):
                    ok, fixed, verdict, reason = True, prev, prev_verify, None
                else:
                    ok, fixed, verdict, reason = gate.try_repair(
                        rel_path, idx, r["text"]
                    )
                if not ok:
                    still_rejected += 1
                    r["reject_reason"] = reason
                    # A new attempt REPLACES the previous one: repaired text
                    # and its verdict are one unit. Set (or CLEAR) both —
                    # when the new verdict is None, an older clean verdict
                    # must not survive, or it would validate this attempt's
                    # text on a later retry.
                    if fixed is not None:
                        r["repaired_text"] = fixed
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
                if in_run:
                    # A sibling record in this run already owns a staged row
                    # for this exact text: no new row, no new cache text.
                    # The shared row is not durable until the commit, so the
                    # claim must wait for it — a failed commit rolls the row
                    # back and both records stay recoverable.
                    r["repaired_text"] = fixed
                    r["verify"] = verdict
                    r["reprocessed_at"] = now
                    gate.upsert_store(sha, [r])
                    pending_kept.append(r)
                    print(
                        f"  OK    {sha[:12]} chunk {idx} — duplicate of an "
                        "earlier chunk in this run (awaiting commit)"
                    )
                    continue
                if already:
                    # Durable dedup: the repaired text already has a chunk
                    # row committed before this run, so the claim is valid
                    # without any database change.
                    completed += 1
                    r["status"] = "kept_repaired"
                    r["final_text"] = fixed
                    r["repaired_text"] = fixed
                    r["verify"] = verdict
                    r["reject_reason"] = None
                    r["reprocessed_at"] = now
                    gate.upsert_store(sha, [r])
                    print(
                        f"  OK    {sha[:12]} chunk {idx} — already in corpus (dedup)"
                    )
                    continue

                if fixed in texts:
                    # The text is already in the cache file, but that does
                    # not prove the cache index is free: a committed row may
                    # occupy it with a missing or stale source_hash (null
                    # hashes are allowed by the model), which the hash query
                    # above would not match. Check occupancy first.
                    new_idx = texts.index(fixed)
                    occupant = (
                        session.query(Chunk)
                        .filter(
                            Chunk.document_id == doc.id,
                            Chunk.chunk_idx == new_idx,
                        )
                        .first()
                    )
                    if occupant is not None:
                        # The cache file is the pipeline's source of truth
                        # for chunk text (workers read text by index), so
                        # this committed row is the row for this text.
                        # Reconcile by backfilling its hash instead of
                        # inserting a duplicate index. The row was durable
                        # before this run, so the claim may be immediate;
                        # the backfill is best-effort enrichment.
                        if occupant.source_hash is not None:
                            print(
                                f"  WARN  {sha[:12]} chunk {new_idx} carries "
                                f"hash {occupant.source_hash[:12]} but its "
                                f"cache text matches this repair — backfilling "
                                f"{source_hash[:12]}"
                            )
                        occupant.source_hash = source_hash
                        completed += 1
                        r["status"] = "kept_repaired"
                        r["final_text"] = fixed
                        r["repaired_text"] = fixed
                        r["verify"] = verdict
                        r["reject_reason"] = None
                        r["reprocessed_at"] = now
                        gate.upsert_store(sha, [r])
                        print(
                            f"  OK    {sha[:12]} chunk {idx} — text matches "
                            f"existing chunk {new_idx} (hash backfilled)"
                        )
                        continue
                    # Genuine orphan from a failed commit: point the new row
                    # at the cached index instead of appending a duplicate.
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
                action = "appended" if append_new else "reused cached entry for"
                print(
                    f"  OK    {sha[:12]}  {rel_path} chunk {idx} "
                    f"-> {action} chunk {new_idx}"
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
                # Count the append/in-run duplicates now that the rows are
                # durable and the store claim has been written.
                completed += len(pending_kept)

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
