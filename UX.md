# Math-Safe Scientific Translation UX

## Experience boundary

This cycle changes an operator-facing command-line pipeline, not an end-user application. The interface is the existing daemon console and two read-only dry-run reports. There are no screens, menus, modals, interactive prompts, or dashboards to add. PostgreSQL, retained batch artifacts, and normal log files remain the durable inspection surfaces.

The operator must be able to answer four questions without reading source code:

1. Is math protection enabled for newly submitted work?
2. Did protected requests survive submission, restart, validation, and restoration?
3. Why was a response rejected, and will it retry or fail terminally?
4. Can the protection contract round-trip built-in and sampled real inputs without changing data or contacting a provider?

## Screen inventory

| ID | View | Purpose | Entry points |
|---|---|---|---|
| S1 | Daemon operations view | Run the normal pipeline and expose protected submission, restart recovery, validation, restoration, reuse, retry, and terminal failure through concise structured logs and the existing status summary. | Start `main.py`, `main.py --once`, or `main.py --poll-only`; inspect the configured log file. |
| S2 | Built-in self-test report | Exercise representative masking, validation, and restoration fixtures without database access, file mutation, or network calls. | Run `math_protection_dryrun.py --self-test`. |
| S3 | Chunk-cache audit report | Scan a bounded number of existing source chunks, group their parse/protection outcomes, and prove exact mask→restore round trips without mutation or network calls. | Run `math_protection_dryrun.py --chunks-dir <path> --limit <count>`. |

## Navigation map

```text
Operator shell
├── normal operation / restart / drain ──> S1 Daemon operations view
├── contract sanity check ───────────────> S2 Built-in self-test report
└── real-source audit ───────────────────> S3 Chunk-cache audit report

S1 validation reason ──> run S2 to check the contract
                     └─> run S3 to compare against bounded real sources

S2 or S3 nonzero exit ──> inspect reason summary and sample identifiers
                      └─> fix or disable rollout; do not submit from the dry run
```

The views do not link to or launch one another. Commands remain explicit so a diagnostic action cannot accidentally start the daemon or submit provider work.

## S1 — Daemon operations view

### Purpose and entry points

S1 is the existing streaming console/log experience for normal, one-cycle, and poll-only execution. Math-safe behavior appears as additions to the current startup, batch, retry, and status records rather than a separate mode.

### Text wireframe

From top to bottom:

1. **Startup identity**
   - Pipeline name and selected run mode.
   - Configuration source and safe operational settings.
   - Math-protection state and manifest contract version.
   - No secret values, source text, raw formula contents, or full provider payloads.
2. **Recovery summary**
   - Count of transient submissions recovered.
   - Count of in-flight protected batches available for polling.
   - Any manifest compatibility or corruption problem, identified by batch and chunk identifier.
3. **Cycle activity**
   - Existing ingest, approve, poll, synchronize, and submit phases.
   - Protected-request counts grouped by parse/protection status.
   - Completed-response counts grouped by validation/restoration result.
   - Reuse counts split into accepted and rejected cached translations.
4. **Actionable exception records**
   - Stable validation reason key.
   - Batch and chunk identifier.
   - Attempt number and disposition: retry pending or terminal failure.
   - No raw protected span or translated prose.
5. **Existing status summary**
   - Chunk-state and approval-state totals.
   - Math validation/retry activity is summarized separately when nonzero.
6. **Next-cycle timing or process exit**
   - Poll delay and in-flight count for a daemon.
   - Single-cycle completion for `--once`.

The eye goes first to the run mode and math-protection state at startup, then to any validation reason record, then to the status summary.

The primary action is operational: allow the daemon to continue when results validate; investigate a stable reason and affected identifiers when they do not.

### States

- **Loading:** startup and provider polling state the phase and identifiers being processed; they do not display an indeterminate animation.
- **Empty:** zero protected spans is a normal summarized outcome; zero in-flight batches keeps the existing idle/backoff behavior.
- **Error:** recoverable provider or validation failures state the retry disposition. Corrupt or missing required manifests fail closed for the affected protected request and never become `DONE`. A process-level startup/configuration failure exits with a concise reason.

