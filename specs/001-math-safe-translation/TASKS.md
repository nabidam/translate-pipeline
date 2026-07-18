---
status: ready
delivery_profile: expedited
demo_gate: waived
release_walkthrough: waived
final_verification_task: waived
task_gate_exception: release-gate-required check waived by gate-passed delivery contract
---

# Math-Safe Scientific Translation Tasks

This cycle is split for fast delivery: each task is one implementation prompt,
keeps new code near 50–300 lines, and verifies only the behavior it introduces
with focused tests. Per the gate-passed delivery contract, there are no demo
gate, manual walkthrough, live-provider canary, final full-suite, or dry-run
execution tasks in this phase.

Task completion done-marks reference
`specs/001-math-safe-translation/evidence/task-N.txt`.

Context packs below are pre-implementation hints. Each implementation session
must verify the predicted paths against the working tree. Interface quotes are
contracts from `ARCHITECTURE.md`; changes to them must route through the cycle
documents rather than being improvised in code.

## Task 1 — Define Manifest v1 and deterministic masking

**Done:** `86b67f1` (initial implementation `04872a5`) — evidence:
`specs/001-math-safe-translation/evidence/task-1.txt`

**Objective:** Introduce the pure domain types, conservative span discovery,
canonical manifest encoding, collision-free placeholders, and masking contract.

**Inputs:** PLAN Chunk 1; Manifest v1 and Mask contracts; existing
`pylatexenc==2.10` behavior.

**Outputs:** `math_protection.py`, focused masking/property tests, and Hypothesis
as the only new development dependency.

**Estimated difficulty:** Medium.

**Context pack (hint):**

- Load `pyproject.toml`, `uv.lock`, and the current source-gate TeX handling.
- Load `ARCHITECTURE.md` §§4.1, 5.1–5.2, 11, 15.1, and 16.4.
- Backend-only task; no UX or DESIGN context is needed.

```toml
id = 1
type = "feature"
chunk = 1
deps = []
skeleton = true
files = ["math_protection.py", "tests/test_math_protection.py", "pyproject.toml", "uv.lock"]
consumes = []
produces = [
  "mask(raw_source) -> MaskResult",
  "MaskResult\n  mode: \"plain\" | \"protected\"\n  masked_text: str\n  manifest: ManifestV1 | null",
]

[[criteria]]
text = "Parser-valid and confidently delimited literal TeX is selected from the raw string as ordered, non-overlapping spans while currency and ordinary dollar signs remain prose."
layer = "unit"

[[criteria]]
text = "Repeated spans receive distinct deterministic placeholders, collisions advance to the lowest safe namespace, and text outside selected spans remains byte-identical."
layer = "unit"

[[criteria]]
text = "Canonical Manifest v1 JSON has sorted keys, compact separators, exact hashes and source offsets, and identical input serializes identically across repeated evaluation."
layer = "unit"

[[criteria]]
text = "A contract test calls mask(raw_source) exactly as specified and asserts the closed MaskResult shape, plain/protected mode, and Manifest v1 field shape."
layer = "contract"
```

## Task 2 — Validate, restore, and classify protected math

**Done:** `4767cfb` — evidence:
`specs/001-math-safe-translation/evidence/task-2.txt`

**Objective:** Complete the pure protection boundary with fixed-precedence
validation, exact restoration, restored-candidate validation, and formula-only
classification.

**Inputs:** Task 1 masking result and PLAN Chunk 1 rejection/restoration rules.

**Outputs:** Complete pure protection API plus direct and generated tests for
every rejection reason and invariant.

**Estimated difficulty:** Medium.

**Context pack (hint):**

- Load `math_protection.py` and `tests/test_math_protection.py` from Task 1.
- Load `ARCHITECTURE.md` §§4.1, 5.3–5.5, 13.1, and 15.1.
- Backend-only task; no UX or DESIGN context is needed.

