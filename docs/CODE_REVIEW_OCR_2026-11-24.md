# Code review: OCR ingestion and recovery

Review date: 2026-11-24.

Reviewed branch: `feat/ocr-ingest`.

Reviewed range: `ea55d7a..c293310932cee07db4c99fa45a3021af9051a35d`.

Round-two verification: **NOT PASS**. OCR-1 remains incomplete, and three
additional recovery defects were confirmed. See the
[round-two report](CODE_REVIEW_OCR_2026-11-24_ROUND_2.md) for current findings.

Fixing agent's disposition: **All four findings fixed** (one P1, three P2). Fix commits
and per-finding validation are in [Fix status](#fix-status) below; the
findings above remain verbatim as the handoff record for the reviewed
revision.

This report is a fix handoff. Source locations refer to the reviewed revision;
recheck them against the working tree before editing. The review covered these
four commits:

| Commit | Change |
|---|---|
| `c771047` | Optional OCR fallback for scanned PDFs |
| `578408e` | LLM quality gate for OCR chunks |
| `52c7afa` | Repair mode and per-document OCR chunk store |
| `c293310` | Quality gate enabled by default when OCR is enabled |

## Findings

| ID | Priority | Location | Confirmed failure | Status |
|---|---|---|---|---|
| OCR-1 | P1 | [complete_rejected_chunks.py](../scripts/complete_rejected_chunks.py), lines 219–268; especially 266–268 | Store records become `kept_repaired` before the database commits. A failed commit leaves the repair absent from the database and permanently skipped on retry. | Fixed `25dc8d4` |
| OCR-2 | P2 | [complete_rejected_chunks.py](../scripts/complete_rejected_chunks.py), lines 168–181 | Recovery excludes `COMPLETED` documents, preventing later recovery of their stored OCR rejects. | Fixed `1a6104b` |
| OCR-3 | P2 | [complete_rejected_chunks.py](../scripts/complete_rejected_chunks.py), lines 96–100 | Recovery still defaults the gate to disabled, unlike the ingester's new default. | Fixed `9728a2b` |
| OCR-4 | P2 | [ocr_client.py](../ocr_client.py), lines 73–91 | HTTPX transport errors escape as their original types, causing quarantines outside the documented retry prefix. | Fixed `02d077b` |

### OCR-1 — Failed commits strand repaired chunks

**Trigger and impact.** `run(..., apply=True)` successfully repairs a stored
reject. It replaces the document's cache file, stages a new `Chunk` row, and
writes the store record as `kept_repaired`. Only then does it call
`session.commit()`. If that commit fails, the database transaction rolls back,
but the cache and store have already changed. Future runs select only records
whose status is `rejected`, so they never insert the missing repaired chunk.
The repaired text remains on disk but cannot enter the translation pipeline
through an ordinary retry.

**Reproduction.** Use `make_env` and `FakeGate` from
[test_complete_rejected_chunks.py](../tests/test_complete_rejected_chunks.py):

1. Start with one database chunk (`existing`) and two stored rejects (`t0`, `t1`).
2. Script `t0` to repair successfully to `fixed0`; leave `t1` rejected.
3. After fixture setup, attach a SQLAlchemy `before_commit` listener to the
   session factory that raises `RuntimeError`.
4. Run the completion script with `apply=True`, catch the injected failure,
   and remove the listener.
5. Inspect the database, cache, and store, then run completion again.

Observed at the reviewed revision:

```text
Database chunks after failed commit: 1
Cache texts: ["existing", "fixed0"]
Stored t0 status: kept_repaired
Database chunks after retry: 1
```

**Required fix.** Make recovery resumable across the database, cache, and
store writes. Completion status must not claim success before the chunk row
has committed. Moving the store write after the commit is necessary but does
not by itself resolve cache-only appends left by a failed transaction.
Define how retries reconcile those partial writes while preserving the
existing mapping from `chunk_idx` to source text. A failure after the database
commit but before the store update must also be safe to retry.

**Acceptance criteria and regression coverage.** Extend the completion tests
with injected failures at the write boundaries:

- After cache replacement but before database commit, a retry recovers the
  repair exactly once; it leaves no orphan cache entry or duplicated text.
- After database commit but before store update, a retry recognizes the
  committed repair and finishes the store update without another chunk row.
- Every recovered row indexes its intended cache text and has the matching
  `source_hash`; existing rows retain their original text and indices.
- A stored record becomes `kept_repaired` only when its repaired text has a
  durable corresponding chunk row, including the existing deduplication case.

### OCR-2 — Completed documents cannot recover rejected chunks

**Trigger and impact.** The completion script selects a document by SHA and
`DocumentStatus.ACTIVE`. However,
[worker_syncer.py](../worker_syncer.py), lines 759–786, marks an active document
`COMPLETED` once all of its surviving chunks are terminal. OCR rejects have
no chunk rows, so they do not prevent this transition. An operator who tries
a stronger repair model later therefore cannot recover the rejects from an
otherwise completed document.

The script's suggested workaround does not work for this case:
[reingest_no_text_layer.py](../scripts/reingest_no_text_layer.py) selects only
`QUARANTINED` documents. It will not delete or retry a completed document.

**Reproduction.** Create the completion fixture with its active document,
cache, and two stored rejects. Change the document to `COMPLETED` and its
existing chunk to `DONE`, then run `apply=True` with the fake gate.

```text
SKIP ... no ACTIVE document row; re-ingest it instead ...
done: 0 completed, 0 still rejected, 2 skipped
Repair calls: []
```

**Required fix.** Allow recovery for both `ACTIVE` and `COMPLETED` documents.
When a new pending chunk is appended to a completed document, reactivate the
document in the same database transaction. Continue handling quarantined or
missing documents through the existing re-ingestion path. Adjust the skip
message so it describes the actual reason.

**Acceptance criteria and regression coverage.** Extend the completion tests:

- A completed document with a stored reject can receive a repaired `PENDING`
  chunk and becomes `ACTIVE`; existing translated chunks remain intact.
- A completed document remains completed if nothing is appended, including
  unsuccessful repairs and repairs already present in the corpus.
- A second run does not append duplicate rows or duplicate cache text.
- Quarantined and missing documents remain skipped.

### OCR-3 — Recovery ignores the new default gate enablement

**Trigger and impact.** The ingester now resolves gate enablement as
`qg_cfg.get("enabled", self.ocr_enabled)` in
[pdf_ingester.py](../pdf_ingester.py), line 165. The completion script still
uses `qg_cfg.get("enabled", False)`. A valid configuration such as the one
below enables repair-mode gating during ingestion but disables completion:

```yaml
source:
  ocr:
    enabled: true
    base_url: http://127.0.0.1:50005
    quality_gate:
      mode: repair
```

**Reproduction.** In the completion fixture, set `source.ocr.enabled` to
`True`, remove `quality_gate.enabled`, and retain `mode: repair`. Run a dry
run or apply pass. Both exit zero with:

```text
quality gate is disabled in this config; nothing to complete
```

**Required fix.** Resolve the default consistently with the ingester: an
omitted quality-gate enable flag follows OCR enablement, and an explicit
quality-gate value wins. A small shared resolver is an option if it avoids
future divergence. Preserve the existing reject-mode no-op and explicit-off
behavior.

**Acceptance criteria and regression coverage.** Add completion tests for:

- OCR enabled, gate enable flag omitted, repair mode: dry run lists stored
  rejects and apply attempts repairs.
- OCR disabled or omitted, gate enable flag omitted: completion stays disabled.
- OCR enabled, gate explicitly disabled: completion stays disabled.
- Gate explicitly enabled: preserve the documented explicit-value precedence
  and the existing repair/reject mode handling.

### OCR-4 — Transport errors bypass the recoverable quarantine reason

**Trigger and impact.** `ocr_pdf` promises `OcrError` for service and transport
failures, but does not wrap HTTPX exceptions from opening or reading the
stream. The ingester catches only `OcrError` in its OCR fallback. A connection
refusal therefore reaches the outer generic handler and writes
`unexpected_ingest_error: connection refused` rather than
`no_text_layer (...) [ocr_failed: ...]`.

The document is then skipped by normal discovery because its relative path
already exists in the database. The documented default re-ingest command
selects the `no_text_layer` prefix, so it does not retry this document after
the OCR service recovers.

**Reproduction.** Use a real `ocr_pdf` call with an `httpx.MockTransport`
handler that raises `httpx.ConnectError("connection refused", request=request)`.
Run it through `PdfIngesterWorker.ingest_new_pdfs` with the scan extraction
fixture and inline executor from
[test_ingest_ocr.py](../tests/test_ingest_ocr.py).

```text
Quarantine reason: unexpected_ingest_error: connection refused
Matches default retry prefix no_text_layer: False
```

**Required fix.** Convert HTTPX transport failures to `OcrError`, preserving
the cause and useful diagnostic text. Cover failures both before response
headers arrive and while the stream is being consumed. Ensure the client,
response, and uploaded file still close normally. An interrupted stream must
not produce a successful partial OCR result or cache entry.

**Acceptance criteria and regression coverage.** Extend the OCR tests:

- Connection refusal and read timeout produce `OcrError` from `ocr_pdf`.
- The same failures through ingestion quarantine with the `no_text_layer`
  prefix and an `ocr_failed` diagnostic, retaining SHA and page metadata.
- A failure after one or more page results rejects the entire OCR pass and
  does not persist partial OCR text as a successful cache entry.
- The default re-ingest selection includes these quarantines.

## Fix status

All four findings were confirmed against the working tree, then fixed on
`feat/ocr-ingest` in the recommended order (OCR-1, OCR-2, OCR-3, OCR-4),
each with its regression coverage committed alongside the fix
(`c293310..02d077b`).

| ID | Fix commit | Regression coverage |
|---|---|---|
| OCR-1 | `25dc8d4` | `test_failed_commit_retries_recover_exactly_once`, `test_failed_store_update_after_commit_is_safe_to_retry`; the test `FakeDB` now runs with `autoflush=False` like the production `DBManager` |
| OCR-2 | `1a6104b` | `test_completed_doc_reactivated_on_append`, `test_completed_doc_stays_completed_when_nothing_appended`, `test_completed_doc_stays_completed_when_repair_already_in_corpus`, `test_quarantined_document_is_skipped`, `test_missing_document_is_skipped` |
| OCR-3 | `9728a2b` | `test_omitted_gate_flag_follows_ocr_enablement`, `test_omitted_gate_flag_dry_run_lists_rejects`, `test_ocr_disabled_and_flag_omitted_stays_disabled`, `test_explicit_gate_flag_wins_over_ocr_disable` |
| OCR-4 | `02d077b` | `test_ocr_pdf_connect_error_raises_ocr_error`, `test_ocr_pdf_stream_read_error_raises_ocr_error`, `test_ingest_ocr_connect_refusal_quarantines_retriable`, `test_ingest_ocr_mid_stream_failure_rejects_whole_pass` |

### OCR-1 — fix

The completion pass follows a resumable write protocol per repaired
record:

1. The repair attempt is persisted to the store (status still
   `rejected`) **before** the chunk cache file is touched, so a crash
   between the two still leaves the repaired text findable in the store.
2. A retry reuses a previously persisted attempt that is already in the
   cache file (the orphan left by a failed commit): no new LLM call, and
   the new chunk row points at the existing cache index instead of
   appending a duplicate text.
3. The store claims `kept_repaired` only after `session.commit()`
   succeeds. The dedup path (the repaired text already has a durable
   chunk row) needs no database change and claims immediately.
4. In-run dedup additionally checks a local hash set, because the
   production `DBManager` runs with `autoflush=False` and staged rows are
   invisible to the dedup query.

Re-running the report's reproduction at the fixed revision:

```text
Database chunks after failed commit: 1
Cache texts: ["existing", "fixed0"]
Stored t0 status: rejected   (repaired_text "fixed0" + verify persisted)
Database chunks after retry: 2   (row chunk_idx 1 -> "fixed0", matching source_hash)
Cache texts after retry: ["existing", "fixed0"]   (no duplicate text)
Stored t0 status after retry: kept_repaired
Third run: 2 chunks, no new LLM call for t0, no new cache text
```

A failure injected after the database commit but before the store claim is
likewise safe: the retry finds the committed row by `source_hash` dedup and
finishes the store update without a second chunk row or cache text.

### OCR-2 — fix

The document selection is now `ACTIVE` or `COMPLETED`. Appending a new
`PENDING` chunk to a `COMPLETED` document reactivates it (`status ->
ACTIVE`) in the same transaction; dedup completions and failed repairs add
no row, so a completed document stays completed when nothing is appended.
Quarantined and missing documents remain skipped, and the skip message now
names the actual reason (`no ACTIVE or COMPLETED document row (quarantined
or missing)`) with the re-ingest pointer.

Re-running the report's reproduction at the fixed revision:

```text
Before: SKIP ... no ACTIVE document row; re-ingest it instead ...
        done: 0 completed, 0 still rejected, 2 skipped   Repair calls: []
After:  OK ... chunk 5 -> appended as chunk 1
        done: 1 completed, 1 still rejected, 0 skipped
        document: COMPLETED -> ACTIVE; chunk 0 (DONE) intact;
        chunk 1 PENDING with the fixed0 source_hash
```

### OCR-3 — fix

`resolve_gate_enabled(qg_cfg, ocr_enabled)` now lives in
`ocr_quality_gate.py` and is the single source of the default: an explicit
`enabled` value wins, an omitted (or null) flag follows OCR enablement.
Both the ingester (`pdf_ingester.py`) and
`scripts/complete_rejected_chunks.py` call it, so the defaults cannot
diverge again. The script's no-op message distinguishes "source.ocr
disabled, no explicit flag" from "gate explicitly disabled".

Re-running the report's reproduction (`source.ocr.enabled: true`, no
`quality_gate.enabled`, `mode: repair`) at the fixed revision:

