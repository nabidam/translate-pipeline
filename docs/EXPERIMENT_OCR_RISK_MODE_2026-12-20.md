# OCR `risk` mode: shadow evaluation and decision

**Date:** 2026-12-20
**Status:** instrument implemented; **`risk` mode not shipped** — default stays
`thin_text`, shadow ships off.
**Roadmap:** phase 3 of `ROADMAP_ZH_PAPERS_QUALITY_2026-12-19.md`.
**Inputs:** `EXPERIMENT_OCR_VS_DIGITAL_30DOCS_2026-12-19.md` (paired arms),
`CANARY_ZH_PAPERS_NORMALIZE_2026-12-20.md` (the normalized digital text the
trigger reads).

## 1. Question and decision rule

The 30-document comparison says OCR wins on raw text and stops winning after
the cleaner. A per-document trigger is therefore only justified if it finds
documents where **cleaned digital** still fails. The roadmap's gate is explicit:
ship `mode: risk` only at a threshold that

- selects **≤ 15%** of the corpus,
- has **precision ≥ 0.70** for "OCR is better by > 0.2 cleaned exposure",
- and catches the worst cleaned-digital decile with **recall ≥ 0.80**.

Anything else keeps `thin_text` as the default and ships only the shadow
instrument. That is the outcome here.

## 2. What was implemented

- `ocr_risk.py`: the trigger. Three signals measured on the normalized digital
  text — paragraphs per page, single-character line share, and the share of
  chunks the splitter cuts at the 4,000-character cap (20-character tolerance,
  the same band the 30-document harness reports). A document is a candidate
  when any band fires. Pure function, no document database, no OCR arm.
- `pdf_ingester.py`:
  - `source.ocr.mode`: `off | thin_text | risk | all`, default `thin_text`.
    Existing instances keep today's behaviour without a config edit.
  - `source.ocr.shadow`: run the trigger and OCR arm, record both arms, keep
    digital. Off by default and never changes chunk rows.
  - `source.ocr.risk.*`: the three thresholds.
  - `source.ocr.max_candidates_per_run` (default 50), reset at the start of
    every `ingest_new_pdfs` call.
  - Fallback semantics: `thin_text` stays fail-closed (a thin document has no
    usable digital arm). `risk`/`all` fall back to digital on OCR failure, low
    OCR text, an OCR-arm language failure, a failed OCR quality gate, or a
    spent candidate budget. A document with usable digital text is never
    quarantined because the OCR service is down.
  - The OCR sha256 cache and `OcrQualityGate` are reused unchanged. Per-chunk
    gate drops stay in the OCR arm; a gate *error*, a clean-ratio failure, or
    an all-rejected arm is a vote for digital.
  - Normalization (phase 1) runs on the chosen arm; OCR text is normalized as
    one document because its page offsets do not describe the digital pages.
- `scripts/evaluate_ocr_risk_mode.py`: the decision harness. Reuses cached
  paired arms; no OCR calls.
- `config.yaml`: all keys documented in the commented `source.ocr` block.
- Tests: `tests/test_ocr_risk.py`, `tests/test_ingest_ocr_risk.py` — selection,
  non-selection of a well-structured document, fallback on OCR error,
  fallback on quality-gate rejection, cache reuse, shadow keeping digital,
  per-run budget, thin-document fail-closed, and invalid-mode startup.

## 3. Sample and method

The evaluation reuses `scripts/out/ocr_vs_digital/run_20261220_30docs` (the
30-document random sample of 467 completed 6–20-page Chinese documents; 337
pages; seed `20261220`). Trigger metrics are computed on the **production
normalized** digital text, not the harness's cleaned text: the raw digital
pages are re-run through `preprocess_translations.normalize_document_text` with
the shipped gate config, then measured by the same `ocr_risk` helper the
ingester uses. Outcome is the per-document cleaned exposure difference from the
shipped audit detectors; positive means OCR is cleaner.

**Protocol deviation.** The roadmap asks for 100 documents sampled across the
trigger range. Only the 30 paired arms are present on this host, and the
instance directories that would supply 70 more PDFs are not mounted
(`/mnt/g/Translator/...` does not exist here). The 30-document draw is random
over the same frame and covers the trigger range (paragraphs/page 1.0–6.1), so
the direction is usable; this report does not claim the 100-document precision
the protocol specifies. A positive result would have required the full draw.
The result is negative by a wide enough margin that the missing 70 documents
are unlikely to rescue the default band.

Two further limitations, both inherited from the 30-document run:

- exposure is the cleaned arm, **before** the phase-2 gate rules are applied to
  these chunks, so it is an upper bound on gated exposure;
- the detectors were calibrated on exported rows and are weak on recognition
  errors; there is no judge in this evaluation.

## 4. Result at the configured band

Trigger: `max_paragraphs_per_page: 1.0`,
`max_single_char_line_share: 0.15`, `chunks_at_cap_share: 0.0` (any band).

| Metric | Required | Measured |
|---|---:|---:|
| Selected share | ≤ 15% | **43%** (13/30) |
| Precision, OCR better by > 0.2 | ≥ 0.70 | **0.38** (5/13) |
| Top-decile recall (worst 3 digital) | ≥ 0.80 | **67%** (2/3) |
| Mean delta, selected (digital − OCR) | — | **+0.080** |
| Mean delta, unselected | — | **+0.215** |

