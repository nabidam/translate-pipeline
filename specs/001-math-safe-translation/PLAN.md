---
status: gate-passed
---

# Math-Safe Scientific Translation Implementation Plan

## Delivery contract

This cycle optimizes for the shortest safe path into the operational pipeline.
There are no demo gates, manual walkthroughs, release walkthroughs, or
live-provider canaries. Focused tests may run while a chunk is implemented, but
the full regression suite runs once, at the end, followed by the two required
read-only dry runs and `git diff --check`.

There are no `SPIKE:` markers in `ARCHITECTURE.md`, so implementation starts
directly with the walking-skeleton milestone. Keep each chunk near 300 lines of
new code in total; Phase 4 must split any chunk whose concrete task estimate
would exceed that ceiling. Do not begin ranked-backlog work.

## Milestone 1 — Walking skeleton

The first milestone spans Chunks 1–3. At its end, one equation-bearing chunk
travels through the real extractor, durable request envelope, provider adapter,
fresh syncer instance, protected validation, exact restoration, and `DONE`
transition using the production module composition with the architecture's
in-process database and provider seams. The provider is fake; the protection,
request, persistence, correlation, validation, restoration, and worker code are
not.

## Chunk 1 — Pure math-protection contract

**Files touched**

- `math_protection.py` (new)
- `tests/test_math_protection.py` (new)
- `pyproject.toml`
- `uv.lock`

**Requirements**

- Add closed dataclasses/enums for Manifest v1, span records, mask results, and
  validation results.
- Discover parser-valid and confidently delimited literal TeX from the raw
  string before normalization; keep selected spans ordered and non-overlapping.
- Generate deterministic, collision-free placeholders and canonical manifest
  JSON exactly as specified in `ARCHITECTURE.md`.
- Implement protected validation, fixed rejection precedence, restoration, and
  restored-candidate validation for legacy/reuse callers.
- Implement formula-only classification from source text with discovered spans
  removed.
- Add Hypothesis as the only new development dependency.

**Acceptance**

- `[unit]` AC-K1, AC-K2, AC-K3, AC-V6, NFR-01, and NFR-02 pass against named
  examples and generated Unicode inputs.
- `[unit]` Every rejection reason and manifest invariant has a direct example;
  repeated evaluation produces identical serialized results.
- `[unit]` The module imports no application I/O, persistence, logging,
  configuration, or provider module.

**Do not**

- Do not normalize, repair, render, or semantically parse raw formula contents.
- Do not add a second parser, corpus benchmark, database access, or logging.
- Do not change existing non-math behavior in this chunk.

## Chunk 2 — Durable request envelope before submission

**Files touched**

- `models.py`
- `db_manager.py`
- `migrate_translation_requests.py` (new)
- `tests/test_translation_requests.py` (new)
- `README.md`

**Requirements**

- Add `TranslationRequest` and its relationships, lifecycle enum, constraints,
  indexes, canonical manifest storage, reason, and timestamps.
- Add repository operations that allocate `request_no` while the chunk is
  locked, persist `prepared` rows before provider upload, link them atomically
  to an `APIBatch`, and abandon local failures without consuming a result
  attempt.
- Add an idempotent PostgreSQL migration for the table, indexes, and immutable
  contract-field trigger while keeping `Base.metadata.create_all` useful for
  clean installations and SQLite tests.
- Document the upgrade command and rollback-free feature-disable behavior.

**Acceptance**

- `[integration]` A prepared protected request and its exact canonical manifest
  survive closing and reopening the SQLAlchemy session.
- `[integration]` Provider upload is not attempted when prepared-row commit
  fails; successful linking transitions the same row to `submitted`.
- `[integration]` Contract-field mutation is rejected at the portable service
  boundary; PostgreSQL DDL contains the production backstop.
- `[integration]` Re-running the migration is a no-op and existing rows/tables
  remain intact.

**Do not**

- Do not store parsed manifest fields in separate query columns.
- Do not reconstruct, update, or repair a request manifest after preparation.
- Do not replace the existing migration approach or introduce Alembic.

## Chunk 3 — Walking-skeleton submission, restart, and restoration

**Files touched**

- `translate_batch.py`
- `worker_extractor.py`
- `worker_syncer.py`
- `main.py`
- `config.yaml`
- `tests/fakes.py` (new)
- `tests/test_math_journey.py` (new)

**Requirements**

