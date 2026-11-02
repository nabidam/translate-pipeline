# Code review: recent Quick Pipeline changes

Review date: 2026-11-02.
Reviewed range: `2bc3744..38a6386` (changes since the October 24 review).
Disposition: fix the high-priority deployment, ingestion, and offline-spend defects before using these paths in production.
No production code was changed during this review. Reproductions used temporary files, SQLite, fake provider clients, and local SSH/SCP replacements; no production database, SSH, or paid API calls were made. PostgreSQL behavior was not integration-tested.

## High priority

| ID | Location | Confirmed failure | Required fix |
|---|---|---|---|
| R1 — P1 | `deploy.sh:50` | A failed protected-file backup is swallowed by `\|\| true`. With `cp` failing, deployment exits successfully and replaces production `config.yaml` with the committed configuration. | Abort before extraction if an existing protected file cannot be backed up; preferably exclude protected files from extraction. |
| R2 — P1 | `deploy.sh:52–54` | Failed extraction is masked by subsequent restoration. A failing `tar` still yields exit zero when unchanged `main.py` matches, leaving other files stale. | Preserve and propagate extraction failure while performing restoration/cleanup. |
| R3 — P1 | `deploy.sh:50,54` | Concurrent deployments share the same backup path. One deployment backs up the other deployment's temporarily extracted configuration; both succeed and the original production configuration is lost. | Serialize the remote critical section and use unique archive/backup paths. |
| R4 — P1 | `scripts/drain_approver.py:64` | Supported `approval.llm.enabled: true` configuration makes the advertised offline, zero-spend drain call `chat.completions.create`. One call was reproduced with a fake provider. | Explicitly disable/refuse semantic LLM approval and require a functioning deterministic gate. |
| R5 — P1 | `pdf_ingester.py:354–356` | A broken process pool permanently quarantines every subsequent healthy PDF. Three fixtures become quarantined and are excluded from the next cycle; the baseline creates no permanent document rows for the same infrastructure failure. | Keep infrastructure failures retryable, abort the affected cycle, and recreate the pool rather than quarantining healthy documents. |

## Medium priority

| ID | Location | Confirmed failure | Required fix |
|---|---|---|---|
| R6 — P2 | `translate_text.py:196–198` | The SBD retry persists sanitized text, removing the evidence used by the corruption gate. A prefix with 61 corrupt controls changes from `too_many_control_chars` to an accepted chunk with zero controls. Legitimate soft-hyphen evidence is also removed. This conflicts with `CONVENTIONS.md:61–65`, which assigns cleaning/filtering rules to the approver's source gate. | Segment a same-length shadow string but emit slices of the original text, or use a raw-text fallback. Offset-based slicing was locally verified to preserve all original bytes. |
| R7 — P2 | `preprocess_translations.py:46–47` | New surname classes omit `Ёё`. A genuine three-entry bibliography using Фёдоров, Сёмёнов, and Пётров changes from three matches and `reference_like` in the baseline to zero matches and acceptance. | Include supported Cyrillic letters in initials/surnames and add the bibliography regression. |
| R8 — P2 | `scripts/fix_domain_case.py:89,96` | `--tag` is interpolated into SQL without identifier validation. A crafted tag changes the backup selection to unrelated Chemistry rows while the Physics relabel commits. The exact statement was exercised with SQLite named parameters; PostgreSQL compilation was also checked, not live execution. | Validate bounded identifier-safe tags and quote identifiers correctly. |
| R9 — P2 | `scripts/fix_domain_case.py:102–106` | Relabeling documents/chunks leaves `dataset_metrics` under the old label. After `physics` becomes `Physics`, an existing 160,000-row clean count is invisible to the canonical cap lookup in `domain_limits.py:46–60`. | Preserve/merge matching metric counts during label consolidation and reconcile the export/rebuild strategy before resuming capped work. |
| R10 — P2 | `scripts/check_ingestion_health.py:35`; `scripts/watch_pipeline.py:43` | Both monitors import undeclared `psutil`, absent from `pyproject.toml` and `uv.lock`. An isolated environment without that extra fails with `ModuleNotFoundError`, even for health `--help`. | Declare the runtime dependency and update the lockfile. |
| R11 — P2 | `scripts/check_ingestion_health.py:309–310` | Progress compares global counts rather than file identities. A DB containing `physics/old.pdf` and disk containing unseen `physics/new.pdf` reports 100% complete with zero remaining. | Compare discovered disk relative paths with document identities in the DB. |
| R12 — P2 | `scripts/check_ingestion_health.py:69,90` | Two Python daemons launched beneath one `bash -c` wrapper collapse into one root instance; the diagnostic incorrectly reports exactly one daemon. | Identify actual Python entrypoints and collapse only known one-to-one launcher wrappers. |
| R13 — P2 | `scripts/check_ingestion_health.py:356–357` | A semantic approval request does not create any of the three queried translation-submission records. After one approval call, the report still prints `ZERO SPEND CONFIRMED`. | Describe these as recorded translation-submission counters, not proof of zero spend. |
| R14 — P2 | `scripts/watch_pipeline.py:273–274` | Completed batches produce `ZERO-SPEND GUARD (SAFE)` because only active batches are considered. Historical paid activity cannot establish zero spend. | Report no active batches rather than confirmed spend safety. |
| R15 — P2 | `scripts/watch_pipeline.py:116–131` | Physical newline counting treats quoted multiline CSV fields as additional rows. One valid output row is reported as four. | Use CSV-aware row counting or a trustworthy row-count source; clearly label approximations. |
| R16 — P2 | `scripts/watch_pipeline.py:84–94` | Process discovery does not restrict matches to the monitored project. A fake `/unrelated/project/main.py` is returned as a pipeline process and can make an idle instance appear running. | Filter by repository/entrypoint identity before reporting daemon health. |

