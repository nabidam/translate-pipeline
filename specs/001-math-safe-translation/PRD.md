---
status: gate-passed
---

# Product Requirements: Math-Safe Scientific Translation

## 1. Product summary

The existing PDF-to-Persian pipeline must translate scientific prose while preserving every recognized literal TeX span byte-for-byte. The pipeline must protect spans before normalization or provider submission, persist enough information to resume after a restart, reject unsafe provider or cached output, and restore the exact source spans before a translation becomes durable.

This is a reliability extension to an operational pipeline. Existing ingestion, approval, batching, account rotation, synchronization, bounded retries, source-hash reuse, persistence, exports, and non-math behavior remain compatible.

## 2. Goals

### Kernel

1. Detect conservatively delimited literal TeX in raw source text before normalization.
2. Replace each protected occurrence with a unique, collision-free placeholder.
3. Persist the exact request-time placeholder-to-raw-span manifest with every protected submitted request.
4. Validate each provider result before restoration or persistence.
5. Restore accepted spans byte-for-byte and only then save Persian output.
6. Apply the same raw-math safety boundary to source-hash/cached translation reuse.
7. Route validation failures through the existing bounded retry lifecycle with stable reasons.

### v1

1. Provide a versioned masking, manifest, validation, and restoration contract.
2. Gate new protected submission behind `translate.math_protection.enabled`.
3. Preserve confidently delimited malformed TeX opaquely without interpreting or repairing it.
4. Align translation, approval/source-gate, and formula-only behavior with protected spans.
5. Handle legacy submitted batches without manifests through strict raw-span validation and protected retry.
6. Expose concise, structured validation outcomes in the operator experience.
7. Provide local, read-only self-test and bounded chunk-cache audit modes.
8. Document that compiled-PDF extraction cannot reconstruct missing or rendered-only TeX.

### Ranked backlog

1. Benchmark `TexSoup`, `plasTeX`, and stable future `pylatexenc` releases against a labeled corpus before changing parser behavior.
2. Detect and quarantine rendered-equation-heavy PDF blocks from layout information.
3. Evaluate source-TeX ingestion or math-aware PDF/OCR extraction in a separate change cycle.

Backlog work is not part of this release.

## 3. Users and user stories

### Primary user: pipeline operator

- As an operator, I want startup to state whether math protection is enabled so I know which submission contract is active.
- As an operator, I want stable validation reason keys and chunk identifiers so I can diagnose rejected responses without reading source code.
- As an operator, I want protected in-flight work to resume after restart so a deployment does not lose restoration data.
- As an operator, I want invalid responses to follow normal bounded retries so math safety does not create a parallel recovery workflow.
- As an operator, I want local self-test and real-cache audit commands so I can verify protection without database writes, file mutation, or provider calls.
- As an operator, I want disabling the feature to preserve the established submission/result path so rollout can be reversed without rolling back a migration.

### Secondary user: dataset consumer

- As a dataset consumer, I want supported source TeX reproduced exactly in Persian pairs so formulas are not silently altered.
- As a dataset consumer, I want unsafe translations excluded from `DONE` and export so rejected formulas cannot contaminate training data.
- As a dataset consumer, I want equation-bearing prose retained while formula-only chunks are rejected so useful explanatory text remains available.

### System stakeholder: maintainer

- As a maintainer, I want versioned durable manifests so request-time behavior remains interpretable after code changes.
- As a maintainer, I want deterministic, structured validation results so regression failures can be reproduced without provider access.
- As a maintainer, I want legacy batches and non-math chunks to retain their current lifecycle so this cycle does not require a pipeline rewrite.

## 4. Functional requirements

### 4.1 Kernel requirements

#### FR-K1 — Raw-source span discovery

- The system shall inspect the raw chunk text before any normalization used for hashing, prompting, or validation.
- The system shall recognize parser-valid literal TeX and confidently delimited literal TeX whose contents are malformed.
- The system shall treat protected span contents as opaque bytes and shall not infer, correct, normalize, complete, or re-typeset them.
- The system shall preserve repeated occurrences as separate ordered manifest entries even when their raw contents are identical.