```toml
id = 2
type = "feature"
chunk = 1
deps = [1]
skeleton = true
files = ["math_protection.py", "tests/test_math_protection.py"]
consumes = ["mask(raw_source) -> MaskResult"]
produces = [
  "validate_protected(candidate_fa, manifest) -> ValidationResult",
  "restore(validated_candidate_fa, manifest) -> restored_fa",
  "validate_restored_candidate(raw_source, candidate_fa) -> ValidationResult",
]

[[criteria]]
text = "Every documented protected rejection class returns its stable primary reason in the fixed precedence order and never partially restores a rejected candidate."
layer = "unit"

[[criteria]]
text = "An accepted candidate restores each raw span byte-for-byte, re-discovers the manifest sequence, and returns restoration_mismatch instead of partial output when verification fails."
layer = "unit"

[[criteria]]
text = "Legacy and reuse candidates accept only an exact ordered raw-span sequence; extra, missing, changed, duplicated, or reordered target spans reject."
layer = "unit"

[[criteria]]
text = "Formula-only classification removes discovered spans before applying the configured meaningful-prose threshold, while equation-bearing prose remains eligible."
layer = "unit"

[[criteria]]
text = "Contract tests call validate_protected, restore, and validate_restored_candidate exactly as specified and assert the closed ValidationResult and restored string shapes."
layer = "contract"
```

## Task 3 — Add the durable translation-request model and migration

**Done:** `8312d6a` — evidence:
`specs/001-math-safe-translation/evidence/task-3.txt`

**Objective:** Add the audit entity, lifecycle, constraints, relationships,
indexes, immutable PostgreSQL backstop, and idempotent migration without
introducing a migration framework.

**Inputs:** PLAN Chunk 2; `translation_requests` schema and state transitions.

**Outputs:** SQLAlchemy mapping, migration script, clean-install support,
migration tests, and concise upgrade/disable documentation.

**Estimated difficulty:** Medium.

**Context pack (hint):**

- Load `models.py`, `db_manager.py`, existing `migrate_*.py` scripts,
  `tests/test_pipeline.py`, and `README.md`.
- Load `ARCHITECTURE.md` §§4.2, 6.1–6.4, 12, and 13.2.
- Backend-only task; no UX or DESIGN context is needed.

```toml
id = 3
type = "feature"
chunk = 2
deps = [1]
skeleton = true
files = ["models.py", "migrate_translation_requests.py", "tests/test_translation_requests.py", "README.md"]
consumes = [
  "Manifest raw fields are inserted once and never updated.",
]
produces = [
  "translation_requests",
  "prepared\n  ├── provider batch linked ──> submitted\n  └── local preparation/submission abandoned ──> abandoned",
]

[[criteria]]
text = "A protected request row stores the exact canonical manifest and relationships, survives session close/reopen, and a plain row requires no manifest."
layer = "integration"

[[criteria]]
text = "Portable service-boundary checks reject contract-field mutation, and PostgreSQL DDL contains the immutable-field trigger backstop."
layer = "integration"

[[criteria]]
text = "Running the migration repeatedly leaves existing tables and rows intact while ensuring every required constraint and index exists."
layer = "integration"

[[criteria]]
text = "A contract test creates translation_requests through Base.metadata and the migration path, then asserts the documented columns, lifecycle values, relationships, and prepared transition shape."
layer = "contract"
```

## Task 4 — Implement prepared, submitted, and abandoned repository transitions

**Done:** `98d9d82` — evidence:
`specs/001-math-safe-translation/evidence/task-4.txt`

**Objective:** Add the durable repository operations that allocate request
sequence numbers under lock, commit before provider calls, link returned
batches atomically, and abandon local failures without consuming result
attempts.

**Inputs:** Task 3 model/migration and the existing locked-chunk transaction
boundary.

**Outputs:** Focused DB-manager operations and transaction/fault-injection
tests.

**Estimated difficulty:** Medium.

**Context pack (hint):**

- Load `db_manager.py`, `models.py`, `tests/test_translation_requests.py`, and
  the existing extractor row-locking code.
- Load `ARCHITECTURE.md` §§4.2, 6.4, 7, 12, and 13.2.
- Backend-only task; no UX or DESIGN context is needed.

```toml
id = 4
type = "feature"
chunk = 2
deps = [3]
skeleton = true
files = ["db_manager.py", "models.py", "tests/test_translation_requests.py"]
consumes = [
  "translation_requests",
  "prepared\n  ├── provider batch linked ──> submitted\n  └── local preparation/submission abandoned ──> abandoned",
]
produces = [
  "translation.request.prepared",
  "translation.request.submitted",
]

[[criteria]]
text = "Request numbers increase per chunk while the chunk is locked, and a prepared row is durably committed before a provider upload callback can run."
layer = "integration"

[[criteria]]
text = "A prepared-row commit failure prevents provider submission; a local submission failure abandons the request and returns the chunk to a recoverable state without incrementing result attempts."
layer = "integration"

[[criteria]]
text = "Successful linkage atomically associates the returned API batch, changes the same request to submitted, and moves only its canonical chunk to SUBMITTED."
layer = "integration"

[[criteria]]
text = "Contract tests exercise translation.request.prepared and translation.request.submitted exactly as documented and assert their durable success and rollback shapes."
layer = "contract"
```

