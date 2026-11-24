# Code review: OCR recovery — round 2

Review date: 2026-11-24.

Reviewed branch: `feat/ocr-ingest`.

Reviewed range: `c293310..d7ec76eec95f077334e1808b6a457bd495664cd0`.

Previous report: [OCR ingestion and recovery](CODE_REVIEW_OCR_2026-11-24.md).

Latest verification: [round three](CODE_REVIEW_OCR_2026-11-24_ROUND_3.md)
is **PASS** at `e044064`, after independent verification of the remaining P1
fix `69cb20b`.

Disposition: **NOT PASS.** OCR-2, OCR-3, and OCR-4 are resolved for their
reported cases. OCR-1 is incomplete in the in-run dedup path, and the recovery
rewrite introduces three additional defects. Four additional local regression
probes fail despite the existing suite passing.

Fixing agent's status: **All four findings fixed** (one P1, three P2). Fix
commit and per-finding validation are in [Fix status](#fix-status) below;
the findings above remain verbatim as the handoff record for the reviewed
revision.

## Previous findings

| ID | Round-two result |
|---|---|
| OCR-1 | Partial. Single-repair commit failure and post-commit store failure recover correctly. In-run duplicates are still marked complete before commit; see OCR-R2-2. |
| OCR-2 | Resolved. Completed documents accept repairs and reactivate in the same transaction; unsuccessful repairs and durable dedup leave them completed. |
| OCR-3 | Resolved. Both callers share the enablement resolver and honor explicit flags and the OCR default. |
| OCR-4 | Resolved. Connect and mid-stream read failures become `OcrError`, retain the retryable quarantine reason, and do not create partial OCR cache entries. |

All locations below refer to the reviewed revision of
[complete_rejected_chunks.py](../scripts/complete_rejected_chunks.py).

## OCR-R2-1 — P1: Cached repair text bypasses validation

**Location:** lines 244–246.

The retry shortcut treats any stored `repaired_text` found in the document's
cache as a successful repair. It does not require a clean verifier verdict or
unchanged math. The store also retains unsuccessful attempts, including
`repair_touched_math`, `repair_verify_dirty`, and `verify_unavailable`. A
sibling's cached text does not prove this attempt passed for the original
source chunk.

**Reproduction:** give the fixture a durable cached chunk containing
`same prose $$x=2$$` and its matching source hash. Store a rejected record with
original text `same prose $$x=1$$`, repaired text `same prose $$x=2$$`, reason
`repair_touched_math`, and no verifier verdict. Configure the fake repair gate
to reject that math-changing attempt, then run completion with `apply=True`.

**Actual:** the gate is never called. The record becomes `kept_repaired`, its
final text contains `$$x=2$$`, and its rejection reason is cleared.

**Required fix:** distinguish an accepted repair awaiting commit from an
unsuccessful attempt. Reuse cached text only with evidence that it passed
verification and math invariance for this original text. Otherwise retain the
rejection or run the repair/verification flow again. Checking rejection reasons
alone is insufficient: successful pre-commit attempts currently retain their
previous rejection reason while awaiting commit.

**Acceptance tests:** cached attempts rejected for changed math, dirty
verification, or unavailable verification must not become kept through cache
membership alone. Keep the passing no-new-LLM-call retry case for a genuinely
validated repair after a failed commit.

## OCR-R2-2 — P2: Staged dedup is marked complete before commit

**Location:** lines 277–289.

The branch combines `in_run` and `already`. The former is only a staged row;
the latter is a durable database row. Both immediately persist `kept_repaired`.
Calling a staged row durable in the comment does not make the write safe.

**Reproduction:** repair both fixture rejects (`t0`, `t1`) to the same new text
and inject a SQLAlchemy `before_commit` failure. After rollback:

```text
Database chunks: 1 (only the original chunk)
Stored t0 status: rejected
Stored t1 status: kept_repaired
Durable row for the repaired text: absent
```

This violates OCR-1's requirement that completion implies a durable matching
row. The first record remains recoverable on retry; this case does not prove
permanent loss of the shared text.

**Required fix:** separate durable dedup from staged dedup. In-run duplicates
must retain a validated pending attempt and join the post-commit store update.
Only matches against already committed rows can be completed immediately.

**Acceptance tests:** after a failed commit, neither duplicate may be marked
complete. Retry must produce one durable row, one repair cache entry, and two
completed store records. Also cover a post-commit store failure for this case.

## OCR-R2-3 — P2: Cache membership does not prove an unused chunk index

**Location:** lines 295–299 and 325–334.

If hash dedup finds no row but the text is cached, the code assumes an orphan
and inserts at `texts.index(fixed)`. That index can already have a durable row
whose `source_hash` is null. Null hashes are allowed by the model and handled
elsewhere in the pipeline; a missing hash does not imply a missing row.

**Reproduction:** set the fixture's existing chunk's hash to `None`, retain
cached text `existing`, and repair a reject successfully to `existing`.

**Actual:** the script inserts at occupied chunk index 0, then fails on commit:

```text
IntegrityError: UNIQUE constraint failed: chunks.document_id, chunks.chunk_idx
```

Retries repeat the conflict and can roll back other repairs in the same pass.

**Required fix:** check database occupancy before using a cached index as an
orphan. Reconcile a matching durable row with a missing hash through verified
source-text comparison/backfill or another safe policy. Diagnose inconsistent
cache/row mappings instead of blindly inserting at an occupied index.

**Acceptance tests:** a missing-hash existing-row fixture must preserve its
text/index, avoid a uniqueness violation, and be safe to retry. Recovery of
genuinely orphaned cache entries must continue working.

## OCR-R2-4 — P3: New repairs are omitted from the completion count

**Location:** lines 353–358 and 360–362.

The rewrite removed the increment for newly appended repairs. `completed` is
incremented only in the dedup branch.

**Reproduction:** repair `t0` to `fixed0` and leave `t1` rejected. The database
gains a chunk and an `OK` line is printed, but the summary is:

```text
done: 0 completed, 1 still rejected, 0 skipped
```

**Required fix:** count newly appended repairs after commit and their
successful completion update, alongside durable dedup completions.

**Acceptance tests:** assert one successful append reports one completion and
mixed append/dedup/reject cases report correct totals.

## Fix status

All four findings were confirmed (the four probes at
`/tmp/test_ocr_review_round2.py` fail at the reviewed revision) and fixed on
`feat/ocr-ingest` in one commit, `89555f7` — the four changes sit in the same
per-record branch of the completion loop, so they are not separable without
intermediate red states.

| ID | Fix commit | Regression coverage |
|---|---|---|
| OCR-R2-1 | `89555f7` | `test_failed_attempt_in_cache_is_not_reused` (parametrized: touched-math, dirty-verify, verify-unavailable) |
| OCR-R2-2 | `89555f7` | `test_in_run_duplicate_survives_failed_commit`, `test_in_run_duplicate_survives_failed_store_claim` |
| OCR-R2-3 | `89555f7` | `test_missing_hash_occupant_is_backfilled_not_reinserted` |
| OCR-R2-4 | `89555f7` | `test_summary_counts_appended_repairs`, `test_summary_counts_mixed_append_and_dedup`, plus the summary assertion in `test_in_run_duplicate_survives_failed_commit` |

### OCR-R2-1 — fix

Cached-text reuse now requires evidence the attempt passed for this original
text: a **clean verifier verdict stored with the attempt**. `try_repair`
enforces math-span invariance before the verifier, so a clean verdict
implies untouched math as well. Failed attempts (touched math, dirty
verdict, unavailable verifier) never carry a clean verdict and are re-run;
a sibling's cached text no longer validates them. The passing no-new-LLM
retry case for a genuinely validated repair after a failed commit is
preserved (`test_failed_commit_retries_recover_exactly_once` still asserts
the retry makes no repair call).

Re-running the report's reproduction at the fixed revision:

```text
Gate calls: [("b.pdf", 5, "same prose $$x=1$$")]   (flow re-run, not skipped)
Stored record: rejected, reject_reason repair_touched_math, final_text None
Database chunks: 1   (no row for the invalid text)
```

### OCR-R2-2 — fix

The dedup branch is split. `already` (a row committed before this run) keeps
the immediate claim. `in_run` (a sibling's staged row) now persists the
validated attempt with status still `rejected` and joins the post-commit
store update — the shared row is not durable until the commit, so neither
record of a duplicate pair can be claimed before it.

Re-running the report's reproduction at the fixed revision:

```text
After failed commit:
  Database chunks: 1 (only the original chunk)
  Stored t0 status: rejected   (repaired_text "shared", clean verify persisted)
  Stored t1 status: rejected   (repaired_text "shared", clean verify persisted)
After retry:
  Database chunks: 2   (one durable row for "shared", matching source_hash)
  Cache texts: ["existing", "shared"]   (one cache entry)
  Stored t0/t1 status: kept_repaired   (two completed records)
  Retry LLM calls: none
```

The post-commit store failure is covered for this case as well: both claims
are lost, the retry finds the committed row by `source_hash` dedup for both
records, and finishes the store without a second row or cache text.

### OCR-R2-3 — fix

Before a cached index is used as an orphan, database occupancy of that index
is checked. An occupant is the row for this text — the cache file is the
pipeline's source of truth for chunk text, and workers read text by index —
so the record is claimed as durable dedup and the row's missing (or stale)
`source_hash` is backfilled in the same transaction (best-effort enrichment;
a stale non-null hash is logged as a `WARN` diagnostic). No insert is ever
made at an occupied index.

Re-running the report's reproduction at the fixed revision:

```text
Exit: 0   (no IntegrityError)
Existing chunk: index 0 and text "existing" preserved
Existing chunk source_hash: backfilled to en_dedup_hash("existing")
Stored t0 status: kept_repaired
Second run: 1 chunk, hash intact, safe to retry
```

Genuinely orphaned cache entries (no occupant) still recover through the
original round-1 path (`test_failed_commit_retries_recover_exactly_once`).

### OCR-R2-4 — fix

`completed` is incremented for `pending_kept` (new appends and in-run
duplicates) after the commit and the store claim succeed, alongside the
immediate durable-dedup completions.

Re-running the report's reproduction at the fixed revision:

```text
done: 1 completed, 1 still rejected, 0 skipped
```

## Validation and handoff

| Check | Result |
|---|---|
| Targeted OCR suite | **73 passed** |
| Full repository suite | **539 passed** |
| Additional round-two probes | **4 failed**, one per finding above |
| `git diff --check c293310..HEAD` | Passed |

The additional probes use real completion code, SQLAlchemy/SQLite models,
temporary files, the existing fake repair gate, and `autoflush=False` sessions.
Commit failure is injected at SQLAlchemy's `before_commit` event. Live OCR/LLM
endpoints and PostgreSQL failure behavior were not exercised. Ruff was not
available in the active project environment, so the fixing agent's lint result
is not independently claimed here.

The additional tests remain at `/tmp/test_ocr_review_round2.py`:

```bash
.venv/bin/python -m pytest -q /tmp/test_ocr_review_round2.py
```

The reproductions above allow recreation if that temporary file is unavailable.
Add the regressions to the repository with the fixes. Address OCR-R2-1 first,
then OCR-R2-2 and OCR-R2-3, followed by OCR-R2-4. Rerun targeted and full suites
before marking this review PASS.

### Post-fix validation (2026-11-24, at `89555f7`)

```bash
.venv/bin/python -m pytest -q /tmp/test_ocr_review_round2.py
.venv/bin/python -m pytest -q tests/test_ingest_ocr.py tests/test_ocr_quality_gate.py tests/test_complete_rejected_chunks.py
.venv/bin/python -m pytest -q
.venv/bin/python -m ruff check scripts/complete_rejected_chunks.py tests/test_complete_rejected_chunks.py
```

Results: **all 4 round-two probes passed**, **81 OCR tests passed**
(39 + 17 + 25, up from 73) and **547 total tests passed** (up from 539);
ruff clean on the changed files. The regressions are in the repository
suite (see the Fix status table), and the four reproductions above now
show the fixed behavior. Live OCR/LLM endpoints and PostgreSQL failure
behavior were still not exercised.