```text
Before: quality gate is disabled in this config; nothing to complete
After:  dry run lists "2/2 rejected"; --apply attempts both repairs
```

Explicit-value precedence is preserved: `quality_gate.enabled: false` with
OCR on stays a no-op, and an explicit `true` proceeds to the existing
repair/reject mode handling even when OCR is off (the ingester still
refuses that combination at startup).

### OCR-4 — fix

`ocr_pdf` wraps the whole client block in `except httpx.HTTPError`
(connection refusal, upload write failure, per-line read timeout,
mid-stream socket drop) and re-raises `OcrError` with the cause chained
(`raise ... from e`). Inner `OcrError`s are not httpx errors and propagate
unchanged; the client, response, and uploaded file close normally on the
exception path; partially received page results are discarded with the
exception, so no partial OCR text can become a successful result or cache
entry.

Re-running the report's reproduction (real `ocr_pdf` over an
`httpx.MockTransport` handler raising `httpx.ConnectError`, through
`ingest_new_pdfs`) at the fixed revision:

```text
Quarantine reason: no_text_layer (0 chars over 10 pages) [ocr_failed:
  OCR transport failure against http://127.0.0.1:50005/ocr/stream:
  connection refused]
Matches default retry prefix no_text_layer: True
OCR cache entry persisted: no
  (also verified for a mid-stream ReadError after 1 of 2 page results)
```