#### FR-K2 — Collision-free masking

- The system shall replace every protected occurrence with a placeholder that does not occur anywhere in the raw source.
- Every occurrence in one request shall have a unique placeholder.
- The masked request shall contain no protected raw span outside its assigned manifest entry.
- Masking shall not alter text outside the selected spans.

#### FR-K3 — Durable immutable manifest

- Before a protected chunk can be considered submitted, the system shall durably associate it with:
  - a manifest contract version;
  - the exact ordered placeholder list;
  - the exact raw span for each placeholder;
  - the parse/protection classification needed to interpret the manifest;
  - the request identity used to correlate the provider result.
- The manifest used for synchronization shall be the manifest created for that submitted request, not a reconstruction from current source text.
- A retry through the protected path shall create and persist the manifest that belongs to the retry request.
- A manifest shall remain readable after process restart and application deployment.

#### FR-K4 — Provider-response validation

- Before restoration, reuse, `DONE`, or export, a protected response shall satisfy all of the following:
  - every expected placeholder occurs exactly once;
  - no unknown placeholder occurs;
  - expected placeholders appear in manifest sequence;
  - placeholder bytes are unchanged;
  - no literal TeX appears in the target other than content that will be restored from the manifest;
  - the response contains a valid Persian result under the existing output contract.
- Validation shall return one stable primary reason for rejection and may return structured supporting counts.
- Validation shall not partially restore a rejected response.

#### FR-K5 — Exact restoration and persistence order

- After validation succeeds, the system shall replace each placeholder with its exact manifest raw span.
- The restored result shall be checked once more for manifest completeness and source-span sequence before persistence.
- Only the fully restored Persian text may be saved as `fa_text`.
- Placeholder-bearing output shall never be stored as `DONE` or exported.

#### FR-K6 — Retry and terminal failure

- A response rejected by math validation shall increment the existing attempt count and re-enter the normal pending retry lifecycle.
- The rejection record shall include a stable validation reason and the resulting disposition.
- The chunk shall become terminally failed only under the existing configured attempt limit.
- An invalid response shall never be fanned out to duplicate chunks.
- Retry handling shall remain resumable across process restart.

#### FR-K7 — Safe translation reuse

- Before a completed translation is reused for an identical source hash, the system shall validate that translation against the duplicate’s current raw source spans.
- A valid reused translation shall contain exact raw source spans in source sequence after validation/restoration.
- An invalid cached translation shall not be copied to any duplicate and shall not block the duplicate from entering the protected provider path.
- Waiting duplicates shall receive a canonical result only after that result passes protected validation and restoration.

### 4.2 v1 requirements

#### FR-V1 — Feature flag behavior

- `translate.math_protection.enabled` shall control protection for newly built requests.
- When enabled, protected requests shall use the versioned masking and manifest contract.
- When disabled, newly built requests shall follow the pre-cycle request/result behavior without new placeholder enforcement.
- Disabling new protection shall not prevent synchronization of already-submitted protected requests that have durable manifests.
- Changing the flag shall not require database rollback.

#### FR-V2 — Non-math compatibility

- With protection enabled, a chunk with no recognized literal TeX shall retain the existing request and persisted output contract.
- Non-math source text shall not acquire placeholders or a non-empty span manifest.
- Existing approval, batching, account rotation, domain caps, polling, export, and completion behavior shall remain observable.

#### FR-V3 — Formula-only and equation-bearing prose

- A chunk consisting only of protected math plus fewer than the configured minimum prose words shall be rejected by the source gate.
- A chunk containing protected math and sufficient meaningful prose shall remain eligible for translation.
- The optional approval prompt shall describe formula-only rejection consistently with the deterministic source gate.
- Malformed but confidently delimited TeX inside meaningful prose shall be protected rather than repaired or automatically rejected solely for malformed contents.

#### FR-V4 — Legacy submitted requests

