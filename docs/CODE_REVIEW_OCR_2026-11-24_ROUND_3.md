# Code review: OCR recovery — round 3

Review date: 2026-11-24.

Reviewed branch: `feat/ocr-ingest`.

Reviewed range: `d7ec76e..340b549` (production fix: `89555f7`).

Previous report: [round-two review](CODE_REVIEW_OCR_2026-11-24_ROUND_2.md).

Latest independent verification: **PASS** at `e044064`, including the P1
fix `69cb20b`. See [Independent fix verification](#independent-fix-verification).

Disposition at `340b549`: **NOT PASS.** All four original round-two probes now pass, but
OCR-R2-1 remains incomplete across successive repair attempts. One P1 issue
was reproduced in two variants: changed math and unavailable verification.

Fixing agent's status: **OCR-R3-1 fixed.** Fix commit and validation are in
[Fix status](#fix-status) below; the finding above remains verbatim as the
handoff record for the reviewed revision.

## Previous findings

| ID | Round-three result |
|---|---|
| OCR-R2-1 | Partial. Cached attempts without a clean verdict are reprocessed correctly, but a failed new attempt can inherit a clean verdict from an older attempt; see OCR-R3-1. |
| OCR-R2-2 | Resolved for the reported case. In-run duplicates await commit, and commit/store failures recover both records against one row and cache entry. |
| OCR-R2-3 | Resolved for the reported case. An occupied cache index with a null source hash is reconciled without a duplicate insert. |
| OCR-R2-4 | Resolved. Appended repairs and mixed append/dedup outcomes are counted correctly. |

## OCR-R3-1 — P1: A failed new repair inherits an old clean verdict

**Location:** [complete_rejected_chunks.py](../scripts/complete_rejected_chunks.py),
lines 272–278 (persisting the failed attempt), and 259–267 (trusting its verdict
on a later retry).

The failure branch replaces `repaired_text` when a new attempt returns text,
but replaces `verify` only when the new verdict is non-null. The repair flow
legitimately returns `(False, new_text, None, reason)` when math changes or the
verifier is unavailable. If an older attempt had a clean verdict, the store
now pairs that old verdict with the new, rejected text.

The next pass trusts this mismatched pair whenever the new text exists in the
cache. It skips repair and verification, clears the rejection reason, and
marks the record `kept_repaired`. A clean verdict therefore does not imply
that the currently stored repair passed math invariance or verification.

### Reproduction

Use the real completion loop with the fixtures and fake repair gate from
[test_complete_rejected_chunks.py](../tests/test_complete_rejected_chunks.py).
Use one stored reject and one durable sibling chunk:

1. Original rejected text: `original prose $$x=1$$`. The sibling's cached text
   is `other prose $$x=2$$`, with its matching source hash.
2. First completion attempt succeeds with `corrected prose $$x=1$$` and a
   clean verifier verdict. Inject an `OSError` at cache-file replacement.
   The validated attempt and verdict have already been persisted, but its
   repaired text is absent from the cache and no new database row commits.
3. Restore normal cache writes. On the second pass, the script retries repair
   because the previous repaired text is not cached. Return
   `(False, "other prose $$x=2$$", None, "repair_touched_math")`.
4. The store correctly retains `status: rejected`, but now contains the new
   math-changing text **and the previous attempt's clean verdict**.
5. Run completion a third time. Cache membership and the stale clean verdict
   trigger the retry shortcut; no repair call occurs.

Observed final state:

```text
status: kept_repaired
text: original prose $$x=1$$
final_text: other prose $$x=2$$
verify: clean verdict from the earlier corrected prose $$x=1$$ attempt
reject_reason: null
Third-pass repair calls: []
```

A second reproduction preserves the formula but makes the second attempt
return `verify_unavailable` with a different repaired text and no verifier
verdict. The stale clean verdict likewise causes that unverified attempt to
be marked complete on the third pass.

These states are produced by application writes following an injected cache
failure; the stale verdict is not inserted manually into the fixture.

### Required fix and acceptance criteria

- Treat repaired text and its verdict as one attempt. When recording a new
  attempt, replace or clear the active `verify` field even when the new verdict
  is `None`. Historical verdicts can be retained separately, but must not
  validate another attempt's text.
- A failed attempt must invalidate any success state used by cached reuse.
  Bind reusable validation to the original and repaired text, and check math
  invariance when trusting a persisted repair.
- Add a multi-pass regression: accepted repair, failure before cache
  replacement, different failed repair, then another retry. Cover both
  `repair_touched_math` and `verify_unavailable`; the final record must remain
  rejected or pass a new legitimate repair/verification flow.
- Preserve the passing retry behavior for a genuinely validated cached repair
  after a failed database commit, including no extra repair call.

## Fix status

Confirmed: the round-three probes fail 2/2 at the reviewed revision
(`340b549`). Fixed on `feat/ocr-ingest` in commit `69cb20b`.

| ID | Fix commit | Regression coverage |
|---|---|---|
| OCR-R3-1 | `69cb20b` | `test_failed_attempt_cannot_inherit_old_clean_verdict` (parametrized: `repair_touched_math`, `verify_unavailable`) — mirrors the report's reproduction across three passes; `test_cached_repair_with_changed_math_is_not_trusted` — math re-check on reuse |

### OCR-R3-1 — fix

All four sites that recorded an attempt now treat repaired text and its
verdict as **one unit**: `r["verify"] = verdict` is set unconditionally
(success branches always carry a dict verdict from `try_repair` or the
reuse shortcut; the failure branch CLEARS it when the new verdict is
`None`). A failed attempt therefore invalidates the success state the
cache-reuse shortcut relies on — an older clean verdict can no longer
survive paired with a different repaired text and mark it `kept_repaired`.

Trusting a persisted repair additionally re-checks math-span invariance
against the original text (`MATH_SPAN_RE.findall(original) ==
MATH_SPAN_RE.findall(repaired)`, the same comparison `try_repair`
enforces) as defense in depth: a corrupted or hand-edited store cannot
validate a math-changing cached text even if a clean verdict is present
next to it.

The multi-pass regression in the repository test suite follows the report's
acceptance criteria: pass 1 validates a repair and persists the attempt,
then the cache replacement fails (injected, first pass only); pass 2
produces a different, failed repair — the stored verdict is asserted
cleared; pass 3 re-runs the repair instead of taking the shortcut and the
record stays rejected. The passing retry for a genuinely validated cached
repair (no extra repair call) remains covered by
`test_failed_commit_retries_recover_exactly_once` from round one.

Re-running the report's two probes at the fixed revision: both pass.

## Validation

| Check | Result |
|---|---|
| OCR suite plus four original round-two probes | **85 passed** (81 repository OCR cases + 4 prior probes) |
| Full repository suite | **547 passed** |
| New multi-pass round-three probes | **2 failed**, both variants of OCR-R3-1 |
| Ruff on completion script and its tests | Passed |
| `git diff --check d7ec76e..HEAD` | Passed |

The probes use real completion code, SQLite/SQLAlchemy persistence with
`autoflush=False`, temporary cache/store files, and scripted repair results.
Only the cache replacement is sabotaged during the first pass. Live OCR/LLM
endpoints and PostgreSQL failure behavior were not exercised.

The new probes remain at `/tmp/test_ocr_review_round3.py`:

```bash
.venv/bin/python -m pytest -q /tmp/test_ocr_review_round3.py
```

Recreate the regression from the steps above if the temporary file is
unavailable. Fix OCR-R3-1, add its regression coverage, rerun the OCR tests and
prior probes, then run the full suite before marking this review PASS.

### Post-fix validation (2026-11-24, at `69cb20b`)

```bash
.venv/bin/python -m pytest -q /tmp/test_ocr_review_round3.py /tmp/test_ocr_review_round2.py
.venv/bin/python -m pytest -q tests/test_ingest_ocr.py tests/test_ocr_quality_gate.py tests/test_complete_rejected_chunks.py
.venv/bin/python -m pytest -q
$(pyenv root)/versions/3.12.11/bin/python -m ruff check scripts/complete_rejected_chunks.py tests/test_complete_rejected_chunks.py
```

Results: **all 2 round-three probes passed** (both OCR-R3-1 variants) and all
4 round-two probes still pass, **84 OCR tests passed** (39 + 17 + 28, up from
81) and **550 total tests passed** (up from 547); ruff clean on the changed
files. The multi-pass regression and the math-tamper case are in the
repository suite (see the Fix status table). Live OCR/LLM endpoints and
PostgreSQL failure behavior were still not exercised.

## Independent fix verification

Verified on 2026-11-24 at `e044064ae096f4f7116427bc9798d504741e5605`, reviewing
`340b549..e044064` and the production fix `69cb20b`.

**PASS. OCR-R3-1 is resolved.** No new correctness issues were found in the
latest fix. Failed attempts now replace or clear the active verifier verdict
unconditionally, so a prior clean verdict cannot validate a later failed
attempt. Reuse of a persisted repair also rechecks math invariance against
the original source. The original commit-failure recovery behavior remains
covered and passing.

| Independently rerun check | Result |
|---|---|
| OCR suite plus all round-two and round-three probes | **90 passed** (84 repository OCR cases + 6 prior review cases) |
| Full repository suite | **550 passed** |
| Ruff on completion script and its tests | Passed |
| `git diff --check 340b549..HEAD` | Passed |

Both original multi-pass P1 reproductions now pass: a cache-write failure
followed by a math-changing repair, and a cache-write failure followed by an
attempt whose verifier is unavailable. Neither can inherit the old clean
verdict or become kept through the cache-reuse shortcut. The original review
probes were rerun independently, alongside the committed regressions.

Validation used the local fixtures and mock repair/transport seams described
above; live OCR/LLM endpoints and PostgreSQL outage behavior were not exercised.
