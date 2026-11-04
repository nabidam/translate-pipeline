# Code review: recent Quick Pipeline changes — round 2

Review date: 2026-11-03.
Reviewed range: `0f8a071..f87892d`, plus the working-tree final-blank-line cleanup in `scripts/README.md`.
Previous review: [2026-11-02 findings](CODE_REVIEW_RECENT_CHANGES_2026-11-02.md).
Disposition: **NOT PASS** — two high-priority, six medium-priority, and two lower-priority findings remain or were introduced by the fixes.

The fixes were initially uncommitted and became commit `f87892d` during this review. The committed production-code blobs match those inspected initially. The added architecture/runbook documentation was also reviewed. The reviewed snapshot is recorded at `/tmp/opencode/qp-review2-2026-11-03/reviewed_snapshot.json`; SHA-256 of `git diff --binary 0f8a071` is `39cc02bf2706c25f7dc6d37dd1342f025fcdd437856c233d68fcbec0a39082ff`.

No production code was changed by this review. Reproductions used synthetic SQLite databases, temporary files, fake provider clients/process inventories, and local SSH/SCP replacements. No production database, real SSH, or paid API calls were made. PostgreSQL behavior and the runbook's production-verification figures were not independently verified.

## High priority

| ID | Location | Confirmed failure | Required fix |
|---|---|---|---|
| R3 — P1, incomplete | `deploy.sh:48–65` | Unique archives/backups and protected-file exclusions fix the original configuration-loss reproduction, but the remote deployment still has no shared lock. Two different releases both exit zero and pass `main.py` verification while leaving `alpha.py` from release B and `zeta.py` from release A. | Serialize the complete remote extract/restore/verification critical section with a shared deployment lock; retain unique archive/backup names. |
| R4 — P1, incomplete | `scripts/drain_approver.py:51–60,75` | The zero-spend guard depends on caller names: `any("health" in f.function for f in inspect.stack())` bypasses LLM shutdown. A wrapper named `scheduled_health_check` causes one `chat.completions.create` call. Separately, an explicitly disabled source gate is not refused: forcing LLM approval off then automatically approves known corrupt source text. | Remove caller/test-name inspection. Disable semantic approval unconditionally for both supported config spellings, and require a functioning deterministic gate before any approval updates. |

### R4 confirmation and test integrity

Both cases run through the real drain and `ApproverWorker`, with only persistence/provider I/O replaced:

- LLM enabled + functioning source gate + caller named `scheduled_health_check`: **one fake provider call**, followed by `APPROVAL DRAIN COMPLETE`.
- Source gate explicitly disabled + ordinary caller: **no refusal**, and text independently confirmed as `too_many_control_chars` becomes `approved=True`.
- Ordinary caller + legacy `llm: llm_a` + functioning source gate: LLM shutdown and deterministic rejection work. This passing case does not excuse the two failures above.

The original temporary R13 test expects semantic activity and has `health` in its test name. Production call-stack inspection now changes behavior for that test. Remove the production exception; arrange semantic activity directly through `ApproverWorker` in the report test instead of changing the offline drain's guarantees for a test caller.

## Medium priority