## Task 5 — Build protected provider lines and the verified provider fake

**Done:** `24d5952` — evidence:
`specs/001-math-safe-translation/evidence/task-5.txt`

**Objective:** Extend the existing provider adapter for protected request lines
and add one strict in-process fake that enforces the same offline wire-contract
suite as the real adapter.

**Inputs:** Task 1 masking result; External Wire Contract v1; existing
`translate_batch.py` line builder/parser.

**Outputs:** Protected/plain request adapter behavior,
`FakeOpenAIMessageBatch`, and a shared offline contract suite.

**Estimated difficulty:** Medium.

**Context pack (hint):**

- Load `translate_batch.py`, `tests/test_pipeline.py`, and Task 1 public
  protection contracts.
- Load `ARCHITECTURE.md` §§4.3, 9.1–9.7, 13.3, and 15.3.
- Backend-only task; no UX or DESIGN context is needed.

```toml
id = 5
type = "feature"
chunk = 3
deps = [1, 2]
skeleton = true
files = ["translate_batch.py", "tests/fakes.py", "tests/test_math_journey.py"]
consumes = [
  "mask(raw_source) -> MaskResult",
  "Protected request line:",
  "custom_id = \"<document_id>:<chunk_idx>\"",
]
produces = [
  "FakeOpenAIMessageBatch",
  "POST /v1/files",
  "POST /v1/batches",
  "GET /v1/batches/{batch_id}",
  "GET /v1/files/{file_id}/content",
]
fake_of = "OpenAI Message Batch v1"

[[criteria]]
text = "A protected line sends masked target text plus math_contract_version and never sends manifest JSON or selected raw TeX; plain and disabled lines retain their established shape."
layer = "contract"

[[criteria]]
text = "The fake rejects raw selected TeX, duplicate custom IDs, wrong endpoint/method/body fields, invalid upload purpose, or batch creation outside the documented 24h contract."
layer = "contract"

[[criteria]]
text = "One shared offline suite runs against both FakeOpenAIMessageBatch and the real adapter request builder/recorded response fixtures, asserting the same request, status, output, and rejection shapes."
layer = "contract"

[[criteria]]
text = "The fake can emit reversed output/error lines, missing/duplicate/malformed/unknown IDs, every terminal status, and documented provider error shapes."
layer = "contract"

[[criteria]]
text = "A contract test calls every produced upload/create/poll/download boundary exactly as specified and asserts its documented JSON shape."
layer = "contract"
```

## Task 6 — Wire durable protected submission through the extractor

**Done:** `b7bee35` — evidence:
`specs/001-math-safe-translation/evidence/task-6.txt`

**Objective:** Load the effective configuration, mask eligible math before line
construction, persist the exact envelope first, submit through the production
composition, and link requests by batch/custom ID.

**Inputs:** Tasks 1, 3–5 and existing extractor locking/submission lifecycle.

**Outputs:** Protected walking-skeleton submission with compatible plain and
disabled paths.

**Estimated difficulty:** Medium.

**Context pack (hint):**

- Load `worker_extractor.py`, `main.py`, `config.yaml`, `translate_batch.py`,
  `db_manager.py`, `tests/fakes.py`, and `tests/test_math_journey.py`.
- Load `ARCHITECTURE.md` §§4.4, 7, 9.2–9.4, 12, and 14.
- UI view S1: load `UX.md` F1 steps 1–3 and F2 steps 1–4, plus `DESIGN.md`.

