# Roadmap: zh_papers quality follow-ups

**Date:** 2026-12-19
**Status:** planning. Nothing here is implemented yet.
**Audience:** the agents who will write the plans and the tasks.
**Inputs (read these first):**

- `docs/QUALITY_REVIEW_ZH_PAPERS_2026-12-16.md` — the 13 findings and their measured detector precision
- `docs/EXPERIMENT_OCR_VS_DIGITAL_2026-12-19.md` — 3-document arm comparison
- `docs/EXPERIMENT_OCR_VS_DIGITAL_30DOCS_2026-12-19.md` — 30-document arm comparison

## 0. Recommended order

| # | Phase | Task it serves | Size |
|---|---|---|---|
| 0 | Merge the baseline, freeze the measurement, inventory instances | task 3 (merge) | S |
| 1 | Normalization at ingestion | task 2 prerequisite, task 3 cleaner | M |
| 2 | Narrow `source_gate` rules | task 1 | L |
| 3 | OCR `risk` mode in shadow, then a ship/reject decision | task 2 | M |
| 4 | Instance rollout: cleaners, canary, backfill | task 3 | M |
| 5 | Close-out: docs, merge, tag | task 3 | S |
| 6 | Translation-stage operability: one retry layer, per-chunk commit, math-span cap, inline reorder (§7d — T1/T2/T4 shipped, T3 measured and rejected) | cross-corpus, found during `fr_books` | M |

**Why this order.**

1. **Merge first.** `feat/zh-papers-quality-audit` is 21 commits ahead of `main`
   and `main` is 0 commits ahead, so it is a clean fast-forward today. Every
   phase below touches `preprocess_translations.yaml`, `config.yaml` or
   `pdf_ingester.py`, which the branch already changes. Branching new work off
   the unmerged branch turns each phase into a three-way merge later; merging
   now costs one command.
2. **Normalization before gate rules.** Every gate rule is measured on chunk
   text, and chunk text is about to change: reflow joins lines, which changes
   chunk boundaries and therefore every row rate the gate produces. Rules tuned
   before reflow would be tuned to the line-break artifact, not the defect. The
   audit already shows this trap — `intra_word_linebreak` scores 0.44 and
   `truncated_sentence` 0.60 as "detectors", and both are reformatting problems.
3. **Gate before the OCR mode.** The 30-document run says OCR only wins on raw
   text: after the same cleaner, OCR is lower on 18/30 documents (p = 0.36) and
   the difference reverses once the reporting-only `too_long_multi_topic`
   detector is excluded. Normalization plus gate rules may remove the need for
   an OCR mode entirely. Shipping the OCR mode first risks paying ~11.5 s/page
   for a benefit the cleaner erases.
4. **Instance rollout last**, because it is the only irreversible step and it
   needs the outputs of 1–3 to decide what to apply where.

**Why 6 is last, and independent.** Phases 0–5 were about what enters the
corpus; Phase 6 is about what happens to it afterwards, and its three tasks were
found by accident on `fr_books`, not designed up front. Nothing in 0–5 depends on
it, and T1–T2 are already in the tree, so it waits for whichever instance deploys
next rather than blocking the `fr_papers` round.

A single big-bang merge at the end (all of 0–3 at once) is the alternative. It
is worse: 21 + three feature commits is a review surface nobody will review
properly, and it makes a rollback ambiguous.

## 1. The constraint that shapes every phase: the 13 issues do not live in one stage

"Add narrow rules to `source_gate` to prevent the 13 issues" cannot be done
literally. The 13 findings span four stages, and the audit's own precision
measurement says three of them must not become filters at all. Phase 2 is
therefore scoped to the subset that a source-side, chunk-local gate can actually
prevent.

| Issue | Measured detector precision | Can `source_gate` prevent it? | Where it belongs |
|---|---|---|---|
| `publication_metadata` | 1.00 | Yes, chunk-local (masthead, ISSN, volume, date, DOI block) | **Phase 2** |
| `author_info` | 0.96 | Yes, chunk-local (affiliation block, emails); `affiliation_like` already exists | **Phase 2** |
| `running_header_footer` | 0.94 | Only with document context (a line repeats across chunks); `source_gate_reason` is a pure per-chunk function | **Phase 1** (repeated-line detection at ingestion), Phase 2 may add a chunk-only veto |
| `too_short` | 0.74 | Yes, but only the narrow shape: `short_pair` at ≥10 source chars measured 1.00 | **Phase 2** (move the existing export rule to the gate) |
| `figure_table_caption` | 0.36 broad | Only the narrow shape: caption-and-nothing-else measured 1.00 | **Phase 2** (move `caption_only` to the gate) |
| `broken_table` | 0.46 broad | Only the narrow shape: `table_only` measured 1.00 (11/11) | **Phase 2** (move `table_only` to the gate) |
| `reference_list` | 0.33 | Not on this evidence. The gate's `reject_references` is a different, density-based rule; it must be measured on its own flags, not on the detector's | **Phase 2**, measurement only |
| `truncated_sentence` | 0.60 | No. Dropping mid-sentence chunks deletes content | **Phase 1** (sentence-aware splitting after reflow) |
| `intra_word_linebreak` | 0.44 | No | **Phase 1** (reflow) |
| `too_long_multi_topic` | 0.10 | No, and it must not be filtered | nothing; Phase 1 reduces it indirectly |
| `wrong_source_language` | 0.04 | No — it is mostly a foreign masthead inside Chinese prose, which is issue 4 | **Phase 1** (furniture), not a filter |
| `ocr_corruption` | 0.38, no narrow band | Not for digital text. OCR text is already covered by `ocr_quality_gate` | nothing new; reporting-only |
| `persian_hamza_omission` | 0 after the fix | No: target side | already fixed at export |

Consequences for the plan writers:

- Phase 2 delivers **at most six** rules, not thirteen. Write that down in the
  task descriptions so nobody "completes" the list by shipping the 0.10 and 0.04
  detectors.
- Two of the thirteen (`intra_word_linebreak`, `truncated_sentence`) are fixed by
  text handling, and one (`running_header_footer`) by document context. They are
  the bulk of the raw exposure (0.961 and 0.534 on the 30-doc sample), so Phase 1
  is where the measurable win is.
- The narrow ids already shipped at export (`furniture_dominated`,
  `caption_only`, `short_pair`, `table_only`) move *earlier* in Phase 2. Same
  predicates, new call site, so the judged samples transfer — but they must be
  re-measured on chunk text, because a chunk is not a row.

## 2. Phase 0 — Merge the baseline, freeze the measurement, inventory instances

**Goal.** One `main` that contains the audit, the fixes, and both experiment
reports; a documented measurement interface; a read-only inventory of every
instance the rollout will touch.

**Work.**

1. `git switch main && git merge --ff-only feat/zh-papers-quality-audit && git push`.
   If the fast-forward is refused, stop and report — it means `main` moved.
2. Run the suite the way the audit did:
   `.venv-local/bin/python -m pytest -q --ignore=tests/test_catalog_export.py`
   (that file has pre-existing duckdb failures; do not fix them here).