- Load and validate the effective feature flag and contract version at startup.
- For enabled math input, mask before building the provider line, persist the
  exact request envelope, submit only masked prose, and link by
  `(batch_id, custom_id)`.
- Keep disabled/plain request construction and result parsing byte-compatible
  with the established path.
- Implement the accepted protected-result path: load the persisted manifest,
  validate, restore, verify, and commit request `accepted` plus chunk `DONE`
  and restored `fa_text` in one transaction.
- Add `FakeOpenAIMessageBatch` with the exact upload/create/poll/download wire
  contract needed by the happy path.
- Prove restart by discarding workers/session after submission and constructing
  a fresh syncer.

**Acceptance**

- `[contract]` The fake rejects a protected request containing raw selected TeX
  or a line that differs from External Wire Contract v1.
- `[e2e@final]` AC-K6 passes end to end through production modules: the manifest
  is durable, restart does not reconstruct it, and persisted `fa_text` contains
  exact raw spans and no placeholders.
- `[integration]` AC-V2 and AC-V3 prove disabled and non-math compatibility.
- `[integration]` A failed acceptance transaction leaves the request/chunk
  retryable and never partially `DONE`.

**Do not**

- Do not add a gate-only application entry point or a live provider call.
- Do not put raw spans or manifests in the provider payload or routine logs.
- Do not deepen every rejection/reuse branch before the skeleton works.

## Milestone 2 — Safety paths and compatibility

## Chunk 4 — Rejection, retry, legacy, and reuse safety

**Files touched**

- `worker_extractor.py`
- `worker_syncer.py`
- `db_manager.py`
- `tests/fakes.py`
- `tests/test_math_journey.py`
- `tests/test_translation_requests.py`

**Requirements**

- Route every protected validation failure through the existing bounded attempt
  lifecycle with stable reason, retry/terminal disposition, and per-line
  isolation.
- Handle missing/corrupt protected manifests fail-closed.
- Classify requests with no request row as legacy; validate raw spans exactly
  and route a mismatch through the enabled protected retry path.
- Treat source-hash hits as untrusted candidates; validate against each
  duplicate's current raw source before immediate reuse or fan-out.
- Correlate unordered, missing, duplicate, malformed, and unknown provider lines
  without allowing one line to update another request.

**Acceptance**

- `[integration]` AC-K4, AC-K5, AC-K7, AC-K8, and AC-V7 pass for retry and
  terminal limits, including a newly constructed syncer after rejection.
- `[contract]` The provider fake emits reversed output/error lines and all
  documented terminal/error shapes; correlation remains by
  `(batch_id, custom_id)`.
- `[integration]` An invalid canonical or cached result is never fanned out,
  exported, or stored as `DONE`.
- `[integration]` A valid legacy result may complete; a mismatching legacy result
  creates its next protected request with a durable manifest.

**Do not**

- Do not create a parallel retry queue or change `max_chunk_retries` semantics.
- Do not trust source-hash equality as proof that Persian math is safe.
- Do not let one malformed provider line roll back accepted sibling lines.

## Chunk 5 — Source policy and operator contract

**Files touched**

- `source_gate.py`
- `worker_approver.py`
- `translate_batch.py`
- `main.py`
- `operator_output.py` (new)
- `tests/test_source_math_gate.py` (new)
- `tests/test_operator_output.py` (new)

**Requirements**

- Make the deterministic source gate use the protection core's span discovery
  and prose count when the feature is enabled.
- Update approval and translation prompts so equation-bearing prose proceeds,
  formula-only input is rejected, placeholders are preserved, and raw formula
  copying/repair is never requested on protected calls.
- Emit startup state/version and structured count/reason records using stable
  event keys and identifiers; keep routine logs free of full text and raw spans.
- Centralize terminal semantic tokens and line/report formatting in
  `operator_output.py`; plain-text labels remain sufficient when color is
  unavailable.

**Acceptance**

- `[unit]` AC-V4 and AC-V5 pass for supported and confidently delimited malformed
  TeX with the configured minimum prose threshold.
- `[integration]` AC-V1 and AC-V10 show enabled/disabled state, identifiers,
  attempt, and disposition without source, target, secret, or manifest content.
- `[unit]` File-log and non-color output preserve the same event keys and
  meanings as styled terminal output.

**Do not**

- Do not let the optional approval LLM override deterministic formula-only
  rejection.
- Do not add a dashboard, interactive prompt, progress animation, or color-only
  status.