## Lower priority

| ID | Location | Confirmed behavior | Recommended fix |
|---|---|---|---|
| R17 — P3 | `scripts/drain_approver.py:72–87` | The completion heading is unconditional despite capped PENDING/NULL leftovers. Pending counts are correctly printed, so this is a scope/wording gap, not a request to bypass caps. | Describe completion as draining eligible work and explicitly identify remaining capped/error rows. |
| R18 — P3 | `scripts/check_ingestion_health.py:391` | Watch mode scans disk once. Adding a PDF between refreshes leaves disk counts at `[1, 1]` instead of `[1, 2]`. | Refresh inventory periodically or explicitly identify it as the initial snapshot. |
| R19 — P3 | `scripts/check_ingestion_health.py:303` | A quarantined document with the model-permitted null reason crashes report rendering with `NoneType.__format__`. | Format absent reasons using an explicit fallback string. |

## Validation blockers and evidence

- Canary regression: removal of `norm_text` at `scripts/run_russian_5pdf_canary.py:142–144` leaves its use at line 171 undefined. A no-network smoke reproduction raises `NameError` before translation. Replace the stale reference with raw extracted text and enforce the existing Ruff `F821` check.
- Existing suite: **406 passed**.
- Math-protection self-test: **PASS**.
- Temporary regression tests: **18 expected-behavior assertions fail**, confirming the reported paths; R16 also has a separate manual fake-process reproduction.
- Ruff: **61 diagnostics**, including the canary's undefined name. Mypy also fails on a pre-existing annotation gap in `pdf_ingester.py:102`; no formal green lint/typecheck gate is claimed.
- `git diff --check` fails on whitespace in `scripts/README.md` and `scripts/watch_pipeline.py`; Bash syntax passes.

These results describe the reviewed commit range, not the documentation commit containing this report. The reproduction files below are temporary, review-environment artifacts and are not included in this commit:

- `/tmp/opencode/qp-review-ingestion-38a6386/test_review_regressions.py` — ingestion, bibliography, CSV, and watch-spend cases.
- `/tmp/opencode/qp-review-38a6386.ElatKS/test_scoped_review.py` — deployment, relabeling, drain, and health cases.

While those temporary files remain available, run from the repository with all writable test artifacts outside it:

```bash
TMPDIR=/tmp/opencode PYTHONPATH=/home/dev/projects/quick_pipeline .venv/bin/python -m pytest -q \
  /tmp/opencode/qp-review-ingestion-38a6386/test_review_regressions.py \
  /tmp/opencode/qp-review-38a6386.ElatKS/test_scoped_review.py \
  -o cache_dir=/tmp/opencode/qp-review-38a6386-cache --tb=short
```