### Density and hierarchy

- One glance: run mode, protection enabled/disabled, contract version, counts, stable reason, retry disposition.
- One log search away: every event for a batch or chunk identifier.
- Deliberately buried: full exception traces at diagnostic log level; retained request artifacts on disk; database inspection for row-level history.
- Never shown: API keys, database credentials, complete request/response bodies, raw formula text in validation errors.

## S2 — Built-in self-test report

### Purpose and entry points

S2 gives an operator a fast, deterministic check of the standalone protection contract. It is read-only and requires neither pipeline configuration nor a live database or provider.

### Text wireframe

From top to bottom:

1. **Invocation summary**
   - Mode: self-test.
   - Math-protection contract version.
   - Declared guarantees: no writes and no network calls.
2. **Fixture outcome counts**
   - Total fixtures.
   - Counts by parse/protection status.
   - Counts by expected validation reason.
   - Exact round-trip pass/fail counts.
3. **Failure details, only when present**
   - Fixture identifier.
   - Stage: mask, validate, or restore.
   - Stable reason key.
   - Expected versus observed category, without dumping secrets or unrelated content.
4. **Final result**
   - `PASS` with a zero exit status only when every expected outcome and every round trip matches.
   - `FAIL` with a nonzero exit status when any assertion, parse expectation, validation expectation, or round trip differs.

The eye goes first to the final result and exact round-trip count, then to any failing fixture identifier.

The primary action is to use the exit status as a verification signal; on failure, inspect the first stable reason and fixture identifier.

### States

- **Loading:** not applicable beyond immediate fixture processing; the report remains bounded and local.
- **Empty:** an empty fixture set is an error, not a pass.
- **Error:** invalid arguments or an internal exception produce a nonzero exit and a concise error category. Partial execution cannot report `PASS`.

### Density and hierarchy

- One glance: contract version, fixture total, round-trip total, final result.
- One scroll away: grouped status and reason counts.
- Deliberately buried: per-fixture success records; only failures expand into individual details.

## S3 — Chunk-cache audit report

### Purpose and entry points

S3 tests the masking/restoration boundary against existing chunk-cache data without opening a database transaction, changing a file, or submitting an API request. The scan is bounded by an explicit positive limit.

### Text wireframe

From top to bottom:

1. **Invocation summary**
   - Mode: chunk-cache audit.
   - Resolved cache directory.
   - Requested limit and protection contract version.
   - Declared guarantees: no writes and no network calls.
2. **Discovery summary**
   - Cache files discovered and readable.
   - Chunks examined, capped at the requested limit.
   - Files or records skipped as unreadable or malformed.
3. **Outcome counts**
   - Counts by parse/protection status, including no recognized spans.
   - Recognized protected-span total.
   - Exact mask→restore pass/fail counts.
4. **Failure samples, only when present**
   - Bounded list of document/chunk identifiers or cache file/record positions.
   - Stable parse, manifest, or round-trip reason.
   - No full source text or raw formula content.
5. **Final result**
   - `PASS` with zero exit only when at least one record was examined and every examined source round-tripped exactly.
   - `FAIL` with nonzero exit for any round-trip mismatch, malformed required input, invalid arguments, inaccessible directory, or zero examined records.

The eye goes first to examined-versus-requested counts and the final result, then to the first failure sample.

The primary action is to decide whether the enabled rollout is safe for the sampled corpus. The command itself never offers an apply or submit action.

### States

- **Loading:** for a large cache, periodic count-only progress may state examined records without printing source content.
- **Empty:** no files or no examined records is a nonzero failure with an explicit `no_records` reason.
- **Error:** unreadable or malformed cache input is counted and makes the run fail closed; reaching the requested limit is a successful bounded stop, not truncation failure.