| ID | Location | Confirmed failure | Required fix |
|---|---|---|---|
| R5 — P2, shutdown variant | `pdf_ingester.py:365–369`; `ARCHITECTURE.md:1202` | The original `BrokenProcessPool` failure is now propagated and the pool is recreated successfully. However, passing an already shut-down real `ProcessPoolExecutor` raises `RuntimeError: cannot schedule new futures after shutdown`, which is treated as a document failure. Two healthy fixtures become permanently quarantined. This violates the newly documented infrastructure-fault invariant. | Classify executor submission/lifecycle failures before document-error handling; abort without durable document writes and recreate/refuse the unusable executor. Document the actual standard-library exception behavior. |
| R6 — P2, incomplete | `translate_text.py:210–218` | A same-length shadow does not guarantee complete source coverage. PySBD omits leading shadow whitespace, so `paragraph[span.start:span.end]` discards a leading corrupt prefix. A natural parser-crash fixture changes from **63 control characters to 1**; its original text is `too_many_control_chars`, but all nine emitted chunks pass the gate. | Use contiguous original-text slices covering prefixes, inter-span gaps, and tails; do not strip corruption evidence. Use a raw fallback when complete coverage cannot be established. |
| R9 — P2, incomplete | `scripts/fix_domain_case.py:121–144`; `rebuild_dataset_metrics.py:49–75` | Immediate metric merging works, but exported CSV labels remain unchanged and no reconciliation/resume procedure was added. After merging `physics=2` and `Physics=1`, the canonical clean cap of 3 is blocked. Rebuilding metrics from unchanged, schema-valid exports restores `physics=2`, `Physics=1`, reopening that cap. | Reconcile both export artifacts with canonical labels and document/enforce the safe migration/rebuild/resume sequence; test that a subsequent metric rebuild preserves the cap. |
| R12 — P2, incomplete | `scripts/check_ingestion_health.py:103–110` | Two Python daemons beneath one shell are now counted correctly. But two actual `python main.py` entrypoints in a parent/child relationship are still collapsed into one because every non-launcher parent is treated as a worker owner. | Identify actual entrypoints explicitly; collapse only known launcher wrappers, not a distinct daemon merely because its parent is another daemon. |
| R16 — P2, incomplete | `scripts/watch_pipeline.py:89–96` | Repository/entrypoint matching remains substring-based. A sibling checkout `quick_pipeline_backup/main.py`, an unrelated absolute `main.py` launched with this repository as cwd, and `rg main.py <repository>` are all reported as pipeline processes. An idle instance can still appear running. | Resolve the actual script argument against cwd and compare exact allowed entrypoint paths. Share this identity rule between both monitors and test sibling paths and command mentions. |
| R20 — P2, new runbook defect | `docs/RUNBOOK_INGESTION_AND_MONITORING.md:152–159`; `scripts/drain_approver.py:38–86` | The new runbook advertises `--max-chunks 50000 --workers 8`, but the drain has no argument parser and ignores both flags. A two-row fixture invoked with `--max-chunks 1` updates **both rows**. Operators cannot rely on the documented work bound. | Document the supported configuration-based invocation, or implement and enforce the advertised options. Unsupported arguments must not silently permit unbounded mutation. |

### Contract confirmations

- **R5:** `ARCHITECTURE.md:1202` says infrastructure failures “must never quarantine innocent documents.” The code re-raises only `BrokenProcessPool`, then calls `_quarantine(..., f"split_error: {e}")` for the shutdown `RuntimeError`. The shutdown probe deliberately supplies a closed executor; it does not claim that normal `run_forever` execution spontaneously closes its current pool.
- **R6:** `CONVENTIONS.md:61–65` assigns “any rejecting / dropping / cleaning / filtering rule” to the approver's source gate. `ARCHITECTURE.md:1198` additionally promises that all control characters remain intact. Slicing only returned span ranges at `translate_text.py:215` removes 62 original control characters before approval.
- **R9:** The reproduction uses CSV schemas accepted by the existing metric rebuilder. It verifies the immediate merge first, then executes the real `collect_metrics`/`replace_metrics` path. It is not a mock of cap accounting.

## Lower priority

| ID | Location | Confirmed behavior | Required fix |
|---|---|---|---|
| R8 — P3, residual validation gap | `scripts/fix_domain_case.py:65–71` | The original SQL injection is closed by safe-prefix extraction and quoting, but the entire tag is not validated. `--tag "review AS SELECT other"` silently becomes `review` and relabeling commits. A 50-character ASCII tag is also accepted even though `documents_bak_` makes its identifier 64 bytes, beyond PostgreSQL's standard 63-byte limit. Server-side truncation/collision behavior was not integration-tested. | Use a full-string match and bound the complete identifier, including its prefix; an ASCII tag limit of 49 fits both backup names. Reject rather than silently truncate invalid input. |
| R15 — P3, new CSV boundary failure | `scripts/watch_pipeline.py:120–131` | Multiline quoted fields now count correctly. But a valid CSV with one field exceeding the default `csv.field_size_limit()` of 131,072 characters raises `csv.Error`; the broad catch reports an existing, nonempty file as **0 rows and 0.0 MB**. | Support an explicit appropriate field limit, or report row count as unknown/error while preserving the known file size. Do not convert read errors into successful zero-row measurements. |

## Disposition of every previous finding

“Resolved” below means the reported failure was rechecked locally, not that these paths were certified against production infrastructure.

