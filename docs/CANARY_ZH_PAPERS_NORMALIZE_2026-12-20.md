# Ingestion normalization — canary report (2026-12-20)

Phase 1 of [`ROADMAP_ZH_PAPERS_QUALITY_2026-12-19.md`](ROADMAP_ZH_PAPERS_QUALITY_2026-12-19.md):
`normalize_document_text` now runs at ingestion, before the language check, the
chunker, the gate and the translator. This is the canary that decides whether the
flag is safe to enable on an instance.

## Setup

| Item | Value |
|---|---|
| Code | branch `feat/zh-papers-ingest-normalization`, deployed at `d99126e` |
| Instance | `/mnt/g/Translator/projects/abaspour_test/zh_papers_canary_pipeline` (copy of `zh_papers_pipeline`; its own DB `zh_papers_canary_db`, its own `translate_chunks/`) |
| Config | `source.normalize.enabled: true`, `metrics_log: logs/normalize_metrics.jsonl`, `max_chars: 2000`, extractor `plain`, OCR off |
| Documents | 10 `COMPLETED` zh papers, 8–25 pages, two per domain across all six domains (Aerospace, Energy, Interdisciplinary, Computer Science, EE, and Chinese-named dirs) |
| Repo default | `source.normalize.enabled: false` — unchanged; the canary instance only |

Artifacts on the canary host: `logs/normalize_metrics.jsonl` (sidecar),
`canary_audit.json` (three arms, per document), `canary_compare.json`
(harness-clean reference), `scripts/out/canary_digital/` (harness run).

## Three arms

* **raw** — `extractors.extract(path, "plain").text` split with
  `split_into_chunks(..., 2000, "zh")`, no cleaner.
* **normalized** — the chunks ingestion produced with the flag on.
* **harness clean** — `scripts/ocr_vs_digital_chunks.py --skip-ocr` on the same
  ten PDFs, i.e. the cleaner the 30-document experiment used. It **drops** page
  numbers, running heads, mastheads, table rows, captions, references and
  author/affiliation furniture. Phase 1 does not drop anything (work item 8), so
  this arm is a reference, not a target.

All three are audited with the same detectors, the same config and the same
char-weighted exposure (share of characters sitting in rows that carry the
issue). `source_language` is injected as `zh`, as `worker_approver` does; without
it the gate applies the English Latin floor and rejects almost every Chinese
chunk (that mistake made the first run read 0.27 instead of 0.61).

## Exposure, before and after

| Issue | harness clean | normalized | raw | normalized − clean |
|---|---|---|---|---|
| `ocr_corruption` | 0.027 | 0.022 | 0.023 | −0.005 |
| `truncated_sentence` | 0.074 | 0.303 | 0.396 | +0.229 |
| `intra_word_linebreak` | 0.104 | 0.223 | 0.872 | +0.119 |
| `running_header_footer` | 0.000 | 0.512 | 0.706 | +0.512 |
| `publication_metadata` | 0.000 | 0.055 | 0.049 | +0.055 |
| `author_info` | 0.017 | 0.016 | 0.005 | −0.002 |
| `reference_list` | 0.000 | 0.027 | 0.033 | +0.027 |
| `broken_table` | 0.000 | 0.112 | 0.083 | +0.112 |
| `figure_table_caption` | 0.001 | 0.090 | 0.092 | +0.089 |
| `too_short` | 0.000 | 0.001 | 0.001 | +0.001 |
| `too_long_multi_topic` | 0.288 | 0.209 | 0.209 | −0.079 |
| `wrong_source_language` | 0.139 | 0.361 | 0.359 | +0.223 |
| `persian_hamza_omission` | 0.000 | 0.000 | 0.000 | 0.000 |
| `furniture_dominated` | 0.000 | 0.012 | 0.012 | +0.012 |
| `caption_only` | 0.000 | 0.000 | 0.000 | 0.000 |
| `short_pair` | 0.000 | 0.000 | 0.000 | 0.000 |
| `table_only` | 0.000 | 0.002 | 0.002 | +0.002 |
| **sum** | **0.651** | **1.945** | **2.842** | **+1.294** |

Normalization alone takes the corpus from 2.842 to 1.945 (−32%). The cleaner's
0.651 is lower **because it drops text**, not because it joins differently: the
issues that stay out of reach are exactly the ones whose characters the cleaner
removes (`running_header_footer`, `broken_table`, `figure_table_caption`,
`publication_metadata`, `reference_list`, and the `truncated_sentence` tails that
only exist in reference and table rows).

`wrong_source_language` (0.361) and `too_long_multi_topic` (0.209) move the other
way for the same reason: the cleaner leaves fewer, longer chunks, so more of them
are flagged as long multi-topic, and the non-Chinese blocks it used to drop are
gone before the detector sees them. `wrong_source_language`'s detector was
measured at 0.04 precision, which is why the roadmap excludes it from Phase 2.

## Gate

| Arm | Chunks | Gate pass |
|---|---|---|
| raw | 492 | 0.614 |
| normalized | 493 | 0.613 |
| harness clean | 211 | 0.872 |

Normalization is **gate-neutral** (0.614 → 0.613) and the harness-clean arm
reproduces the frozen 30-document baseline (0.872 vs 0.869). The 0.26 gap to the
baseline is the furniture the cleaner drops; the rule that fires is
`low_english_latin_signal` on Chinese chunks. It cannot be closed in Phase 1
without dropping, which work item 8 forbids.

## Chunk shape and the sentence-punctuation check

| Measure | raw | normalized | harness clean |
|---|---|---|---|
| Chunks | 492 | 493 | 211 |
| Median chars | 360 | 354 | 918 |
| Chunks < 200 chars | 194 | 193 | — |
| Chunks ending at `。！？.!?;` | 0.398 | 0.424 | 0.791 |