```toml
id = 6
type = "feature"
chunk = 3
deps = [1, 3, 4, 5]
skeleton = true
files = ["worker_extractor.py", "translate_batch.py", "main.py", "config.yaml", "tests/test_math_journey.py"]
consumes = [
  "mask(raw_source) -> MaskResult",
  "translation.request.prepared",
  "translation.request.submitted",
  "POST /v1/files",
  "POST /v1/batches",
]
produces = [
  "Approved math prose reaches submission",
  "Provider batch accepted",
]

[[criteria]]
text = "With protection enabled, one equation-bearing prose chunk is masked from raw cache text, its exact request envelope commits before upload, and the retained provider target contains no selected raw TeX."
layer = "integration"

[[criteria]]
text = "Unknown enabled contract versions fail startup; an absent flag uses the documented compatibility-safe default and reports the effective state."
layer = "integration"

[[criteria]]
text = "Disabled and non-math requests preserve their established provider payload, chunk lifecycle, and persisted-output contract."
layer = "integration"

[[criteria]]
text = "A contract test drives the produced submission steps through the production extractor composition and asserts the durable prepared/submitted records and provider wire shapes."
layer = "contract"
```

## Task 7 — Restore an accepted result after restart

**Done:** `71d5692` — evidence:
`specs/001-math-safe-translation/evidence/task-7.txt`

**Objective:** Finish the walking skeleton by correlating a completed line,
loading the persisted manifest in a fresh syncer, validating/restoring it, and
atomically persisting accepted request and `DONE` chunk state.

**Inputs:** Tasks 2, 4–6 and existing sync/postprocess boundaries.

**Outputs:** Restart-safe protected acceptance and exact restored persistence.

**Estimated difficulty:** Medium.

**Context pack (hint):**

- Load `worker_syncer.py`, `db_manager.py`, `translate_batch.py`,
  `tests/fakes.py`, and `tests/test_math_journey.py`.
- Load `ARCHITECTURE.md` §§4.5, 5.3–5.4, 6.4, 7, 10/F1, 12, and 13.2.
- UI view S1: load `UX.md` F1 steps 4–6 and `DESIGN.md`.

```toml
id = 7
type = "feature"
chunk = 3
deps = [2, 4, 5, 6]
skeleton = true
files = ["worker_syncer.py", "db_manager.py", "tests/test_math_journey.py"]
consumes = [
  "validate_protected(candidate_fa, manifest) -> ValidationResult",
  "restore(validated_candidate_fa, manifest) -> restored_fa",
  "GET /v1/batches/{batch_id}",
  "GET /v1/files/{file_id}/content",
]
produces = [
  "translation.result.accepted",
]

[[criteria]]
text = "After submission, discarding workers/session and constructing a fresh syncer still loads the exact persisted request manifest and restores the provider candidate without reconstruction."
layer = "integration"

[[criteria]]
text = "Accepted request status, restored fa_text, and chunk DONE transition commit in one transaction; a forced commit failure leaves the request/chunk retryable with no partial DONE state."
layer = "integration"

[[criteria]]
text = "Persisted fa_text contains every original raw span byte-for-byte and contains no protection placeholder."
layer = "integration"

[[criteria]]
text = "A contract test drives translation.result.accepted exactly as documented and asserts the atomic request/chunk success shape."
layer = "contract"
```

## Task 8 — Isolate rejection, provider errors, and bounded retries

**Done:** `ae4535b` — evidence:
`specs/001-math-safe-translation/evidence/task-8.txt`

**Objective:** Route every protected/provider failure through the existing
bounded attempt lifecycle with stable reasons, strict correlation, per-line
isolation, and restart-safe retry/terminal disposition.

**Inputs:** Walking skeleton through Task 7 and PLAN Chunk 4 failure matrix.

**Outputs:** Complete protected rejection/correlation path and focused mixed
batch tests.

**Estimated difficulty:** Medium.

**Context pack (hint):**

- Load `worker_syncer.py`, `worker_extractor.py`, `db_manager.py`,
  `tests/fakes.py`, `tests/test_math_journey.py`, and
  `tests/test_translation_requests.py`.
- Load `ARCHITECTURE.md` §§5.3, 6.4, 9.5–9.7, 12, and 13.1–13.3.
- UI view S1: load `UX.md` F1 step 8 and S1 error states, plus `DESIGN.md`.

```toml
id = 8
type = "feature"
chunk = 4
deps = [7]
skeleton = false
files = ["worker_extractor.py", "worker_syncer.py", "db_manager.py", "tests/fakes.py", "tests/test_math_journey.py", "tests/test_translation_requests.py"]
consumes = [
  "validate_protected(candidate_fa, manifest) -> ValidationResult",
  "translation.result.accepted",
]
produces = [
  "translation.result.rejected",
]

[[criteria]]
text = "Missing/corrupt manifests and every placeholder or target-TeX violation persist the fixed reason, increment existing attempts, and move only the correlated chunk to PENDING or terminal FAILED."
layer = "integration"

[[criteria]]
text = "Unordered, duplicate, missing, malformed, and unknown provider lines cannot update a different request, and valid sibling lines still complete."
layer = "integration"

[[criteria]]
text = "Retry and terminal disposition remain correct after constructing a fresh syncer, and no rejected candidate is saved, exported, or fanned out."
layer = "integration"

[[criteria]]
text = "A contract test drives translation.result.rejected exactly as documented and asserts the atomic request reason plus bounded chunk disposition shape."
layer = "contract"
```