3. Freeze the reference numbers in the roadmap:
   - 30-doc digital clean exposure **1.095**, OCR **0.985**;
   - 30-doc raw digital **3.608**, OCR **2.528**;
   - served zh_papers file: 24,044 rows, sha `6b333b7c…ded4`.
   These are the "before" column of every later phase.
4. Document the two measurement commands as the only accepted interface:
   - arm comparison: `scripts/audit_ocr_vs_digital_issues.py --run-dir … --per-doc`
   - served-file audit: `scripts/audit_translation_quality.py …` (same flags as
     `docs/QUALITY_REVIEW_ZH_PAPERS_2026-12-16.md` §2)
5. **Inventory instances, read-only.** For each instance directory under
   `/mnt/g/Translator/projects/abaspour_test/*_pipeline`: source language, whether
   `source.ocr` is enabled and in which mode, whether it has its own
   `preprocess_translations.yaml`/`config.yaml` (a repo change does not reach a
   copied config), served CSV path, row count, sha, document count, newest
   backup. Deliverable: `docs/INSTANCES_2026-12-19.md`.
   This is a real gotcha for task 3: apply == copy the config *and* the code to
   the instance, then regenerate; a repo-only change is a no-op on a running
   instance.

**Acceptance.** `main` contains `b3725f0`'s tree; suite green modulo the known
file; inventory committed; reference numbers recorded.

**Rollback.** None needed (merge only). Tag `zh-quality-baseline` on the merge
commit so later phases can diff against it.

**Handoff.** The merge SHA, the inventory doc, the frozen numbers.

## 3. Phase 1 — Normalization at ingestion

**Goal.** The text the chunker, gate and translator see is the text the served
CSV gets today. Today it is not: `canonicalize_row` reflows at **export** time
(`preprocess_translations.py:1073`), long after chunking, gating and translation.
So the splitter cuts 4,000-character chunks out of line-wrapped text, the gate
judges line-wrapped text, and the translator translates line-wrapped text. The
cleaner fixes the artefact only after all of that has happened.

This is the largest measured lever: the same cleaner takes digital's 13-issue
exposure from 3.608 to 1.095 (−70%).

**Depends on.** Phase 0.

**Work.**

1. Add a reusable document normalizer in `preprocess_translations.py`, e.g.
   `normalize_document_text(text, cfg, page_starts=None) -> NormalizedText`
   (text, metrics, repeated-headers list), composed of the existing
   `reflow_line_breaks` (`:682`) and `furniture_stats`/`furniture_line_kind`
   (`:1974`). Do not write new rules; the point is one implementation.