- A submitted request with no manifest shall be identified as legacy.
- The corresponding result shall be accepted only when literal raw source spans occur exactly once each, byte-for-byte, in source sequence, with no target-only literal TeX.
- A legacy result that fails strict raw-span validation shall follow the normal retry lifecycle.
- Its next provider attempt shall use the enabled protected path and a durable manifest.
- A legacy non-math result shall retain the established result path.

#### FR-V5 — Structured operator feedback

- S1 shall state protection enabled/disabled and the active manifest contract version at startup.
- Protected submission, validation, restoration, reuse, rejection, retry, and terminal failure shall be countable through stable event/reason fields.
- Failure records shall identify the batch and chunk and state the attempt disposition.
- Routine records shall not include secrets, full source text, full translated text, or raw protected spans.

#### FR-V6 — Built-in self-test dry run

- S2 shall exercise representative supported delimiters, malformed-but-confident delimiters, repeated formulas, placeholder-like source text, collisions, and each required response-rejection class.
- It shall report fixture totals, parse/protection totals, validation-reason totals, and exact round-trip totals.
- It shall exit zero only when the non-empty fixture suite produces every expected outcome and all valid mask→restore round trips are byte-identical.
- It shall make no database connection, file write, file mutation, or network call.

#### FR-V7 — Bounded chunk-cache dry run

- S3 shall require a cache directory and a positive record limit.
- It shall examine no more than the requested number of existing chunk records.
- It shall report discovered/readable files, examined records, skipped malformed records, parse/protection totals, protected-span totals, and exact round-trip totals.
- It shall emit a bounded set of failure identifiers rather than full source records.
- It shall exit zero only when at least one record is examined and every examined record has a byte-identical mask→restore result.
- It shall make no database connection, file write, file mutation, or network call.

#### FR-V8 — Compiled-PDF limitation

- Operator documentation shall state that the feature preserves recognized literal TeX found in extracted text.
- Documentation shall state that the feature cannot reconstruct equations that a compiled PDF exposes only as rendered layout, damaged extraction, or missing source TeX.
- The limitation shall not be presented as a parser or model defect that this release repairs.

## 5. Validation rules

### 5.1 Source and span rules

| ID | Rule | Rejection/result |
|---|---|---|
| VR-01 | Span discovery operates on the raw source string. | A protection call without the raw source is invalid input. |
| VR-02 | Supported confidently delimited spans are non-overlapping and ordered by source position. | Ambiguous overlapping candidates are not partially protected; the request receives a deterministic parse/protection outcome. |
| VR-03 | Each span occurrence receives one unique placeholder absent from the raw source. | Placeholder collision causes deterministic regeneration before a request can be submitted. |
| VR-04 | Manifest order equals source occurrence order. | A manifest with duplicate placeholders, missing entries, or invalid order is corrupt and fails closed for that protected request. |
| VR-05 | Raw span values are opaque. | No whitespace, delimiter, command, variable, number, or character normalization is permitted. |

### 5.2 Response rules

| Stable reason | Observable condition |
|---|---|
| `placeholder_missing` | At least one expected placeholder occurs zero times. |
| `placeholder_duplicate` | At least one expected placeholder occurs more than once. |
| `placeholder_reordered` | Expected placeholders do not appear in manifest sequence. |
| `placeholder_altered` | A placeholder-like token refers to an expected occurrence but is not byte-identical to the expected placeholder. |
| `placeholder_unknown` | A placeholder in the response is not present in the request manifest. |
| `target_tex_invented` | The pre-restoration target contains literal TeX outside the allowed placeholder contract. |
| `manifest_missing` | A protected submitted request that is not classified legacy has no readable manifest. |
| `manifest_corrupt` | The persisted manifest cannot satisfy its versioned structural invariants. |
| `restoration_mismatch` | Post-restoration raw spans or their sequence differ from the manifest. |
| `legacy_raw_math_mismatch` | A manifest-less legacy response does not exactly reproduce the current raw source spans in sequence or adds target-only TeX. |

If multiple conditions hold, the validator shall choose a deterministic primary reason using a documented fixed precedence so identical inputs always produce the same result.

### 5.3 Argument rules for dry runs