**Eligible to ship: no.** The selected group is actually *less* likely to
benefit from OCR than the unselected group, which is the opposite of the
trigger's purpose. The two documents the trigger catches in the worst decile
are `jig.210330` (+0.083, barely better on OCR) and `jrs.20232618` (−0.147,
worse on OCR). The worst digital document, `dqkx.2022.383` (digital 2.245,
OCR 1.115, delta +1.129), is **not selected**: its paragraphs/page is 1.33,
just above the 1.0 ceiling. That single miss is the clearest failure of the
paragraph signal.

## 5. Does any band separate?

Each signal was measured alone; the other two are pinned at values that cannot
fire. The full table is produced by the script; the decision-relevant rows:

| Band | Threshold | Selected | Share | Precision | Top-decile recall | Eligible |
|---|---:|---:|---:|---:|---:|---|
| paragraphs/page | 1.0 | 10/30 | 33% | 0.40 | 1/3 | no |
| paragraphs/page | 1.5 | 16/30 | 53% | 0.44 | 2/3 | no |
| paragraphs/page | 2.0 | 21/30 | 70% | 0.38 | 3/3 | no |
| single-char line share | 0.10 | 4/30 | 13% | 0.75 | 0/3 | no |
| single-char line share | 0.15 | 1/30 | 3% | 1.00 | 0/3 | no |
| chunks at cap | 0.0 | 3/30 | 10% | 0.33 | 1/3 | no |
| chunks at cap | 0.05 | 2/30 | 7% | 0.50 | 0/3 | no |
| defaults (OR) | — | 13/30 | 43% | 0.38 | 2/3 | no |

There is no eligible row. The closest shape is the single-character-line band
at 0.10: it selects 13% with precision 0.75, but it catches **none** of the
worst digital decile. Tightening it to 0.15 reaches precision 1.00 on a single
document and is useless as a selector. The chunk-cap band is small and
imprecise; the paragraph band has to widen past 15% before it finds the worst
documents, and even then precision stays below 0.45.

This is consistent with the 30-document arm result: after normalization, the
remaining cleaned exposure is mostly furniture, captions, tables and detector
artefacts, not the page-level structure this trigger measures. The signal that
would find `dqkx.2022.383` is not paragraphs-per-page; it is a content-level
detector (the same one the phase-2 gate now measures), which the gate runs
after chunking and cannot use for arm selection.

## 6. Decision

1. **Do not ship `source.ocr.mode: risk` as a default or per-instance switch.**
   The configured band and every isolated band fail the roadmap's gate.
2. **Keep `mode: thin_text` as the default.** It preserves today's behaviour,
   including fail-closed quarantine for genuinely scanned documents.
3. **Ship the shadow instrument with `shadow: false`.** An instance may set
   `mode: risk` + `shadow: true` to collect comparison records without
   changing its corpus. The record is one JSONL line per document:
   trigger reasons and metrics, both arms' chars/chunks/deterministic gate
   pass, the OCR quality-gate verdict, `budget_exhausted`, and
   `chosen: digital`.
4. **Record the negative result.** No further threshold tuning on this sample
   is justified; a different sample or a different signal is a new experiment.

The roadmap explicitly allows this outcome. It is not a failure of phase 3: the
phase's deliverable includes the instrument and the decision, and the 30-document
evidence already predicted it.

## 7. What would change the answer

- A **100-document paired draw** across the trigger range, as specified. The
  current 30 are random, not stratified by trigger band; a stratified draw
  could show a narrow band the random sample lacks. It would not raise the
  default band's precision from 0.38 to 0.70 on this data.
- A **content-level trigger** measured before chunking, e.g. table/caption/
  reference line share or a masthead block detector. That is phase 2's
  territory, and the phase-2 report already shows those rules remove only
  0.143% of the corpus; using them for arm selection is a new design, not a
  threshold edit.
- A **gated-arm evaluation** (phase 2 applied to both arms before exposure).
  It could change which documents are worst, but it would not make the current
  paragraph signal more specific to OCR's advantage.

## 8. Reproduction

```bash
# Decision harness on the cached paired arms (no OCR calls, ~2 s).
.venv-local/bin/python scripts/evaluate_ocr_risk_mode.py \
  --run-dir scripts/out/ocr_vs_digital/run_20261220_30docs \
  --out /tmp/opencode/ocr_risk_eval.md

# The phase-3 tests.
.venv-local/bin/python -m pytest -q \
  tests/test_ocr_risk.py tests/test_ingest_ocr_risk.py

# Full suite (the catalog export file has pre-existing duckdb failures).
.venv-local/bin/python -m pytest -q --ignore=tests/test_catalog_export.py
```

Suite result at this commit: **1,020 passed, 8 skipped**.

## 9. Rollback

`source.ocr.mode: thin_text` and `source.ocr.shadow: false`. No schema change,
no data migration, no chunk-cache format change. The risk path only runs when
the config names `risk` or `all`; with the default config it is inert.