- Do not log provider bodies, manifest JSON, or raw protected spans.

## Chunk 6 — Read-only verification adapters and limitation docs

**Files touched**

- `math_protection_dryrun.py` (new)
- `operator_output.py`
- `tests/test_math_dryrun.py` (new)
- `README.md`

**Requirements**

- Add mutually exclusive self-test and bounded chunk-cache audit modes with
  deterministic count-first reports and bounded failure identifiers.
- Keep the command import graph free of database, provider, HTTP, dotenv,
  worker, postprocess, and writable-artifact modules.
- Stream cache JSONL read-only, require a positive explicit limit, and fail on
  invalid arguments, no records, malformed required input, or any round-trip
  mismatch.
- Cover every delimiter, malformed-confident input, repeat/collision case, and
  protected-response rejection class in the non-empty built-in fixture set.
- Document the recognized-literal-TeX boundary and compiled-PDF/rendered-equation
  limitation.

**Acceptance**

- `[e2e@final]` AC-V8 and AC-V9 produce the S2/S3 report hierarchy and correct
  exit codes without database connections, writes, mutations, or network calls.
- `[unit]` A bounded cache audit examines no more than the requested count and
  prints no full source or raw formula content.
- `[contract]` Import-graph checks reject forbidden adapters; write/network
  sentinels remain untouched in both modes.
- `[docs]` AC-V11 is stated plainly in `README.md`.

**Do not**

- Do not add an apply/submit mode, implicit default path, or unbounded scan.
- Do not persist reports or reuse application startup/configuration.
- Do not treat an empty fixture set or empty cache as success.

## Milestone 3 — Focused hardening and final evidence

## Chunk 7 — Complete regression coverage and final verification

**Files touched**

- `tests/test_math_protection.py`
- `tests/test_translation_requests.py`
- `tests/test_math_journey.py`
- `tests/test_source_math_gate.py`
- `tests/test_operator_output.py`
- `tests/test_math_dryrun.py`
- `tests/test_pipeline.py`
- `README.md`

**Requirements**

- Close remaining named delimiter, manifest corruption, retry exhaustion,
  request-ordering, disabled-mode, non-math, legacy, source-hash fan-out,
  privacy, and provider-error cases without duplicating production logic in
  tests.
- Add bounded generated inputs that measure deterministic linear behavior and
  memory without flaky microbenchmarks.
- Preserve every pre-cycle regression fixture and update only expectations
  intentionally changed by the protected path.
- Run the completion sequence exactly once after focused work is complete.

**Acceptance**

- `[unit/integration/contract]` Every PRD acceptance criterion has a passing
  named test or documentation assertion at its designated layer.
- `[e2e@final]` F1–F4 pass through the architecture's pytest journey harness; no
  test contacts a live provider or production database.
- `[final]` The following commands all exit zero, in order:

```bash
uv run pytest -q
uv run python math_protection_dryrun.py --self-test
uv run python math_protection_dryrun.py --chunks-dir translate_chunks --limit 1000
git diff --check
```

- `[final]` Self-test completes within the PRD budget; the bounded audit meets
  the latency and memory budgets on the release host; no rejected protected
  result reaches `DONE`.

**Do not**

- Do not add a demo gate, manual walkthrough, live-provider canary, or a second
  full-suite invocation.
- Do not weaken or skip an existing regression to make the sequence pass.
- Do not implement ranked-backlog parser/OCR work.

## Requirement-to-chunk map

| Requirement group | Serving chunks |
|---|---|
| FR-K1–K2, Manifest/Mask/Restore contracts | 1 |
| FR-K3, durable immutability and restart envelope | 2–3 |
| FR-K4–K6, validation and bounded disposition | 3–4 |
| FR-K7, cache and fan-out safety | 4 |
| FR-V1–V2, flag and compatibility | 3, 5 |
| FR-V3, formula-only policy | 1, 5 |
| FR-V4, legacy requests | 4 |
| FR-V5, operator feedback | 5 |
| FR-V6–V7, read-only dry runs | 6 |
| FR-V8, compiled-PDF limitation | 6 |
| NFR-01–NFR-05, exactness/determinism/durability/compatibility/complexity | 1–4, 7 |
| NFR-06–NFR-08, latency/memory/read-only behavior | 6–7 |
| NFR-09–NFR-10, privacy and dependency discipline | 1, 5–7 |
| NFR-11, expedited delivery verification | 7 |