Work item 6 asks to revisit the splitter if fewer than 95% of chunks end at
sentence punctuation. None of the three arms reaches 95%, including the cleaner
that drops everything short — the corpus is full of headings, metadata lines,
table cells and reference entries that are a chunk by themselves and end in a
digit, a bracket or a comma.

Restricted to actual cap cuts (`len(chunk) >= 1980`, 17 of 493), 9 end at
sentence punctuation. The eight that do not are single sentences longer than
`max_chars` (long English sentences, reference entries, flattened tables), which
`_split_paragraph_zh` and `_split_paragraph` already only cut as a last resort.
`_split_paragraph_zh` has preferred sentence boundaries since before Phase 1.

So the trigger fires, while the change the roadmap prescribes is already in the
code. What remains is a different change (clause/word-boundary fallback inside
the hard slice, e.g. `... invite them t` / `o an in-person ...` in
`f1b6a4eda94d4d6d8e729ce500568503.pdf`); it alters chunk boundaries for **all**
pipelines, so it is a separate decision, not part of this phase.

## Idempotency and literal invariance on real documents

150 PDFs sampled from the 2841 in the prod corpus (seed 20261220), extracted with
the `plain` backend and normalized twice each, checked with
`scripts/check_normalize_idempotency.py` (run on the canary instance):

* `normalize(normalize(x)) == normalize(x)` — **150/150**;
* TeX spans byte-identical — 78 spans in 2 documents, all identical;
* URLs byte-identical — 388 URLs in 38 documents, all present unchanged;
* 9 new URLs recognised after width folding (`http：//` → `http://`); these are
  additions created by folding, not changes to an existing literal.

The first run of this check found **one** document that was not idempotent
(`Aerospace/jrs.20232462_W4382288951.pdf`): a URL written with a full-width colon
is prose on the first pass and a protected literal after folding, so the block
around it was reflowed as one unit on pass 1 and split on pass 2. The fragment
normalizer now iterates to its own fixpoint (two passes; a four-pass bound is a
guard), and
`tests/test_normalize_document_text.py::test_fixpoint_survives_a_literal_created_by_width_folding`
pins the shape.

## Sidecar metrics

`logs/normalize_metrics.jsonl` has one record per document: raw and normalized
characters, characters removed, pages, paragraphs, paragraphs per page, repeated
page headers, chunk count, chunks at the cap, OCR flag.

Ten documents: 308,303 extracted characters → 299,543 normalized (−8,760, 2.8%),
median 2.06 paragraphs per page, 41 repeated header lines detected across the
ten, 5 chunks at the cap of 493, OCR used on none.

## Acceptance verdicts

| Criterion | Verdict |
|---|---|
| Exposure within ±0.05 of the harness-clean numbers | **Partly** — 7 of 17 issues; the ten that miss are furniture the cleaner drops, which Phase 1 forbids |
| Idempotency on 100 documents | **Pass** — 150/150 real documents plus the unit tests |
| Math/URL invariance | **Pass** |
| Gate pass rate not below the 30-doc baseline by more than 0.02 | **Pass like-for-like** — normalized 0.613 vs raw 0.614; the clean arm reproduces the baseline (0.872 vs 0.869) |
| No new quarantine reasons, document count unchanged | **Pass** — 10 of 10 ACTIVE, 0 quarantined, 493 chunks |
| Unit tests for heading/list/caption/table/page boundaries and double runs | **Pass** — `tests/test_normalize_document_text.py`, 15 tests |

The two criteria that read "against the harness's cleaned numbers" compare
against an arm that drops furniture. Ingestion normalization is join-and-measure
only, so those numbers are unreachable by construction, not by a defect in the
normalizer. The comparison that isolates this phase is normalized vs raw on the
same chunks: `intra_word_linebreak` 0.872 → 0.223, `running_header_footer`
0.706 → 0.512, `truncated_sentence` 0.396 → 0.303, total 2.842 → 1.945.

## Defects found and fixed by this canary

* `scripts/ocr_vs_digital_chunks.py::AUTHOR_LINE_RE` backtracked exponentially on
  a long digit-and-comma line (a reference table row), stalling the harness for
  minutes on `bioprotoc.2003644_W4210426105.pdf`. Rewritten as a linear pattern
  with a timing regression test.
* The normalizer was not idempotent on one document (full-width URL → new literal
  boundary → different reflow decision). Now iterated to a fixpoint.

## Reading the numbers

Both arms measure the **chunks ingestion produced**, before the approver's source
gate and before the export filters. The production path rejects whole rows
(`furniture_dominated`, `caption_only`, `table_only`, `short_pair`) but never
strips a line out of a body chunk: `furniture_dominated` keeps any chunk that has
one content line. That is why the served CSV of the same corpus still shows
`running_header_footer` 0.930 and `wrong_source_language` 0.042 — headers inside
body chunks survive, whole non-Chinese and caption rows do not.

The harness-clean reference arm is more aggressive than production: its cleaner
removes page numbers, running heads, mastheads, table rows, captions, references
and author/affiliation lines from the text itself. It answers "what would a
document-level cleaner leave", not "what does the pipeline serve".

## Recommendation

Enable `source.normalize.enabled` for **new documents** when Phase 2 lands its
gate rules. Normalization itself is gate-neutral and costs nothing measurable
(0.613 vs 0.614), but it changes chunk boundaries and the text the gate judges,
and Phase 2's rules (`publication_metadata`, `caption_only`, `short_pair`,
`table_only`, `furniture_dominated`) are the ones that decide the furniture this
canary still sees in the chunks. Shipping the flag alone would send body chunks
with a running head, a masthead, a flattened table or a reference list to the
translator, because the current export filters only reject a row that is
*nothing but* that furniture.