2. Add the repeated-line helper so document context is available at ingestion
   (a header repeats in ≥ `min_repeat_share` of a document's chunks). The audit's
   `build_doc_contexts` is the reference behaviour; make it a shared helper, not
   a copy.
3. Wire it into `pdf_ingester._ingest_one` after the thin-text/OCR decision and
   before the language check and the split (`pdf_ingester.py:718`
   `source_document_language_reason`, `:742` the `ocr_used` / markdown /
   `_split_with_sections` branch), on **both** arms, behind
   `source.normalize.enabled: false` (default off in the repo; enabled per
   instance only after the canary).
4. Keep `canonicalize_row`'s reflow call. Prove idempotency:
   `normalize(normalize(x)) == normalize(x)` on 100 documents. Double reflow must
   be a no-op, or export will alter ingestion output again.
5. Protect literals: every TeX span and URL byte-identical before/after. Reuse
   `_normalize_pair_parts`' discipline; run the existing `math_metadata` checks.
6. Re-check cap cuts after reflow. `truncated_sentence` precision is 0.60 as a
   detector precisely because it measures cut chunks; the fix is the splitter,
   not a drop. If, on the 30-doc set, fewer than 95% of chunks end at sentence
   punctuation after normalization, make `_split_paragraph_zh` prefer sentence
   boundaries before the character cap.
7. Record per-document metrics to a sidecar log (raw chars, normalized chars,
   paragraphs/page, chunks, chunks at cap, repeated headers). Phase 3's trigger
   reads these; do not recompute them later.
8. Dropping is still not allowed at this stage. Normalization joins and measures.
   Whole-chunk decisions stay in the gate (Phase 2).

**Acceptance.**

- Re-ingest a 10-document canary (new rel_paths or a scratch DB) and run the
  13-issue audit on the produced chunks: each issue's exposure is within ±0.05
  of the harness's cleaned numbers for the same documents.
- Idempotency test passes; math/URL invariance test passes.
- Gate pass rate on the canary is not below the 30-doc baseline by more than
  0.02 (baseline 0.869).
- No new quarantine reasons; document count unchanged.
- Unit tests for: heading/list/caption breaks preserved, table blocks preserved,
  page-boundary handling, double-run idempotency.

**Cost warning for the plan.** Re-ingest changes chunk text, so `source_hash`
changes and existing translations are **not reused**. Phase 1 therefore ships
for **new documents only** by default. Backfilling existing documents is a
Phase 4 decision with an explicit re-translation budget.

**Rollback.** Config flag off + re-ingest is additive for new documents. For a
canary DB, drop and re-ingest. No schema change.

**Handoff.** The function, the flag, the canary report with the before/after
table, the idempotency proof.

**Status (2026-12-20).** Implemented and canaried on ten prod papers —
[CANARY_ZH_PAPERS_NORMALIZE_2026-12-20.md](CANARY_ZH_PAPERS_NORMALIZE_2026-12-20.md).
On the same chunks, exposure fell 2.842 → 1.945 (raw → normalized) with the
reflow alone, and 1.945 → **1.547** once page furniture is dropped; the gate
rose 0.614 → **0.636**, and the harness-clean arm reproduces the frozen
baseline (0.651 sum, gate 0.872 vs 0.869).

Scope extended after the first pass, by decision:

* **Work item 8 was lifted for page furniture.** Normalization now drops the
  line the shared `furniture_line_kind` classifier already calls page furniture
  (running heads, printed page numbers, metadata/author lines), switched by
  `filters.furniture_dominated`. It never removes prose, never a line overlapping
  a TeX span or URL, and reverts a page's drop if its literal multiset changes.
  531 lines / 7,876 characters across the ten documents; 10% of the chunks were
  furniture-only and are now gone before the gate. Tables, captions and
  references are still Phase 2.
* **Two splitter bugs were fixed.** `_split_paragraph_zh`'s Latin fallback and
  `_split_with_sections` sliced at exactly `max_chars` and split words. Both use
  the clause → space → cap boundary cut now. Chunks ending at sentence
  punctuation rose 0.398 → 0.486.

10 of 17 issues now land within ±0.05 of the harness-clean arm. The remaining
seven are table/caption/reference text the cleaner deletes (Phase 2), the
furniture shapes the classifier has no pattern for, or detector artefacts
(`truncated_sentence`'s `starts_mid` fires on the real boundary the footer used to
hide; `intra_word_linebreak` on table cells). Idempotency and literal invariance
hold on 150 sampled production PDFs. Repo default stays
`source.normalize.enabled: false`; the flag is enabled per instance for new
documents only.

## 4. Phase 2 — Narrow `source_gate` rules

**Goal.** Reject the chunk-local defects before the translation call, using the
same predicates the export pass already trusts, and stop paying for translation
of text that will be dropped later.

**Depends on.** Phase 1 for measurement (rules are measured on normalized text).

**Where the gate runs.** `worker_approver.py:316` calls
`source_gate_reason(en_text, gate_config, …)` per chunk before approval and
translation; `pdf_ingester.py:335` uses the same function as a block gate for
markdown packing. The gate is a **pure function with no document context**
(`source_gate.py:292`). Keep it that way: anything needing document context
(repeated headers) belongs to Phase 1.

**Rules to add, one commit each, one measurable change each.**

| Rule | Shape | Prior evidence | Notes |
|---|---|---|---|
| `publication_metadata` | masthead block: journal name + ISSN/DOI/volume/date lines dominate the chunk | 1.00 | The safest of the set; still requires its own judged sample on chunk text |
| `author_info` | affiliation block: ≥2 affiliation keywords or ≥N emails and few prose words | 0.96 | `affiliation_like` already covers part; measure the gap before adding |
| `caption_only` | already built at export (`filters.caption_only`) | 1.00 narrow | Move the predicate to the gate; no new threshold |
| `short_pair` | already built (`filters.short_pair.min_source_chars: 10`) | 1.00 narrow | Move to the gate; keep the 10-character floor |
| `table_only` | already built (`filters.table_only`) | 1.00 (11/11) | Move to the gate; keep the prose veto |
| `furniture_dominated` | already built (`filters.furniture_dominated`) | 1.00 with `max_content_line_chars: 0` | Only the "no content line at all" band; the share-based bands were rejected |
| `reference_list` | measurement only, no new rule | 0.33 detector | Sample the gate's actual `reject_references` flags; if precision ≥0.9, leave it alone and record that; if not, report, do not tighten |

Do **not** add rules for `too_long_multi_topic`, `wrong_source_language`,
`intra_word_linebreak`, `truncated_sentence`, `ocr_corruption`. The first two
were measured and rejected (0.10, 0.04); the next two are Phase 1 text handling;
the last has no narrow band.

**Measurement protocol (non-negotiable).**

- 50 judged flags per rule, drawn from the gate's own rejects, round-robin
  between source-side shapes, fixed seed.
- Judge with the same harness `scripts/measure_detector_precision.py` uses. Do
  **not** reuse the detector precision numbers as gate precision: the detector
  and the gate fire on different objects.
- Ship only at precision ≥ 0.90 with Wilson lower bound ≥ 0.80.
- Record every band that was measured and rejected in a "measured and not
  shipped" section, as `docs/QUALITY_REVIEW…` §13 already does.
- Whole-row rejection only. `en` and `fa` are wrapped independently; never strip
  a line from one field.
- Report the character share each rule removes. A rule that removes more than
  2% of the corpus needs a second review.

**Acceptance.** Six rules live (or five plus a documented "reference stays as
is"); each with its own commit and judged sample; 30-doc gate pass rate ≥ 0.85;
clean exposure on the 30-doc set ≤ 0.85 (from 1.095, measurement to be confirmed
after Phase 1). A gate that drops a judged translation-ready chunk in ≥5% of its
drops is not shipped.

**Rollback.** Each rule is its own config block with `enabled`, so rollback is a
config edit. No data migration.

**Handoff.** A table: rule, config key, flags, precision, CI, chars removed,
commit.

**Status (2026-12-20).** Implemented on `feat/zh-papers-ingest-normalization`;
report and full tables in
[GATE_RULES_ZH_PAPERS_2026-12-20.md](GATE_RULES_ZH_PAPERS_2026-12-20.md).
Six rules live (`0a90385` generator, `aa77c9c` caption, `7af4dab` short,
`bcfb719` table, `b5c7ac6` furniture, `ae8d639` masthead, `e005e62` author),
each its own commit and config block; every one runs after the existing 17, so
no existing reason changes attribution.

| Rule | flags | chars removed | precision (Wilson 95%) |
|---|---:|---:|---|
| `furniture_dominated` | 547 | 0.023% | 0.960 (0.865–0.989) |
| `caption_only` | 651 | 0.065% | 1.000 (0.929–1.000) |
| `short_pair` | 1,109 | 0.017% | 1.000 (0.929–1.000) |
| `table_only` | 86 | 0.023% | 1.000 (0.929–1.000) |
| `publication_metadata` | 205 | 0.002% | 0.980 (0.895–0.996) |
| `author_info` | 58 | 0.013% | 1.000 (0.929–1.000) |
| `reference_like` | 83 | 0.330% | 1.000 (0.929–1.000) — no rule added |

Acceptance, against 50,513 chunks pooled over the cleaned 30-document arm, the
ingestion-shaped arms and both CSVs:

* Gate pass on the cleaned digital arm 0.869 → **0.856**, above the 0.85 bar.
  The cleaned OCR arm is 0.726 → 0.719 and was already below it (Phase 3).
* No rule drops a judged translation-ready chunk in ≥5% of its drops: the worst
  rule is `furniture_dominated` at 2/50.
* Total character share 0.143%, so no rule needed a second review.
* **Exposure is measured and unchanged**, not met: the rules delete the same
  rows one stage earlier and remove 0.143% of the corpus, so the ratio moves by
  less than its rounding (cleaned digital 0.886 → 0.895). Lowering it would
  mean deleting translation-ready text. The 1.095 → 0.85 target belongs to the
  normalization corpus and stayed Phase 1's number.

Open, and deliberately not closed here:

* The judged samples were scored **by hand** — no judge endpoint is reachable
  from this host. The harness's `--judge` path is implemented and takes the same
  prompt, so re-scoring is a rerun. Recorded as a protocol deviation in the
  report.
* `publication_metadata` and `author_info` are gate-only predicates, **not** in
  `FILTERS`: adding them would change the served CSV, which is Phase 4.

## 5. Phase 3 — OCR `risk` mode, shadow first, and a real decision gate

**Goal.** Add the second ingestion mode without assuming it is worth shipping.
The 30-document result is the design constraint: OCR wins on raw text by a wide
margin and stops winning after the cleaner, so a per-document trigger is only
justified if it finds documents where **cleaned digital** still fails.

**Depends on.** Phase 1 (the trigger needs normalized structure metrics) and
Phase 2 (better to compare a gated digital arm than a pre-gate one).

**Current behaviour, for reference.** `source.ocr.enabled` is consulted only when
the text layer is thin (`min_chars_per_page`, `pdf_ingester.py:667`). That is
implicitly `mode: thin_text`. `OcrError` on a thin document quarantines it,
because there is no digital text to fall back to.

**Work.**

1. Config schema (defaults preserve today's behaviour):
   ```yaml
   source:
     ocr:
       enabled: true
       mode: thin_text        # off | thin_text | risk | all
       shadow: true           # risk: run OCR, record both arms, keep digital
       risk:
         max_paragraphs_per_page: 1.0
         max_single_char_line_share: 0.15
         chunks_at_cap_share: 0.0
       max_candidates_per_run: 50
   ```
2. Compute the trigger on **normalized digital** text (Phase 1 metrics), before
   chunking. Document-level selection only; never mix arms inside a document.
3. `shadow: true` must not change the corpus: run OCR, store both arms, keep
   digital, write a comparison record.
4. Fallback semantics differ by mode. `thin_text` keeps today's fail-closed
   quarantine. `risk` must fall back to digital on OCR failure or a failed
   quality gate — a document that has usable digital text must never be
   quarantined because the OCR service is down.
5. Reuse the sha256 OCR cache and `ocr_quality_gate` as they are. If the gate
   rejects the OCR arm on a candidate, that is a vote for digital, not a
   quarantine.

**Shadow evaluation, 100 documents** sampled across the trigger range (not 30;
selection needs a range, not a mean):

- paired cleaned exposure, digital vs OCR, per document;
- gate pass, judge sample of 20 chunks per arm;
- OCR time and gate time per document.

**Decision gate — the plan must allow "do not ship".**

Ship `mode: risk` only if, at a threshold that selects **≤15%** of the corpus:

- precision of "OCR is better by >0.2 exposure" is ≥ 0.70, and
- the documents with the worst cleaned digital exposure are selected (recall
  ≥ 0.80 on the top decile), and
- the added OCR time stays within the agreed budget.

If no band separates, keep `thin_text` as the default, ship the shadow
instrument, and record the negative result. That outcome is consistent with the
30-document evidence and is not a failure.

**Acceptance.** Shadow mode merges with the flag off; the evaluation report
exists whether or not `risk` ships; `mode: risk` has tests for selection,
fallback-to-digital, cache reuse, and the quality-gate-rejects case.

**Rollback.** `mode: thin_text` + `shadow: false`. No data migration.

**Handoff.** The shadow report (`docs/EXPERIMENT_OCR_RISK_MODE_*.md`) and the
decision, with numbers.

**Status (2026-12-20).** Implemented on `feat/zh-papers-ingest-normalization`
and evaluated — report and full tables in
[EXPERIMENT_OCR_RISK_MODE_2026-12-20.md](EXPERIMENT_OCR_RISK_MODE_2026-12-20.md).
`ocr_risk.py` holds the trigger; the ingester gains `source.ocr.mode`
(`off|thin_text|risk|all`, default `thin_text`), `shadow`, `risk.*` and
`max_candidates_per_run`, with risk/all falling back to digital on OCR failure,
low text, arm-language failure, a failed quality gate or a spent budget.
`thin_text` stays fail-closed. `scripts/evaluate_ocr_risk_mode.py` reuses the
cached paired arms for the decision.

**Decision: do not ship `risk`.** On the 30-document paired sample (100 were
not available on this host; recorded as a protocol deviation), the configured
band selects 43% of documents, precision on "OCR better by >0.2" is 0.38, and
top-decile recall is 2/3. No isolated band meets all three thresholds: the
single-character-line band at 0.10 is the only one under 15% with usable
precision (0.75) and it catches none of the worst digital decile. The default
stays `thin_text`; the shadow instrument ships with `shadow: false` and writes
one comparison record per document. The 1,020-test suite (excluding the known
`test_catalog_export.py` failures) is green.

## 6. Phase 4 — Instance rollout

**Goal.** Apply what Phases 1–3 produced, one instance at a time, with a tested
rollback.

**Depends on.** All of the above, and the Phase 0 inventory.

**Three different "cleaners" — do not conflate them.**

| Cleaner | What it is | Cost to apply | Scope |
|---|---|---|---|
| C1 export row cleaner | `canonicalize_row` + `filters.*` (already on `main`) | Cheap: regenerate the served CSV, no re-translation | Every instance |
| C2 ingestion normalizer | Phase 1, `source.normalize.enabled` | Re-ingest + re-translate for existing docs | New documents only, unless a budget is approved |
| C3 gate rules | Phase 2, `source_gate` config | Applies to pending chunks; existing approved rows are unaffected | New/pending chunks; a corpus-wide re-approval is a separate decision |

**Per-instance procedure (repeat verbatim).**

1. Read the instance's own `config.yaml` and `preprocess_translations.yaml`;
   confirm they are current (the inventory lists copied configs).
2. Backup into `backup/<UTC>_pre_<change>/`: database dump, `translate_chunks/`,
   `translate_batches/`, the served CSV, and both configs. Follow the existing
   pattern (`backup/2026-12-17T123129Z_pre_table_only/`).
3. Canary first: a non-primary instance, or a scratch copy of the served file.
4. C1 dry run: regenerate to a temp path, compare row count, byte size, sha,
   char totals, and the 13-issue table against the current file. Nothing is
   swapped until the diff is understood.
5. Swap C1 (one `cp`), verify the served file's row count and sha, verify the
   pipeline still reads it.
6. Enable C2 for new documents. Do not re-ingest the existing corpus in this
   phase. If a backfill is approved later, it is a separate change with a
   per-instance translation budget and its own backup.
7. Enable C3 rules one at a time (they are separate config blocks); watch the
   reject log for a day.
8. Run `scripts/check_ingestion_health.py` and the served-file audit; compare to
   the Phase 0 baseline.

**Rollback drill (do it once, on the canary).** Restore the backup to a scratch
directory, diff against the live served file, confirm the restore is exact, then
delete the scratch copy. Record the elapsed time.

**Acceptance.** Canary instance matches the baseline row count; the 13-issue
table improves on the dimensions each change targets and does not regress by
more than 0.02 elsewhere; rollback proven; health check green; production
instance untouched until the canary report is reviewed.

**Handoff.** A per-instance table: backup path, before/after shas, row counts,
13-issue deltas, config diffs, rollback time.

**Status (2026-12-20).** Rolled out on three instances —
[ROLLOUT_ZH_PAPERS_2026-12-20.md](ROLLOUT_ZH_PAPERS_2026-12-20.md), with the
Phase-0 inventory in [INSTANCES_2026-12-19.md](INSTANCES_2026-12-19.md).
`fr_papers_pipeline`, `zh_papers_pipeline` and `zh_books_pipeline` run the
deployed `57609b4` with C1 swapped, C2 on for new documents and C3 on; the other
six instances are untouched because their language has no judged sample for the
two new predicates.

| | fr_papers | zh_papers | zh_books |
|---|---|---:|---:|
| rows before → after | 165,138 → 157,539 | 24,044 → 24,012 | 12,524 → 11,505 |
| char delta | −0.63% | −0.027% | −0.90% |
| rollback drill | exact, 2.45 s | exact, 0.57 s | exact, 0.16 s |
| audit sum | 2.302 → 1.545 | 2.031 → 2.031 | 2.126 → 1.561 |

The two gate-only predicates (`reject_publication_metadata`,
`reject_author_info`) are now export filters too, which is what removes rows the
gate never saw at translation time. fr's only bar regression is
`truncated_sentence` +0.0185 (under 0.02; the detector now sees the real
chunk-boundary sentence the footer used to hide). zh's C1 is flat by
construction: its served file was already produced by the current chain, so the
measurable win there is the C2 backfill.

The approved backfill runs staged, `zh_papers` first: 2,841 documents re-ingested
(408 quarantined, same set as before), 64,035 → 54,369 chunks, gate pass 45.0% →
46.6%, and the approved chunks' source-side exposure drops
`intra_word_linebreak` 0.3919 → 0.1809, `publication_metadata` 0.1951 → 0.0019,
`running_header_footer` 0.3610 → 0.2556. Measured translation rate is
≈ 59 chunks/min once `translate.normal.extra_body.reasoning_effort: none` was
set (without it the reasoning model spent 114 s and 14,045 tokens per chunk);
`zh_books` (~4 h) and `fr_papers` (~2 days) follow after this round is reviewed.

One rollout-era bug was found and fixed before it could halve a corpus: the
served CSVs are append-only and idempotent by chunk `id`, and the reset restarts
document ids, so a pre-backfill served row shadowed the new row with the same id
(`received=500 | appended=82`). `scripts/reset_pipeline.py --apply` now archives
both output CSVs (`backup/<UTC>_pre_reset_outputs/`) and the dedup logs what it
drops.

**Status (2026-12-26).** All three rounds are closed and audited;
the per-issue tables are in [ROLLOUT_ZH_PAPERS_2026-12-20.md](ROLLOUT_ZH_PAPERS_2026-12-20.md)
§9–§11.

| | zh_papers | zh_books | fr_papers |
|---|---|---|---|
| round | finished 2026-12-22 07:07 local | finished, promoted 2026-12-22T093536Z | finished, promoted 2026-12-26T145646Z |
| rows before → after | 24,012 → 24,549 | 11,505 → 12,207 (final 13,253 → 12,465) | 157,539 → **171,510** (final 186,125 → 196,995) |
| audit sum | 2.031 → **1.5354** | 1.5607 → **1.5118** | 1.5450 → **1.2219** |
| largest regression | `wrong_source_language` +0.0183 | `truncated_sentence` +0.0198 | `too_short` +0.0072 |

All three audits meet the acceptance bar: every dimension C2 targets improves
(zh_papers by 0.0004–0.193, zh_books by 0.0007–0.030, fr by 0.0001–0.176), and no
non-targeted dimension regresses past the 0.02 tolerance. Terminal failures are
accepted, not requeued — 25 `api_error` on zh_papers, 1,364
`target_tex_invented`-dominated failures on zh_books, and 3,218 on fr (1.61 %) —
and appear as row shortfall. zh_papers needed no promote (it wrote to the served
names); zh_books and fr were promoted, fr by whole-file regeneration rather than
copy (§7c). fr's tail failure has one cause worth its own task: the model's
`__TRANSLATION_FAILED__` refusal key is still classified `provider_output_invalid`,
so untranslatable junk chunks burn four provider calls each. Phase 5 is the
remaining work.


## 7. Phase 5 — Close-out

- Update `docs/QUALITY_REVIEW_ZH_PAPERS_2026-12-16.md` with what shipped and what
  was measured and rejected.
- Merge each phase's branch to `main` as it finishes (recommended), or merge the
  final branch with a stacked-PR description if the user prefers one merge.
- Tag the rollout commit; record the instance state in `docs/INSTANCES_2026-12-19.md`.
- Write the "what we would do next" list from the shadow-mode negative results.

**Status (2026-12-22), partially closed while `fr_papers` still runs.** Nothing
in this phase touches an instance, so it was split rather than waited on:

* `feat/zh-papers-ingest-normalization` fast-forwarded onto `main`
  (`73fca12..844a7d6`, 44 commits, 40 files, +7,336/−176) and was pushed. `main`
  was 0 ahead at the merge, and delaying it only makes the next phase a
  three-way merge. The six untouched instances inherit this code on their *next*
  deploy; every new flag defaults off, so that is inert.
* Tag `zh-quality-phase4` on `844a7d6` — the code, not the corpus; `fr_papers`
  is still writing its round.
* Suite on `main`: `1040 passed, 8 skipped` (excluding the known
  `tests/test_catalog_export.py` failures).
* `docs/QUALITY_REVIEW_ZH_PAPERS_2026-12-16.md` §15 now carries three new
  sections: what phases 1–4 shipped with their judged numbers, the consolidated
  **measured and not shipped** table, and a re-ordered remaining-work list.
* `docs/INSTANCES_2026-12-19.md` §4 is a fresh read-only inventory
  (`2026-12-22T130230Z`, 10 instances) with the promoted rows and shas and the
  two things not to misread (fr's served files are still pre-backfill; fr_books
  has no backup to roll back to).
* Still open, and genuinely blocked on the round: the `fr_papers` audit, its
  promote, the `INSTANCES` row for it, and the fr column of the quality review's
  before/after table.

**Corrected measurement.** The 51 chunks/min in §6 was a ten-minute sample taken
straight after the worker restart and it includes the restart burst. Re-derived
from the daemon's own `STATS` lines, 13:26 → 16:20 local is 6,884 chunks in 174
minutes = **39.6 chunks/min**, and the last four cycles run 36–38/min. With
158,257 approved chunks left at that rate the round ends ≈ **2026-12-25 midday**,
not 12-24. `fr_books` had reached work-exhaustion, which removed one daemon from
the gateway: re-measure before touching `workers` again.

**The freed slot is spent again (2026-12-22).** `fr_books`' three scanned books
went through OCR that evening (see `docs/PROD_INSTANCES.md` §7, "OCR round"), so
8 OCR-gate judge workers plus high-resolution page uploads shared the 33000
gateway for 1h50m. Measured across 21:12→22:35 the papers round ran **31.4
chunks/min** (2,581 chunks in 4,937 s) against 39.6 baseline, with the worst
cycle at **21.6/min** while the third book was being OCR'd. That move alone would
have put the finish at 2026-12-26 04:00, but OCR ended at 23:01 and `fr_books`
is work-exhausted again (41 COMPLETED, 2 QUARANTINED, no approved chunks left),
so the dip is over. Any ETA quoted from here on must say which number it assumes.

**One hung request froze a whole cycle (found 2026-12-22 23:45).** The 22:45
cycle locked its 500 chunks, then committed 16 by 23:45: 499 results were
finished and held in memory while a single request (`1772:17`) retried. Three
settings multiply there — `timeout: 300`, `max_retries: 3` handed to the OpenAI
SDK *and* the same 3 used by `with_api_retry`, so one poison chunk can occupy
300 s × 4 SDK attempts × 3 wrapper attempts ≈ 80 min, and `translate_many()`
returns a list that is only written *after every* request returns. The cycle
therefore reports 0 chunks/min for over an hour while its workers sit idle (1
established socket, 15 workers waiting). That cycle resolved at 23:49:30 with
**all 500 chunks committed** — 64 min instead of 13 — so the stall costs
throughput, not data, and it is invisible until it happens again. Recovery is
confirmed: the next two cycles ran 30.6 and **37.2 chunks/min** (509 chunks in
821 s), so the gateway was never the problem. State at 2026-12-23 00:17:
**54,370 `DONE` of 200,217 approved** (27.2%), 145,847 left ≈ **65 h at
37.2/min → 2026-12-25 ≈ 17:30**, assuming no further hour-long stalls.

**Round re-baselined and restarted on the fix (2026-12-23 16:49).** The
37.2/min above did not hold. Read-only counts: `DONE` 54,370 at 00:17 and 80,982
at 16:33 = **27.2 chunks/min over 15.3 h**, because two ~1 h stalls
(10:30→11:44, 14:27→15:41) each swallowed about four cycles — the 22:45 defect
repeating, unbounded, because the instance ran code without T1. At that average
the 120k approved chunks left put the finish at **2026-12-26 ≈18:00**, not 12-25
17:30. The fix that mattered was the code, not the queue: the daemon was stopped
at 16:34 with `TERM` (nothing left `SUBMITTING`, no open `translation_requests`),
`main` @ `121f9d9` was deployed as five copied modules (T1, T2, T4), and it was
started again. Two orphaned fork-server pairs (46 h and 42 h old, parents gone)
from earlier restarts were killed; each database now has exactly one daemon.

Post-restart it burst first — five cycles (16:38…17:17) took `DONE` 81,493 →
83,538 in 39.4 min, 52.0/min — and that is not the steady state. Twenty-seven
cycles to 23:12 (14,841…94,841) give **13,859 chunks in 398 min = 34.8/min**,
median cycle gap 14.5 min, worst gap 28 min. Four gaps ran over 18 min and cost
~39 min in total, which is the T1 change visible in the log: the worst stall is
now half an hour, not the 60–80 min freezes the old code produced. Zero
`ERROR`/tracebacks, and `PENDING + DONE` stayed 347,144, so the restart lost
nothing. Remaining at 23:12: **105,376 approved**. ETA **2026-12-26 ≈03:30 at
34.8/min**, ≈12-25 22:40 at the 500-per-13.5-min cycle rate. Quote the rate with
any date — three different ones have applied to this round in one day.
`allow_inline_reorder` stays **off** on this instance: T4 was measured on
`fr_books` documents, not on papers.

## 7b. What we would do next (from the negative results)

Ordered by evidence, not by size:

1. **Sentence-aware splitting at ingestion.** `truncated_sentence` is the one
   dimension no phase moved (0.60 on zh_papers, 0.44 on zh_books, and it is the
   same artefact on fr). Its detector precision is 0.60 because it is real: a
   third of the chunks end mid-sentence in the source. The splitter already
   prefers clause → space → cap; the next step is to prove or drop the
   sentence-boundary preference, with the canary's `chunks ending at sentence
   punctuation 0.398 → 0.486` as the baseline. New documents only — a re-split
   changes ids and orphans existing translations.
2. **One judged sample per language for the two masthead/author predicates.**
   `publication_metadata` scored 0.980 and `author_info` 1.000 on their own
   judged flags (1.00 / 0.96 as detectors); `books`, `quick`, `ru_papers`,
   `ru_books`, `stds` and the canary instance still run the old chain because
   that sample does not transfer. Fifty
   flags per language is the whole cost of bringing six corpora onto C1.
3. **Foreign-header strip, not another drop.** Issues 1 and 12 have no stable
   band (0.06–0.85; the judge flips on the same row). The repeated-line index
   built in Phase 1 already sees the masthead; the open question is a strip that
   keeps `en`/`fa` in sync, which §9.2 of the quality review currently forbids
   for good reason.
4. **OCR `risk` stays closed** unless someone builds a structural trigger. The
   measured band selected 43% of documents at 0.38 precision, and the only band
   under 15% (single-character-line share 0.10, precision 0.75) catches none of
   the worst digital decile. Re-proposing thresholds on today's metrics is not a
   new experiment.
5. **Judge endpoint.** The Phase-2 samples were scored by hand because no judge
   endpoint was reachable from the host. The harness path exists, so re-scoring
   is a rerun, and any future rule should start there rather than repeat the
   deviation.
6. **Math-dense chunks and placeholder order → Phase 6 T3 (rejected) and T4
   (shipped), §7d.** Found on `fr_books`' OCR'd books (2026-12-22): 25 of 192
   approved chunks died with `placeholder_reordered` on the math-heavy book
   (12.1%) and 6 of 254 on the lighter one (2.4%), identically on all four
   attempts. The band table that made a span cap look right did not survive a
   paired A/B (28 → 28 failures for +38% requests) and re-sampling recovers only
   4 of 28 at +26%, so the lever was the *content*: the rejects were correct
   translations whose inline symbols had moved to Persian word order. T4 accepts
   that reorder for inline placeholders and keeps display ones pinned, which
   removes `placeholder_reordered` on both books (36 → 6 rejects, all of the
   remainder a different reason). Numbers for both tasks live in §7d.
7. **One hung request must not freeze a cycle → Phase 6 T1 + T2 (both shipped,
   §7d).** `translate_accounts.py` also handed `max_retries: 3` to the OpenAI
   SDK, on top of `with_api_retry`'s 3, and `translate_many()` committed only
   after the last request returned: observed 22:45→23:45 on 2026-12-22 with 16
   of 500 chunks committed, one open socket and 15 idle workers. T1 bounded the
   retry count (worst case 905 s, was ~3,600–4,800 s); T2 writes the DB per
   completed request, so the same hang now costs one row.

## 7c. Cross-cycle duplicates (found during the fr_books close-out)

The daemon postprocesses one export cycle at a time and the cleaner's
deduplication state is per call, so `duplicate_exact_pair` and
`duplicate_normalized_pair` only compare rows inside the current batch. Every
corpus built over many cycles kept the duplicates that span cycles:

| corpus | rows | exact duplicate `(en, fa)` rows |
|---|---:|---:|
| `fr_books` served (before its close-out) | 23,181 | 311 (1.34%) |
| `zh_papers` served | 24,549 | 79 (0.32%) |
| `zh_books` served | 12,207 | 24 (0.20%) |
| `fr_papers` staging (mid-round) | 42,196 | 905 (2.14%) |

A whole-file regeneration removes them and is deterministic (two passes on
`fr_books` produced identical bytes). Work:

1. **`fr_papers`: regenerate before promote, not after — done 2026-12-26.**
   Its staging file grew to 173,784 rows with cross-cycle duplicates; promoting
   it as-is would have shipped them. `dry-run --input
   final_translations.backfill.csv` produced a 171,510-row candidate
   (`c3f28f090d91…`, `duplicate_pairs=0`) that replaced the staging file before
   `promote`. 2,274 rows went: 1,827 duplicate pairs, 511 whole-file rule
   decisions, and 64 recovered rows the per-cycle pass had rejected. See
   ROLLOUT §12.
2. **`zh_papers` (−79) and `zh_books` (−24): declined 2026-12-23.** Both keep
   serving the files they have; the duplicates are known rows, not corruption,
   and the served shas in `docs/INSTANCES_2026-12-19.md` stay valid. Re-open only
   if a consumer complains about the duplicate rows.
3. **Tooling is in place** (`7f4ec18`): `csv_stats(pairs=True)`, the duplicate
   line in `dry-run`'s comparison, and a `promote` warning. Do not re-derive the
   number by hand.
4. **Open design question, not urgent:** the per-cycle cleaner could dedupe
   against the served file instead of only the batch, which would make the
   regeneration unnecessary. It is a code change to `TranslationPostprocessor`,
   not a config flag, and it needs its own test that a cross-cycle duplicate is
   rejected while a replayed cycle stays idempotent.

## 7d. Phase 6 — Translation-stage operability (planned 2026-12-23)

The only phase so far that starts from the *translation* stage instead of
ingestion. It exists because two defects were found by accident during the
`fr_books` OCR round (§7b items 6 and 7), and both cost real corpus content or
real hours on every instance: one drops 12% of a math-heavy book, the other
froze a 500-chunk cycle for an hour and is invisible in the DB while it happens.
Neither is a quality-gate rule, so the "one rule, one attributable change" rule
of §8 applies per task, not per phase.

### T1 — one retry layer, bounded (SHIPPED 2026-12-23)

`translate_accounts._make_client_for_env` passed `llm.max_retries` into the
OpenAI SDK while `with_api_retry` also retried three times, so one hung request
could occupy 4 SDK attempts × 3 wrapper attempts × `timeout: 300` ≈ 60–80 min.

- Change: the SDK gets `max_retries: 0` by default; `with_api_retry` owns the
  policy. `llm.sdk_max_retries` (default 0) puts the SDK layer back explicitly,
  and a start-up line now says so when it is non-zero.
- Acceptance: worst case for one chunk = `llm.max_retries` × `llm.timeout` +
  backoff ≈ **905 s at 300 s / 3 tries** (was ≈ 3,600–4,800 s);
  `tests/test_translate_accounts.py` pins all four properties (default off,
  opt-in, clamp, wrapper attempt count); full suite **1,046 passed, 8 skipped**.
- Rollout: repo-level, no config edit needed. It reaches an instance on its next
  deploy, which for `fr_papers` means *after* its round — do not restart it to
  pick this up.

### T2 — commit each result, not the whole batch (SHIPPED 2026-12-23)

`NormalTranslator.translate_many()` returned one list and
`_apply_translation_results` wrote it, so a single hung request kept up to 499
finished translations in memory and out of the DB.

- Change: `translate_many(requests, on_result=…)` invokes the callback on the
  batch thread as each future completes, so workers keep translating while the
  row is written and at most `workers` results are ever uncommitted. The commit
  body was split out of `_apply_translation_results` into
  `_commit_chunk_results` (DB writes, duplicate fan-out) plus
  `_publish_translations` (served-CSV append + deferred release). The normal
  cycle commits per result and keeps the CSV write at the cycle boundary, so the
  cleaner still sees one batch, not 500.
- Duplicate fan-out is preserved and now skips a duplicate already `DONE` from
  an earlier flush, which also removes a double-export that existed when two
  canonical chunks shared a hash. One transaction per result instead of one per
  cycle: ~500 extra commits at `batch_size: 500`, milliseconds each.
- Acceptance: with 8 locked chunks and one request that never returns, **7 of 8
  are `DONE` in the DB while the cycle is still blocked**, and the hung one is
  the only row withheld (`tests/test_per_chunk_commit.py`); the same tests pin
  callback timing, input-order return, the single-request path, the duplicate
  idempotency, and that per-result and batch commits emit identical rows. All
  five fail against the previous code. Full suite **1,052 passed, 8 skipped**.
- Rollout: same as T1 — repo-level, reaches an instance on its next deploy, so
  `fr_papers` picks it up after its round.

### T3 — cap protected math spans per chunk (REJECTED by measurement, 2026-12-23)

Nothing shipped. The hypothesis does not survive a paired A/B, and the phase's
acceptance bar is not reachable by any chunking change — the reason is worth
writing down because it is the opposite of what the round-1 table suggested.

**What was measured.** The same document text (book 0012 recovered from the chunk
cache, so both arms ingest exactly what the round ingested), same model, prompt and
contract, two chunkings, three samples per chunk, results index-aligned:

| arm | chunks | failed (1 sample) | rate | requests to 1 sample |
|---|---|---|---|---|
| today's chunking | 206 | 28 | 13.6% | 206 |
| protected spans ≤ 20 | 285 | 28 | 9.8% | 285 (+38%) |

- **Absolute failures did not move** (28 → 28) for **+38% requests**. Only the
  per-chunk rate falls, because there are more, smaller chunks.
- The 28 failures land on 23 source chunks after splitting: **7 whole-chunk
  failures had every child pass, 21 kept at least one failing child, and 2 whole
  chunks that passed now have a failing child**. So a cap redistributes failures
  between requests; it does not remove them.
- The chunk-level band table is real (0 spans never fails; 41–45 spans failed 6 of
  8 here) but it is a *level* effect, not a lever: per span the risk is roughly
  constant, so any split just trades one big risk for several small ones.

**Why there is no cheap lever underneath it.** The verdict is stable per chunk
text, not a coin flip: 135 byte-identical request pairs (the chunks the cap did not
split) disagreed **once** (1%). That confirms the round-1 observation that a
failing chunk fails on all four attempts, and it rules out "just retry it":

| samples per chunk | still failing |
|---|---|
| 1 | 28 / 206 |
| 2 | 25 / 206 |
| 3 | 24 / 206 |

Re-sampling recovers 4 of 28 at **+26% requests** on that book, and the round's own
cross-cycle log agrees (32 → 29 → 28 → 28 `placeholder_reordered` over attempts
1–4). A `contract_retries` knob was implemented, measured at that 11% recovery, and
**reverted** — it does not pay for itself.

- What shipped instead, because the measurement needed it and both are reusable:
  `scripts/measure_math_span_density.py` (read-only band/cap sweep over a chunk
  cache + status CSV) and `scripts/math_contract_canary.py` (paired A/B through the
  real gateway: `--caps` for a chunking sweep, `--attempts` for a re-sampling
  curve, `--dump` for per-chunk rows). The canary had a result-ordering bug on its
  first run (`as_completed` order zipped against request order, which invented a
  22/135 "disagreement" rate); its results are index-aligned now, and every number
  above comes from the fixed version.
- What is left to try, and it is not a chunking change: **diagnose the 28 stable
  chunks**. Find the sentence inside each one whose placeholders come back
  reordered (split the chunk in half and re-send each half — the failure localises),
  then characterise those spans (inline vs display, inside a list, adjacent to a
  superscript, inside a table cell). A rule that removes *those constructs from
  protection* or translates them by placement would be a real fix; another sample
  or another split is not. **Done: that diagnosis is T4 below, and the answer was
  "inline symbols following target word order", not a construct.**
- Do not re-run the cap experiment without reading this section: it was tried at
  20 (and swept offline at 15/25/30), it costs 38% more requests, and it buys
  nothing.

### T4 — inline placeholders follow target word order (SHIPPED 2026-12-23)

T3 closed with one instruction: diagnose the stable chunks, because the trigger
is inside the sentence. This is that diagnosis and the rule it produced. It
removes `placeholder_reordered` completely on both books that were measured.

**Diagnosis.** `scripts/localize_math_rejects.py` sends a failing chunk, cuts it
at the sentence boundary nearest the middle, re-sends both halves, and follows
the failing half until one sentence is left. It found what T3's density tables
could not: the rejects are *correct translations*. The validator required the
placeholders in source order, and Persian word order moves them:

| source | candidate | what the model did |
|---|---|---|
| `Notons $e_y$ le vecteur unitaire radial au point $O$` | `… نقطه $O$ … $e_y$ …` | fronted the locative, so `$e_y$` arrives after `$O$` |
| `la force exercée sur la charge $q$` | `… $q$ … نیروی … ` | verb-final clause moved the object first |

Nothing is dropped, duplicated or invented; only the order differs, and the
order is exactly what "translate into Persian" is allowed to change. 25 of the
26 rejects on doc 44 and 5 of the 5 on doc 46 were this shape.

**What shipped.** One rule: `validate_protected(..., allow_reorder=True)` accepts
a candidate in which **inline** placeholders have changed places, and keeps every
other check (each placeholder exactly once, unaltered, no invented TeX, restores
to the span it masked). Display placeholders (`$$…$$`, `\[…\]`, an environment)
stay pinned: an inline placeholder may swap with another inline placeholder, but
nothing may cross a display construct, because its position in the paragraph is
meaningful. `restore()` re-validates under the same flag and compares the
restored raw spans by occurrence rather than by position.

- Opt-in, repo default **off**: `translate.math_protection.allow_inline_reorder`
  (`false` everywhere in this repo; validated as a boolean). No instance changes
  behaviour until its config says so.
- Reaches both translation paths: `normal_translator.translate_normal_request`
  carries the flag on the request, and `worker_syncer` resolves it from the
  current config, so a batch-API replay validates under the same rule.

**Measured** (same model, prompt and contract; one sample per chunk; rule scored
offline against the stored candidates with `scripts/score_math_reorder_rule.py`,
so both arms see byte-identical responses):

| book | chunks | rejected by shipped rule | after T4 | reorder failures recovered |
|---|---|---:|---:|---:|
| doc 44 = `0012` (math-heavy) | 206 | 26 (12.6%) | **1 (0.5%)** | 25 of 25 |
| doc 46 = `0047` (lighter) | 343 | 10 (2.9%) | **5 (1.5%)** | 5 of 5 |
| both | 549 | 36 (6.6%) | **6 (1.1%)** | **30 of 30** |

The rule touched no other reason: doc 46's remaining rejects are
`placeholder_altered`, `target_tex_invented`, `restoration_mismatch` and two
`provider_output_invalid`, and doc 44's one is `target_tex_invented`.

**Why it is not a loose rule.** Over 549 chunks and 131 moved placeholders, every
single moved span was inline (117 on doc 44, 14 on doc 46), the largest
displacement was 4 positions, and **no display placeholder moved and no
placeholder crossed a display slot** - the guard the rule keeps was never the
thing being asked for. That is the opposite of the T3 result, where the failures
were spread across the whole chunk and no knob bound them.

- Acceptance: `tests/test_math_protection.py` pins default rejection, acceptance
  with the flag, `restore()` placing raw spans at their new positions, the
  display pin (including that it rejects through `restore()`), and that missing,
  duplicate, invented and restoration rules all still fire with the flag on;
  `tests/test_normal_translator.py` pins the same through the real request path;
  `tests/test_math_journey.py` pins the config default and the boolean check.
  Full suite **1,076 passed, 8 skipped** (two pre-existing
  `tests/test_catalog_export.py` failures from a `duckdb` API change, unrelated).
- Rollout: deploy, then flip `allow_inline_reorder: true` per instance. Measure
  on that instance's own corpus first: the two samples here are French books, and
  the mechanism is word-order driven, so a language whose math sits in a fixed
  slot may recover less (it cannot recover less than zero).
  **Live on `fr_books_pipeline` 2026-12-23 16:40** (the sample corpus);
  **deployed and off on `fr_papers_pipeline` 16:34** — papers text is unmeasured.
- Tooling: `scripts/localize_math_rejects.py` (bisect to the failing sentence,
  now reporting the candidate the validator saw) and
  `scripts/score_math_reorder_rule.py` (score a rule offline against a
  `--dump --dump-raw` sample). `math_contract_canary.py` lost its dead `--caps`
  sweep when the splitter knob was reverted, and now counts spans via `mask()`.

**What it does not fix.** `target_tex_invented`, `placeholder_altered`,
`restoration_mismatch`, and `provider_output_invalid` (still the dominant
`zh_papers` failure: 973 in one round) are untouched. Do not read the table above
as "math rejects are solved": it says the order rule was wrong, and that the
remaining reasons are the ones to measure next.

### Out of scope

Cross-cycle duplicate cleaner design (§7c item 4), OCR `risk` mode (§7b item 4)
and the foreign-header strip (§7b item 3) stay where they are. All three need a
judged sample; T1–T3 do not.

## 8. Rules that apply to every phase

These come from how the earlier work was reviewed; they are not style
preferences.

1. **One rule, one attributable change.** No batched drop rules. A reviewer must
   be able to revert one rule without touching another.
2. **Measure before shipping.** Every drop rule has a judged sample of its own
   flags, a precision, a Wilson interval, and a documented rejected band.
3. **Never line-strip.** `en` and `fa` are wrapped independently; removing a line
   from one desynchronises the pair. Whole-row (or whole-chunk) rejection only.
4. **Back up before any write to an instance.** Export DB, chunk cache, batches,
   served file into a timestamped backup directory inside the instance.
5. **Byte-identical regeneration.** A cleaner change must reproduce the same
   output twice; record the sha.
6. **Do not touch uncommitted user work.** The working tree may carry `config.yaml`,
   `normal_translator.py`, `tests/test_normal_translator.py` changes that are not
   part of this roadmap.
7. **Measure on normalized text** once Phase 1 lands. Any gate number measured
   before it is obsolete.

## 9. Decisions needed before Phase 1 starts

1. Which instances are in scope for task 3, and which is the canary?
2. Is there a re-translation budget for backfilling existing documents, or is
   C2 new-documents-only?
3. May Phase 3 conclude "do not ship `risk` mode"? (Recommended: yes — the
   30-document evidence makes that a plausible, honest outcome.)
4. Judge budget for the Phase 2 samples: 50 per rule × ~6 rules, plus the
   Phase 3 shadow sample. If the budget is lower, cut the sample size and widen
   the interval rather than skipping the sample.