## Task 9 — Enforce legacy and source-hash reuse safety

**Done:** `411ee6a` — evidence:
`specs/001-math-safe-translation/evidence/task-9.txt`

**Objective:** Treat manifest-less results and cached translations as untrusted,
validate each against current raw source, and allow only exact safe completion
or fan-out.

**Inputs:** Task 2 restored-candidate validator and Task 8 retry behavior.

**Outputs:** Strict legacy acceptance/retry and per-duplicate reuse validation.

**Estimated difficulty:** Medium.

**Context pack (hint):**

- Load `worker_extractor.py`, `worker_syncer.py`, `db_manager.py`,
  `tests/test_math_journey.py`, and `tests/test_translation_requests.py`.
- Load `ARCHITECTURE.md` §§4.4–4.5, 5.5, 7, 12, and 13.4.
- UI view S1: load `UX.md` F1 step 7 and F2 step 4, plus `DESIGN.md`.

```toml
id = 9
type = "feature"
chunk = 4
deps = [2, 8]
skeleton = false
files = ["worker_extractor.py", "worker_syncer.py", "db_manager.py", "tests/test_math_journey.py", "tests/test_translation_requests.py"]
consumes = [
  "validate_restored_candidate(raw_source, candidate_fa) -> ValidationResult",
  "translation.result.rejected",
]
produces = [
  "translation.reuse.accepted",
  "translation.reuse.rejected",
]

[[criteria]]
text = "A manifest-less legacy result completes only when its raw spans match exactly; a mismatch records legacy_raw_math_mismatch and its next enabled attempt persists a protected manifest."
layer = "integration"

[[criteria]]
text = "Each source-hash duplicate is validated against its own current raw source before conditional fan-out; a mismatch remains PENDING for its own protected request."
layer = "integration"

[[criteria]]
text = "Concurrent state changes make duplicate fan-out a no-op rather than overwriting a non-PENDING row."
layer = "integration"

[[criteria]]
text = "Contract tests drive translation.reuse.accepted and translation.reuse.rejected exactly as documented and assert their conditional-update result shapes."
layer = "contract"
```

## Task 10 — Align source gating and prompts

**Done:** `2443308` — evidence:
`specs/001-math-safe-translation/evidence/task-10.txt`

**Objective:** Reuse the protection core for deterministic formula-only policy
and update approval/translation prompts so meaningful prose proceeds while
protected formulas remain opaque.

**Inputs:** Task 2 discovery/classification behavior and PLAN Chunk 5 policy.

**Outputs:** Shared enabled formula-only gate and aligned prompt rules.

**Estimated difficulty:** Small.

**Context pack (hint):**

- Load `source_gate.py`, `worker_approver.py`, `translate_batch.py`, `main.py`,
  and `tests/test_source_math_gate.py`.
- Load `ARCHITECTURE.md` §§4.3, 4.6, 8, and 14.
- UI view S1: load `UX.md` F1 step 2 and F2 steps 1–3; load `DESIGN.md`.

```toml
id = 10
type = "feature"
chunk = 5
deps = [2]
skeleton = false
files = ["source_gate.py", "worker_approver.py", "translate_batch.py", "main.py", "tests/test_source_math_gate.py"]
consumes = [
  "math_protection.discover / formula-only classification",
]
produces = []

[[criteria]]
text = "Enabled deterministic gating rejects formula-only input below the configured prose threshold and permits equation-bearing prose, including confidently delimited malformed TeX."
layer = "unit"

[[criteria]]
text = "The optional approval model cannot override deterministic formula-only rejection."
layer = "integration"

[[criteria]]
text = "Protected translation prompts require exact placeholder preservation and never ask the provider to copy, repair, or infer raw formula contents; disabled prompts retain prior behavior."
layer = "integration"
```

## Task 11 — Emit safe operator state and disposition records