- `--self-test` and `--chunks-dir` select distinct modes; an ambiguous invocation is rejected.
- The chunk-cache limit shall be an integer greater than zero.
- A missing or unreadable cache directory is an error.
- A self-test with zero loaded fixtures is an error.
- A cache audit with zero examined records is an error.
- A bounded scan stopping exactly at its limit is complete, not an error.

## 6. Acceptance criteria

### Kernel acceptance

| ID | Observable behavior |
|---|---|
| AC-K1 | Given supported source spans, masking followed immediately by restoration produces a string that is byte-identical to the raw source. |
| AC-K2 | Given two identical formula occurrences, the submitted masked text contains two different placeholders and restoration returns both original occurrences in their original positions. |
| AC-K3 | Given source text that already contains a placeholder-like token, the generated placeholders do not collide with it and restoration leaves the source token unchanged. |
| AC-K4 | Given a response with one missing, duplicate, reordered, altered, or unknown placeholder, synchronization leaves the chunk out of `DONE`, records the matching stable reason, and assigns retry or terminal failure according to the attempt limit. |
| AC-K5 | Given a response containing newly invented literal TeX, synchronization rejects it with `target_tex_invented` and does not save or fan it out. |
| AC-K6 | Stop the process after a protected batch is submitted, restart it, then synchronize a valid result; the saved `fa_text` contains the exact request-time raw spans and no placeholders. |
| AC-K7 | Given a completed cached translation whose math does not match an identical source’s raw spans, process the duplicate; the invalid Persian text is not copied and the duplicate remains eligible for protected translation. |
| AC-K8 | Given a valid canonical protected result and waiting duplicate sources, synchronize it; every resulting `DONE` row contains validated, restored Persian text and no placeholder. |

### v1 acceptance

| ID | Observable behavior |
|---|---|
| AC-V1 | Start once with protection enabled and once disabled; S1 states the selected state in both runs. |
| AC-V2 | With protection disabled, process a representative pre-cycle request/result fixture; its request fields, status transitions, persisted output, and export shape match the established lifecycle. |
| AC-V3 | With protection enabled, process a non-math fixture; it reaches the same final output contract without placeholder content or a non-empty span manifest. |
| AC-V4 | Submit equation-bearing prose; it remains eligible and its provider target contains masked prose rather than raw protected spans. |
| AC-V5 | Submit formula-only input under the configured prose threshold; it is rejected before translation submission. |
| AC-V6 | Process confidently delimited malformed TeX in meaningful prose; its exact raw bytes are restored without attempted repair. |
| AC-V7 | Synchronize a manifest-less legacy result containing exact raw source spans in order; it can complete. Synchronize a mismatching legacy result; it retries through the protected path and does not become `DONE`. |
| AC-V8 | Run the built-in self-test; it reports nonzero fixture counts and grouped outcomes, makes no writes or network calls, and exits zero only when all expected cases and round trips pass. |
| AC-V9 | Run the chunk-cache audit with a limit of 1,000; it examines between 1 and 1,000 records, reports grouped outcomes, makes no writes or network calls, and exits nonzero if any round trip differs. |
| AC-V10 | Cause a protected validation failure; S1 records a stable reason, batch/chunk identifier, attempt number, and retry/terminal disposition without printing the raw span or full source/target. |
| AC-V11 | Read the operator documentation; it explicitly states the compiled-PDF/rendered-equation limitation and does not promise TeX reconstruction. |
| AC-V12 | Run the final verification sequence; the regression suite, built-in self-test, bounded 1,000-record cache audit, and repository whitespace check all exit zero. |

## 7. Non-functional requirements

Every requirement has an observable budget and a measurement.