## Validation and fix handoff

The review ran these commands at the reviewed revision:

```bash
.venv/bin/python -m pytest -q tests/test_ingest_ocr.py tests/test_ocr_quality_gate.py tests/test_complete_rejected_chunks.py
.venv/bin/python -m pytest -q
```

Results: **59 OCR tests passed** and **525 total tests passed**. All four
findings were separately reproduced with temporary local probes using real
application functions, SQLite fixtures, temporary cache/store files, a fake
repair gate, and HTTPX mock transport. Those probes printed observed states;
they were not added to the committed test suite. Live OCR/LLM endpoints and
PostgreSQL failure behavior were not exercised.

The original probe remains at `/tmp/quick_pipeline_review_probe.py` in the
review environment and can be rerun with
`.venv/bin/python /tmp/quick_pipeline_review_probe.py`. The reproductions above
describe the cases independently so the handoff does not depend on that
temporary file surviving.

Recommended implementation order: OCR-1, OCR-2, OCR-3, then OCR-4. Add the
regression coverage with each fix, rerun the targeted OCR tests, then run the
full suite. For database-sensitive tests, account for production's
`autoflush=False` session configuration in `DBManager`, rather than relying
only on the completion fixture's default autoflush behavior.

Update this report with the fixing commit and validation result for each ID.
The existing green suite does not cover the four confirmed failures.

### Post-fix validation (2026-11-24, at `02d077b`)

```bash
.venv/bin/python -m pytest -q tests/test_ingest_ocr.py tests/test_ocr_quality_gate.py tests/test_complete_rejected_chunks.py
.venv/bin/python -m pytest -q
.venv/bin/python -m ruff check ocr_client.py ocr_quality_gate.py pdf_ingester.py scripts/complete_rejected_chunks.py
```

Results: **73 OCR tests passed** (39 + 17 + 17, up from 59) and **539 total
tests passed** (up from 525); ruff clean. The four reproductions above now
show the fixed behavior, and the fix commits' regression tests keep those
boundaries covered in the suite (injected commit failure, post-commit store
write failure, COMPLETED-document recovery, omitted-flag default, and
httpx connect/read failures through the real ingester path). Live OCR/LLM
endpoints and PostgreSQL failure behavior were still not exercised; the
injected failures simulate the SQLAlchemy commit and httpx transport
boundaries on the SQLite fixtures.