| Previous ID | Round-2 disposition |
|---|---|
| R1 | Resolved: protected backup failure aborts before extraction; existing configuration is preserved. |
| R2 | Resolved: remote tar failure propagates after restoration. |
| R3 | Partial: configuration-loss reproduction fixed; concurrent mixed-release deployment remains. |
| R4 | Partial: normal modern/legacy LLM shutdown works; caller-name bypass and disabled-gate auto-approval remain. |
| R5 | Partial: broken-pool propagation/recreation verified; newly documented shutdown isolation fails. |
| R6 | Partial: original interior-control regression passes; leading corruption evidence is still lost. |
| R7 | Resolved: `Ёё` included in bibliography patterns; committed bibliography regression passes. |
| R8 | Injection resolved; full-tag validation and complete identifier-length bounds remain incomplete. |
| R9 | Immediate DB metric merge resolved; CSV/rebuild cap consistency remains incomplete. |
| R10 | Resolved: `psutil` declared and locked; isolated health `--help` succeeds. |
| R11 | Resolved: discovered disk paths are compared with DB relative-path identities. |
| R12 | Shared-shell reproduction resolved; actual parent/child daemon entrypoints are still collapsed. |
| R13 | Report wording resolved: recorded translation submissions are no longer proof of zero spend. See R4 for the test-dependent drain exception. |
| R14 | Resolved: historical completed batches produce `NO ACTIVE BATCHES`, not a zero-spend guarantee. |
| R15 | Multiline row-count reproduction resolved; valid long-field CSV failure remains. |
| R16 | Basic unrelated-project exclusion added; exact repository/entrypoint identity remains incomplete. |
| R17 | Resolved: eligible-work completion distinguishes remaining capped/error rows without bypassing caps. |
| R18 | Resolved: disk inventory refreshes each watch iteration. |
| R19 | Resolved: null quarantine reasons render with a fallback string. |
| Canary blocker | Resolved: stale `norm_text` reference replaced with `res.text`; no-network smoke reaches the gate after logging raw length; Ruff reports no `F821`. |

## Validation results and limits

| Check | Result |
|---|---|
| Existing repository suite | **407 passed**, with external socket connections forbidden and dotenv loading disabled. |
| Original temporary review reproductions | **18 passed**. Their passage alone does not validate the new variants or the caller-name exception. |
| New second-turn probes | **14 failed, 4 passed**. Failures correspond to the ten findings above, including parameterized cases. |
| Combined temporary probes | **14 failed, 22 passed** across 36 cases. |
| Math-protection self-test | **PASS**. |
| Read-only chunk-cache audit, limit 1000 | **PASS**: 567 chunks examined; zero round-trip failures. |
| `uv lock --check --offline` | **PASS**. No dependency installation or paid calls. |
| `bash -n deploy.sh` | **PASS**. Actual remote shell/filesystem behavior remains untested. |
| Ruff, default repository configuration | **118 diagnostics**, versus **120** at `0f8a071` under the same command/configuration. The canary's `F821` is gone; no green lint gate is claimed. |
| Mypy on eight changed Python modules, `--ignore-missing-imports` | **25 errors** including followed imports, versus **24** at `0f8a071`. The new `_SPAN_SEGMENTERS` cache at `translate_text.py:10` lacks an annotation. Other baseline failures remain. |
| `git diff --check 0f8a071` | **FAIL**: trailing Markdown hard-break spaces at `docs/RUNBOOK_INGESTION_AND_MONITORING.md:3–4`. Checking only the remaining uncommitted diff would miss these committed additions. |

Only R7 adds a regression to the committed `tests/` suite. Move the confirmed second-turn probes into the repository with their fixes, and retain the passing recovery/canary/metric-merge controls. Large-export refresh latency was not benchmarked; the CSV replacement now reads both complete exports on each refresh.

## Reproduction artifacts

New probes and their result manifest are review-environment artifacts, not committed application changes:

- `/tmp/opencode/qp-review2-2026-11-03/test_second_turn_regressions.py`
- `/tmp/opencode/qp-review2-2026-11-03/regression-results.xml`
- `/tmp/opencode/qp-review2-2026-11-03/reviewed_snapshot.json`
- `/tmp/opencode/qp-review2-baseline-vu1grykh/` — baseline/current Ruff JSON and baseline mypy output.

The new suite uses real worker/domain functions. Only external I/O, process inventory, extraction input, and deployment scheduling are replaced. Its deployment probe uses real git archives and tar extraction, with a bounded pause between archive members; it accepts either serialized deployments or a safe refusal of a concurrent deployment.

While the temporary files remain available, rerun all probes from the repository:

```bash
TMPDIR=/tmp/opencode PYTHONPATH=/home/dev/projects/quick_pipeline .venv/bin/python -B -m pytest -q \
  /tmp/opencode/qp-review-ingestion-38a6386/test_review_regressions.py \
  /tmp/opencode/qp-review-38a6386.ElatKS/test_scoped_review.py \
  /tmp/opencode/qp-review2-2026-11-03/test_second_turn_regressions.py \
  -p no:cacheprovider --basetemp=/tmp/opencode/qp-review2-2026-11-03/rerun-cases --tb=short
```

**Release recommendation: do not mark PASS or rely on the offline-drain/deployment guarantees until the confirmed defects are fixed and their regressions pass.**