**Done:** `68c7773` — evidence:
`specs/001-math-safe-translation/evidence/task-11.txt`

**Objective:** Centralize semantic output tokens and add concise startup,
success, rejection, retry, and terminal records without sensitive content or
color-only meaning.

**Inputs:** Tasks 6–10 operational events and PLAN Chunk 5 S1 contract.

**Outputs:** `operator_output.py`, stable structured records, startup
configuration state, and formatting/privacy tests.

**Estimated difficulty:** Small.

**Context pack (hint):**

- Load `main.py`, relevant workers, existing logging setup, and
  `tests/test_operator_output.py`.
- Load `ARCHITECTURE.md` §§4.8, 8, 10/F1–F2, 14, and 16.5.
- UI view S1: load all of `UX.md` S1 and `DESIGN.md`.

```toml
id = 11
type = "feature"
chunk = 5
deps = [6, 7, 8, 9, 10]
skeleton = false
files = ["operator_output.py", "main.py", "worker_extractor.py", "worker_syncer.py", "tests/test_operator_output.py"]
consumes = [
  "translation.result.accepted",
  "translation.result.rejected",
  "translation.reuse.accepted",
  "translation.reuse.rejected",
]
produces = [
  "math.contract.loaded",
]

[[criteria]]
text = "Startup reports the effective enabled state and contract version; validation failures report stable reason, batch/chunk identifiers, attempt, and retry/terminal disposition."
layer = "integration"

[[criteria]]
text = "Captured success and failure records contain no injected secret, full source/target text, provider body, manifest JSON, or raw protected span."
layer = "integration"

[[criteria]]
text = "Plain file-log and no-color output preserve the same event keys, labels, ordering, and meanings as styled terminal output."
layer = "unit"

[[criteria]]
text = "A contract test emits math.contract.loaded exactly as documented and asserts its safe enabled/version identifier shape."
layer = "contract"
```

## Task 12 — Implement the built-in read-only self-test mode

**Done:** `7bce5a8` — evidence:
`specs/001-math-safe-translation/evidence/task-12.txt`

**Objective:** Add the local S2 mode with non-empty representative fixtures,
deterministic grouped reporting, fail-closed exit behavior, and hard
write/network/import isolation.

**Inputs:** Task 2 domain API, Task 11 formatting tokens, and PLAN Chunk 6 S2
contract.

**Outputs:** `--self-test` CLI path plus focused fixture, argument, import, and
sentinel tests.

**Estimated difficulty:** Small.

**Context pack (hint):**

- Load `math_protection.py`, `operator_output.py`, `chunk_cache.py`,
  `tests/test_math_dryrun.py`, and `README.md`.
- Load `ARCHITECTURE.md` §§4.7, 7, 10/F3, 11, 13.5, and 15.
- UI view S2: load `UX.md` S2 and F3, plus `DESIGN.md`.

```toml
id = 12
type = "feature"
chunk = 6
deps = [2, 11]
skeleton = false
files = ["math_protection_dryrun.py", "operator_output.py", "tests/test_math_dryrun.py", "README.md"]
consumes = [
  "validate_protected(candidate_fa, manifest) -> ValidationResult",
  "restore(validated_candidate_fa, manifest) -> restored_fa",
  "math.contract.loaded",
]
produces = [
  "dryrun.self-test.v1",
]

[[criteria]]
text = "Self-test covers every supported delimiter, confident-malformed case, repeat/collision case, and protected-response rejection class with nonzero grouped totals."
layer = "unit"

[[criteria]]
text = "Empty fixtures, invalid mode combinations, any unexpected result, or any round-trip mismatch return nonzero and cannot print PASS."
layer = "unit"

[[criteria]]
text = "Import, write, database, provider, HTTP, dotenv, worker, and postprocess sentinels prove the self-test path initializes none of the forbidden adapters and writes nothing."
layer = "contract"

[[criteria]]
text = "A contract test invokes dryrun.self-test.v1 through its parser boundary and asserts the invocation, grouped-count, bounded-failure, final-result, and exit-status shapes."
layer = "contract"
```

## Task 13 — Add the bounded read-only cache audit and limitation docs

**Done:** `6689b18` — evidence:
`specs/001-math-safe-translation/evidence/task-13.txt`

**Objective:** Complete S3 with bounded streaming cache reads, deterministic
count-first output, fail-closed input handling, and explicit documentation of
the recognized-literal-TeX boundary.

