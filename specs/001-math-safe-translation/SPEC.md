---
status: gate-passed
profile: full
route: C
---

# Math-Safe Scientific Translation

## Context

The PDF-to-Persian pipeline is already operational. This cycle adds math-specific reliability; it does not rewrite the pipeline. Existing ingestion, approval, batching, persistence, retries, exports, and non-math behavior must remain functional and backward-compatible.

## Core promise

Translate scientific prose into fluent Persian while deterministically preserving every recognized literal TeX span exactly, across asynchronous submission, retries, restarts, and translation reuse.

## Kernel

1. **Raw span protection:** identify conservatively delimited TeX before normalization, replace each span with a collision-free unique placeholder, and never ask the model to copy or repair the raw formula.
2. **Durable manifest:** persist the exact placeholder-to-raw-span mapping with each submitted request so a completed batch can be restored after a restart or code deployment.
3. **Validated restoration:** accept a response only when every expected placeholder occurs once, no unknown placeholder or target-only TeX appears, and sequence is preserved; restore raw spans before saving `fa_text`.
4. **Unified retry and reuse safety:** invariant failures use normal bounded retries and explicit reasons; cached/source-hash translations pass the same raw-math validation before fan-out.

### Kernel journey

An approved chunk containing prose and literal TeX is masked → its request and immutable manifest are persisted → the Batch API translates only masked prose → the syncer resumes after a restart, validates placeholders, restores the original spans, and saves fluent Persian → an identical source later reuses the result only after the same validation → an invalid response is retried and never becomes `DONE`.

## v1

- Add a focused `math_protection` module with versioned masking, manifest, validation, and restoration contracts.
- Integrate protection behind `translate.math_protection.enabled`; disabling it preserves the current operational request/result path.
- Protect parser-valid and confidently delimited-but-malformed spans opaquely; never infer or repair contents.
- Update translation and approval/source-gate prompts and formula-only detection.
- For already-submitted batches without manifests, require exact raw-span validation; retry failures through the new protected path.
- Expose structured validation reasons and document the compiled-PDF limitation.
- Provide a read-only `math_protection_dryrun.py` command that exercises masking, validation, and restoration without database writes, file mutation, or API submission.

## Delivery policy

Delivery speed is a priority, but the working pipeline compatibility contract cannot be weakened. This cycle explicitly waives the Brana demo gate and any manual walkthrough or live-provider canary. Completion instead requires one final automated regression run plus successful read-only dry runs over built-in fixtures and a bounded sample of existing chunk-cache data. Dry-run failures block completion.

## Acceptance criteria

- Mask→restore is byte-identical for supported source spans.
- Missing, duplicate, reordered, altered, or invented placeholders never reach `DONE`.
- Target-only literal TeX is rejected.
- Normalization cannot change protected spans.
- Invalid cached translations are not reused or fanned out.
- Formula-only TeX is rejected; equation-bearing prose proceeds.
- Crash/restart between submission and synchronization does not lose restoration data.
- Disabled protection preserves the current request/result lifecycle; enabled protection does not change non-math chunks or their output contract.
- Existing pipeline regression tests pass alongside new unit, property, integration, retry, and restart tests.
- The final verification commands complete successfully:

```bash
uv run pytest -q
uv run python math_protection_dryrun.py --self-test
uv run python math_protection_dryrun.py --chunks-dir translate_chunks --limit 1000
git diff --check
```

- Both dry-run modes are fail-closed, perform no writes or network calls, report counts by parse/validation status, and return nonzero if any mask→restore round trip differs from the raw source.

## Ranked backlog

1. Benchmark `TexSoup`, `plasTeX`, and stable future `pylatexenc` releases on a labeled project corpus; adopt only for measured recall gains without unsafe false spans.
2. Detect and quarantine likely rendered-equation-heavy PDF blocks using layout information.
3. Evaluate source-TeX ingestion or math-aware PDF/OCR extraction as a separate Route C cycle.

## Edge cases

Repeated formulas; placeholder-like source text; currency; spaced delimiters; malformed or mismatched TeX; mixed span confidence; model-added TeX; exhausted retries; corrupt manifests; legacy batches; duplicate fan-out.

## Non-functional requirements and constraints

PostgreSQL and retained batch artifacts remain durable truth. The feature is independently disableable without migration rollback. Validation is deterministic, linear, memory-bounded, fail-closed only for protected requests, and legacy-compatible. Dependencies are pinned and license-reviewed.

## Suggested tech stack

Keep the existing stack and stable `pylatexenc` 2.10. Use dataclasses/JSON manifests and add `Hypothesis` for round-trip properties. Add no alpha or second runtime parser without benchmark evidence.

## Design direction

Operator-facing behavior is **precise, conservative, auditable**. Follow the dense, explicit terminal style of `pytest` and `ruff`: stable reason keys, concise summaries, and actionable identifiers. Never rely on color alone; any future dashboard must meet WCAG AA.

## Out of scope

Rewriting the pipeline; changing non-math semantics; fine-tuning dataset work; equation correction, OCR, or TeX reconstruction from compiled PDFs; UI work; and provider changes.