| ID | Requirement | Budget | Measurement |
|---|---|---|---|
| NFR-01 | Exactness | 100% of valid protected mask→restore operations are byte-identical; 0 rejected responses reach `DONE`. | Run `uv run pytest -q`, then `uv run python math_protection_dryrun.py --self-test`; inspect zero failures and exact round-trip totals. |
| NFR-02 | Determinism | Repeating validation 100 times for each built-in fixture yields the same result, stable reason, and restored bytes every time. | The automated regression run repeats fixture validation and compares serialized outcomes. |
| NFR-03 | Restart durability | 100% of protected submitted-request fixtures remain synchronizable from persisted manifests after a fresh process/session is created; 0 require source-time manifest reconstruction. | The automated regression run interrupts after durable submission, constructs a new synchronizer session, and verifies restoration and state transition. |
| NFR-04 | Legacy compatibility | 100% of existing non-math and disabled-protection regression fixtures retain their request shape, state transitions, `fa_text`, and export schema. | Run `uv run pytest -q` and compare the compatibility fixtures’ observable request/result records. |
| NFR-05 | Algorithmic growth | Mask, validate, and restore each complete in time linear in source plus target length; doubling fixture length from 50 KiB to 100 KiB shall take no more than 2.5× median time over 20 local repetitions. | The automated regression run measures both fixture sizes in one process and compares median elapsed times. |
| NFR-06 | Local verification latency | Built-in self-test completes within 5 seconds; a warm-cache audit of 1,000 chunks completes within 30 seconds on the release host. | Measure wall-clock time for the two required dry-run commands on the release host. |
| NFR-07 | Memory bound | Peak resident memory remains below 256 MiB for the built-in self-test and a 1,000-record cache audit. | Run each dry run through `/usr/bin/time -v` on the release host and inspect `Maximum resident set size`. |
| NFR-08 | Dry-run isolation | Both dry-run modes perform 0 network calls, 0 database connections, and 0 filesystem writes or mutations. | Execute each mode in the automated regression run with network, database connector, and write primitives replaced by fail-on-call sentinels; compare cache file metadata/content hashes before and after the bounded audit. |
| NFR-09 | Failure containment | A malformed provider line, corrupt manifest, or validation rejection affects only its correlated request; other valid lines in the same completed batch still synchronize. | The automated regression run processes a mixed batch fixture and verifies independent final states for every chunk. |
| NFR-10 | Logging privacy | 0 routine protected-event records contain API keys, database credentials, full source/target text, or raw protected spans. | Capture logs from protected success and every rejection fixture, then scan them for injected sentinel secrets and raw-span strings; all scans return zero matches. |
| NFR-11 | Delivery regression gate | Exactly one final automated regression invocation and the two required dry runs must all exit zero; no manual walkthrough, demo gate, or live-provider canary is required. | Record exit statuses from `uv run pytest -q`, `uv run python math_protection_dryrun.py --self-test`, `uv run python math_protection_dryrun.py --chunks-dir translate_chunks --limit 1000`, and `git diff --check`. |
| NFR-12 | Dependency control | All added runtime and verification dependencies are pinned or lock-resolved, and every added dependency has a recorded acceptable license before release. | Inspect `pyproject.toml` plus `uv.lock`, and record the package name/version/license in the change review; unrecorded or unacceptable licenses fail the release check. |

## 8. Error cases and required behavior

| Error case | Required behavior |
|---|---|
| Placeholder generation initially collides with source text | Generate a different deterministic-safe request namespace; do not submit until every placeholder is absent from source. |
| Manifest persistence fails before provider submission | Do not create a provider batch for that request; return the chunk to a recoverable local state and report the storage failure. |
| Provider submission succeeds but local linkage is uncertain | Preserve retained batch artifacts and reconcile using the established submission recovery policy; never fabricate a manifest after the fact. |
| Required manifest is missing or corrupt during sync | Fail closed for the affected protected result, record `manifest_missing` or `manifest_corrupt`, and use bounded retry/terminal disposition. |
| Provider response is absent or malformed | Keep the established response-error retry behavior; do not attempt math restoration. |
| Provider response violates a placeholder rule | Record the deterministic primary reason, increment attempts, and retry or fail terminally; never save or fan out the response. |
| Post-validation restoration cannot reproduce the manifest sequence | Record `restoration_mismatch`; do not save partially restored text. |
| Cached translation fails raw-source math validation | Do not reuse or fan out it; send one canonical eligible source through the protected request path. |
| One output line fails while others are valid | Isolate the failed request; valid correlated requests in the same batch continue to completion. |
| Dry-run source file is unreadable or malformed | Count and identify it, return nonzero, and leave the file unchanged. |
| Dry-run receives invalid mode or limit | Print a concise argument error, return nonzero, and perform no scan or external access. |
| Feature flag is absent | Use a documented compatibility-safe default and report the effective state at startup. |