**Inputs:** Task 12 CLI/report composition and existing chunk-cache JSONL shape.

**Outputs:** `--chunks-dir/--limit` audit path, focused isolation tests, and
operator limitation documentation.

**Estimated difficulty:** Small.

**Context pack (hint):**

- Load `math_protection_dryrun.py`, `chunk_cache.py`, `operator_output.py`,
  `tests/test_math_dryrun.py`, and `README.md`.
- Load `ARCHITECTURE.md` §§4.7, 7, 10/F4, 13.5, 15, and 17.
- UI view S3: load `UX.md` S3 and F4, plus `DESIGN.md`.

```toml
id = 13
type = "feature"
chunk = 6
deps = [12]
skeleton = false
files = ["math_protection_dryrun.py", "operator_output.py", "tests/test_math_dryrun.py", "README.md"]
consumes = [
  "dryrun.self-test.v1",
  "mask(raw_source) -> MaskResult",
  "restore(validated_candidate_fa, manifest) -> restored_fa",
]
produces = [
  "dryrun.cache-audit.v1",
]

[[criteria]]
text = "A positive explicit limit bounds streamed JSONL records; the report states requested/examined counts, grouped outcomes, protected-span and exact round-trip totals, and bounded identifiers only."
layer = "unit"

[[criteria]]
text = "Invalid arguments, inaccessible paths, malformed required input, zero examined records, or any round-trip mismatch return nonzero without printing full source or raw formula content."
layer = "unit"

[[criteria]]
text = "Import/write/network sentinels and before/after cache metadata hashes prove the audit path initializes no forbidden adapter and performs no filesystem mutation."
layer = "contract"

[[criteria]]
text = "README states that only recognized literal TeX is protected and that compiled-PDF rendered equations cannot be reconstructed or guaranteed by this feature."
layer = "unit"

[[criteria]]
text = "A contract test invokes dryrun.cache-audit.v1 through its parser boundary and asserts the documented success/failure report and exit-status shapes."
layer = "contract"
```

## Task 14 — Close focused regression gaps without a release run

**Done:** `cdfeabf` — evidence:
`specs/001-math-safe-translation/evidence/task-14.txt`

**Objective:** Fill only the named behavior gaps not already owned by Tasks
1–13, preserve pre-cycle fixtures, and keep final verification execution outside
the Phase 4 task list as requested.

**Inputs:** Completed feature tasks, PLAN Chunk 7 case inventory, PRD acceptance
matrix, and existing regression fixtures.

**Outputs:** Focused missing cases and documentation assertions; no demo,
walkthrough, canary, full-suite invocation, or dry-run command execution.

**Estimated difficulty:** Medium.

**Context pack (hint):**

- Load all changed test modules, `tests/test_pipeline.py`, `README.md`,
  `PLAN.md` Chunk 7, and PRD §§6–9.
- Load `ARCHITECTURE.md` §§15–17.
- Load UX F1–F4 only to trace missing behaviors; `DESIGN.md` is needed only for
  operator-output assertions.

```toml
id = 14
type = "feature"
chunk = 7
deps = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13]
skeleton = false
files = ["tests/test_math_protection.py", "tests/test_translation_requests.py", "tests/test_math_journey.py", "tests/test_source_math_gate.py", "tests/test_operator_output.py", "tests/test_math_dryrun.py", "tests/test_pipeline.py", "README.md"]
consumes = [
  "FakeOpenAIMessageBatch",
  "translation.result.accepted",
  "translation.result.rejected",
  "translation.reuse.accepted",
  "translation.reuse.rejected",
  "dryrun.self-test.v1",
  "dryrun.cache-audit.v1",
]
produces = []

[[criteria]]
text = "Named focused tests cover any remaining delimiter, corruption, ordering, retry exhaustion, disabled/non-math, legacy, reuse, privacy, and provider-error cases without duplicating production logic."
layer = "integration"

[[criteria]]
text = "Bounded generated cases assert deterministic byte identity and linear-growth behavior with reproducible inputs rather than flaky microbenchmarks."
layer = "unit"

[[criteria]]
text = "Every pre-cycle regression fixture remains present, and only expectations intentionally changed by the protected feature are updated."
layer = "integration"

[[criteria]]
text = "The focused test inventory maps each PRD acceptance criterion to a named unit, integration, or contract test or to its explicit README documentation assertion."
layer = "contract"
```