### Density and hierarchy

- One glance: path, requested/examined count, round-trip failures, final result.
- One scroll away: grouped parse/protection counts and bounded failure identifiers.
- Deliberately buried: individual successes and full source records; existing cache files remain the detailed evidence.

## Key flows

### F1 — Kernel journey: protected submission, restart, restoration, reuse, and rejection

1. In **S1**, the operator starts the daemon and sees math protection enabled with a manifest contract version; the system continues the established pipeline lifecycle.
2. In **S1**, an approved equation-bearing prose chunk reaches submission; the system masks recognized raw spans, persists the immutable manifest with the request, and logs the protected-request count without logging span contents.
3. In **S1**, the provider batch is accepted; the system links the submitted chunk to the batch while keeping the manifest durable.
4. The process stops and later restarts. In **S1**, the operator sees recovery and in-flight summaries; the system reloads the persisted request manifest rather than reconstructing it from normalized or changed text.
5. In **S1**, synchronization receives a translation; the system checks expected placeholder identity, uniqueness, sequence, unknown placeholders, and target-only TeX, then restores the exact raw spans before saving `fa_text`.
6. In **S1**, the operator sees the successful validation/restoration count; the system marks the chunk `DONE` and keeps the existing export handoff.
7. Later, an identical source appears. In **S1**, the operator sees an accepted reuse count; the system validates the cached Persian text against the current raw source before copying it to the duplicate.
8. A different provider response omits, duplicates, reorders, or invents a placeholder or adds target-only literal TeX. In **S1**, the operator sees the stable validation reason and attempt disposition; the system does not save it as `DONE`, returns the chunk to normal bounded retry, and marks it terminally `FAILED` only after exhaustion.

### F2 — Disable protection without changing the legacy path

1. Before startup, the operator disables the existing math-protection feature flag.
2. In **S1**, the operator starts the daemon and sees protection explicitly disabled.
3. In **S1**, non-math and math-containing chunks follow the pre-cycle request/result lifecycle; the system does not create new protected manifests or impose placeholder validation.
4. In **S1**, existing in-flight protected batches remain synchronizable from their persisted manifests; disabling new protection does not make durable submitted work unreadable.
5. In **S1**, the operator sees the ordinary status summary and no false protected-validation failures for new unprotected work.

### F3 — Verify the local contract before rollout

1. In **S2**, the operator starts the self-test and sees local/read-only guarantees plus the contract version.
2. In **S2**, the system exercises supported delimiters, malformed but confidently delimited spans, collisions, repeats, and invalid response shapes.
3. In **S2**, the operator sees grouped outcomes and a zero exit only when every fixture behaves as expected and every valid mask→restore result is byte-identical.
4. On any mismatch, **S2** reports `FAIL` with the fixture identifier and stable reason; the operator stops rollout and does not need to clean up data because the command made no writes.

### F4 — Audit a bounded sample of real chunk-cache data

1. In **S3**, the operator supplies the existing chunk-cache directory and a positive record limit.
2. In **S3**, the system reads up to that limit, protects each source locally, restores it immediately, and accumulates counts without opening a database connection or provider client.
3. In **S3**, the operator sees counts by parse/protection status and a bounded list of any failing identifiers.
4. **S3** exits zero only when records were examined and every examined source round-tripped byte-identically; otherwise it exits nonzero and the operator stops rollout.

## Cross-view hierarchy and disclosure

- The daemon view answers operational state and disposition; it does not become a formula debugger.
- The self-test view answers whether the contract behaves on known cases; it does not inspect production data.
- The cache-audit view answers whether real source samples round-trip; it does not validate model output or mutate pipeline state.
- Stable machine-searchable reason keys appear beside short operator explanations. Detailed raw content remains in its existing protected storage location and is never copied into routine logs.
- Success is summarized; failures receive identifiers and reasons. This preserves the pipeline’s dense terminal style while keeping the next operator action obvious.