## 9. Edge cases

- Repeated byte-identical formulas at different source positions.
- Adjacent formulas with no prose separator.
- Placeholder-like and placeholder-identical-looking source text.
- Currency values and ordinary dollar signs that are not confidently delimited math.
- Spaced, escaped, nested, mismatched, or unclosed delimiters.
- Parser-valid spans mixed with confidently delimited malformed spans.
- Source normalization that changes surrounding prose but must not touch protected bytes.
- Unicode direction marks, combining characters, Persian punctuation, and zero-width characters adjacent to placeholders.
- A provider that translates, wraps, splits, normalizes, or adds whitespace inside a placeholder.
- Missing, duplicate, reordered, altered, or invented placeholders.
- Provider-added literal TeX not present in the source.
- A valid response containing placeholder-like natural text unrelated to the request namespace.
- Exhausted retries and process restart between attempts.
- Corrupt, unknown-version, partially persisted, or request-mismatched manifests.
- Manifest-less batches submitted by earlier deployments.
- Cached translations created before protection existed.
- Duplicate sources with different document/chunk identifiers.
- Duplicate fan-out racing with retry or another in-flight canonical request.
- Formula-only chunks versus short equation-bearing headings or prose.
- Chunk-cache files with malformed JSONL, missing records, empty sources, or more records than the audit limit.
- An empty fixture suite or empty cache directory.

## 10. Offline and empty states

- The daemon may continue local startup/recovery reporting when the provider is temporarily unavailable; provider work follows the existing retry/backoff lifecycle.
- Both dry-run modes are fully useful offline and must not initialize provider clients.
- No recognized spans is a valid per-chunk outcome, not an error.
- No self-test fixtures is an error.
- No cache files or zero examined cache records is an error.
- No active protected batches is a normal daemon state.
- No validation failures produces a count-only success summary rather than per-chunk noise.

## 11. Constraints

- PostgreSQL and retained batch artifacts remain the durable truth.
- The existing Python 3.11+ runtime, OpenAI Batch API contract, and current pipeline lifecycle remain in place.
- The feature must be independently disableable without migration rollback.
- Validation is deterministic, memory-bounded, linear, and fail-closed only for protected or strict-legacy requests.
- No second runtime TeX parser or alpha dependency may be added without backlog benchmark evidence.
- No provider, model, endpoint, export schema, domain taxonomy, or chunk identity change is authorized.
- Routine operation remains single-daemon; this cycle does not introduce distributed coordination.
- The delivery gate excludes a demo, manual walkthrough, and live-provider canary. It retains one final automated regression run, two read-only dry runs, and `git diff --check`.

## 12. Out of scope

- Rewriting or replatforming the pipeline.
- Changing non-math translation semantics.
- Fine-tuning dataset creation or model training.
- Correcting equations or repairing malformed TeX.
- OCR, source-TeX recovery, or reconstruction of rendered equations from compiled PDFs.
- New dashboard, web UI, interactive terminal UI, or alerting system.
- Provider or model changes.
- Multi-daemon safety or distributed job orchestration.
- Parser benchmarking or adoption from the ranked backlog.
- A demo gate, manual walkthrough, or live-provider canary.

## 13. Future improvements

Future work remains the ranked backlog from the SPEC:

1. Run a labeled-corpus parser benchmark and adopt a replacement only for measured recall gains without unsafe false spans.
2. Add layout-informed detection for rendered-equation-heavy PDF blocks.
3. Evaluate source-TeX ingestion or math-aware OCR/extraction as a separate compatibility-reviewed cycle.

Possible later operator improvements, without promotion into v1, are aggregate math-safety metrics and a dedicated inspection report built from the stable reason keys introduced here.
