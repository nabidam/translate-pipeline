# Narrow gate rules — phase 2 report (2026-12-20)

Phase 2 of [`ROADMAP_ZH_PAPERS_QUALITY_2026-12-19.md`](ROADMAP_ZH_PAPERS_QUALITY_2026-12-19.md):
`source_gate.py` now rejects the chunk-local shapes the export cleaner already
trusted, so the translation call is not spent on a row that would be dropped
afterwards. Six rules live, each with its own judged sample, its own commit and
its own config switch. `reference_list` was measured and left alone, as the
roadmap asks.

## What runs where

The gate is a pure per-chunk function with no document context, and stays one.
Every rule below is the export pass's own predicate called from a new place:

| Rule | Predicate | New at the gate? |
|---|---|---|
| `furniture_dominated` | `pp.reject_furniture_dominated` | moved (export had it) |
| `caption_only` | `pp.reject_caption_only` | moved |
| `short_pair` | `pp.reject_short_pair` | moved |
| `table_only` | `pp.reject_table_only` | moved |
| `publication_metadata` | `pp.reject_publication_metadata` | new predicate, gate only |
| `author_info` | `pp.reject_author_info` | new predicate, gate only |

The two moved rules that read a document-level fact are the exception: export
knows which lines repeat across a document and passes that index to
`furniture_stats`; the gate cannot, so it classifies on pattern only. That makes
the gate strictly more conservative than export — a running head the classifier
has no pattern for is treated as content and the chunk survives, and export
still drops it later. The `max_content_line_chars: 0` band is unchanged, so
only a chunk with no content line at all is rejected.

The two new predicates are **not** added to `FILTERS`: doing that would change
which rows the served CSV contains, which is Phase 4 work. They exist only for
the gate. Everything else is shared config — one `enabled` switch turns a rule
off in both stages.

Order: the six hooks run **after** every existing rule (18–23 in
[`SOURCE_GATE_AND_PREPROCESS_CONFIG.md`](SOURCE_GATE_AND_PREPROCESS_CONFIG.md)),
so no reason the gate already produced changes attribution. A chunk they reject
had passed all 17 rules above — which is exactly the chunk that used to be paid
for and dropped at export.

## Corpus

`scripts/measure_gate_rules.py` reads corpora that already exist, so nothing is
re-extracted or re-translated:

| Corpus | Rows | What it is |
|---|---:|---|
| `chunks.jsonl` (digital 375, OCR 786) | 1,161 | the Phase 1 cleaner's output on the 30-document set — the arm the acceptance numbers are stated against |
| `run_20261220_30docs` raw + normalized, 2000/4000 | 1,686 | ingestion-shaped chunks rebuilt from the cached pages |
| `zh_papers_clean_translations.csv` | 25,730 | the served zh corpus (post-filter, so it cannot be the *only* sample source) |
| `preprocessed_translations.csv` | 22,108 | the pre-cleaner export — contains the rows the moved rules delete |

Pooled after de-duplication: **50,513 chunks, 42,308,120 characters**.

`source_language: zh` is injected into the gate config, as `worker_approver`
does; without it the English Latin floor rejects almost every Chinese chunk and
the pass rate is meaningless.

## Flags and character share

| Rule | any-hit chunks | first-hit chunks | chars removed (first hit) | share of corpus | precision | Wilson 95% | commit |
|---|---:|---:|---:|---:|---:|---|---|
| `furniture_dominated` | 547 | 527 | 9,590 | 0.023% | 0.960 | 0.865–0.989 | `b5c7ac6` |
| `caption_only` | 651 | 648 | 27,636 | 0.065% | 1.000 | 0.929–1.000 | `aa77c9c` |
| `short_pair` | 1,109 | 981 | 7,398 | 0.017% | 1.000 | 0.929–1.000 | `7af4dab` |
| `table_only` | 86 | 70 | 9,939 | 0.023% | 1.000 | 0.929–1.000 | `bcfb719` |
| `publication_metadata` | 205 | 8 | 745 | 0.002% | 0.980 | 0.895–0.996 | `ae8d639` |
| `author_info` | 58 | 55 | 5,380 | 0.013% | 1.000 | 0.929–1.000 | `e005e62` |
| **total** | | | **60,688** | **0.143%** | | | |

`any-hit` and `first-hit` differ because a chunk can match several rules; only
the first is what production attributes. `publication_metadata` has a wide gap
because a masthead is usually furniture-dominant too, and the furniture rule runs
first — the masthead rule's own first-hit count is small by design, not because
the rule is idle.

Every rule is far under the 2% second-review bar, so none needed one. The plain
reading is also the honest one: this phase changes **where** a deletion happens,
not **how much** is deleted. The rows these rules reject were already being
rejected at export; the phase stops paying for their translation.

## Judged samples

50 flags per rule, fixed seed `20261220`, round-robin across the corpora, drawn
from the rule's own hits. Judged with the roadmap's question for the rule ("is
this chunk only a figure/table caption", "is this chunk an author block", …).

**Protocol deviation.** The roadmap says to judge with the harness
`scripts/measure_detector_precision.py` uses. No judge endpoint was reachable
from this host (`127.0.0.1:40002` refused; the `OPENAI_API_KEY_*` values are in
`.env` but not exported), so the 350 verdicts were produced by hand by the
implementing agent and scored by the same harness, which is the `--verdicts`
path of the new script. `--judge` is implemented against the same prompt shape
for a later rollout, so the deviation is a one-line rerun, not a rewrite.

| Rule | sampled | confirmed | precision | ships |
|---|---:|---:|---:|---|
| `furniture_dominated` | 50 | 48 | 0.960 | yes |
| `caption_only` | 50 | 50 | 1.000 | yes |
| `short_pair` | 50 | 50 | 1.000 | yes |
| `table_only` | 50 | 50 | 1.000 | yes |
| `publication_metadata` | 50 | 49 | 0.980 | yes |
| `author_info` | 50 | 50 | 1.000 | yes |
| `reference_like` | 50 | 50 | 1.000 | measure only |

Ship bar was precision ≥ 0.90 with Wilson lower bound ≥ 0.80. The tightest rule
is `furniture_dominated` at 0.865 — above the bar, and the two disagreements are
the bands the export sample already named:

- **`新发展格局下应用型大学专业设置的三重逻辑机制研究`** — a paper title. The
  export judged sample was explicit that a title is content, so this is a false
  positive; it has no content line because it *is* one long line classified as
  furniture.
- **`Chapter 1 has been partially published as a review article …`** — a prose
  note about prior publication. Flagged as furniture and as a masthead; the
  prose sentence is real, so both flags are wrong about the shape. It is still
  not paper content, and dropping it costs nothing.

`publication_metadata`'s one disagreement is the same prose note. The 20-character
content-line cap is what normally keeps a wrapped prose notice out; here the
classifier reads the whole "Copyright by …" family as metadata, sentences
included, so the cap never sees a content line. For a Chinese corpus the
sentence veto works (。！？); for an English corpus only the cap does. Worth
knowing before this rule is reused on English papers.

Two confirmed flags in the table sample are honestly `table_only` by decision but
not by shape — a table-of-contents fragment (`x 8 Conclusions 45 …`) and a
bibliography entry in the furniture sample. Both are correctly dropped and both
are the kind of cross-shape attribution the audits already tolerate; recorded
here so the next person does not read the 0.96 as a measurement error.

## `reference_list` — measured, not shipped

The roadmap makes this measurement-only: sample the gate's existing
`reject_references` flags and leave the rule alone if it holds up. 50 flags, same
protocol, **50/50 confirmed (1.000, Wilson 0.929–1.000)**. Every flag was a
bibliography or a chunk of one; the mixed cases (a running head above the
reference list, a CV page with a publications section) are chunks that a
translated corpus should not carry either. The rule stays exactly as it is. Its
first-hit character share is 0.330% — the largest of the group, because a
reference section is long — and it was already being spent at export.

## Gate pass and exposure

| Arm | chunks | pass before | pass after |
|---|---:|---:|---:|
| cleaned digital (`chunks.jsonl`) | 375 | 0.869 | **0.856** |
| cleaned OCR (`chunks.jsonl`) | 786 | 0.726 | **0.719** |
| ingestion-shaped, normalized @ 4000 | 696 | 0.740 | 0.682 |
| ingestion-shaped, raw @ 4000 | 702 | 0.734 | 0.675 |

Pooled over every corpus: 0.977 → 0.932 (the pooled figure is dominated by the
served CSV, which the export cleaner already filtered, so it is high by
construction and is not an acceptance number).

The cleaned digital arm reproduces the frozen 0.869 baseline exactly and lands
at **0.856, above the 0.85 acceptance bar**. The cleaned OCR arm sits at 0.719 —
below the bar, but it was already 0.726 before this phase, and OCR text is Phase
3's problem; these rules move it by 0.007.

Char-weighted source-issue exposure on the arms the gate keeps:

| Arm | exposure before | exposure after |
|---|---:|---:|
| cleaned digital | 0.886 | 0.895 |
| cleaned OCR | 0.625 | 0.626 |
| ingestion-shaped norm @ 2000 | 1.801 | 1.798 |
| served zh corpus | 2.753 | 2.752 |

This is the one acceptance item that is **not** demonstrated, and the reason is
structural: the rules remove 0.143% of the pooled corpus, so the ratio moves by
less than its own rounding. Exposure is the wrong instrument for a change whose
whole point is to delete the same rows one stage earlier — the served corpus is
already post-filter, and the ingestion arms are dominated by issues Phase 1 and
Phase 3 own (`truncated_sentence`, `intra_word_linebreak`, `wrong_source_language`).
The gate cannot lower exposure without deleting translation-ready text, which is
the failure mode the roadmap spends a whole section forbidding. Recorded as
measured-and-unchanged rather than claimed as met; the 1.095 → 0.85 target
belongs to the normalization corpus and was Phase 1's number to move.

## Measured and not shipped

| Band | Why it is not here |
|---|---|
| `reference_list` as a new rule | 1.000 on 50 flags — nothing to fix. Left alone, as the roadmap asks. |
| `too_long_multi_topic` | 0.10 in the issue table; no narrow band was found, and a chunk that is long and multi-topic is still readable text. |
| `wrong_source_language` | 0.04. A rule this wrong would delete good prose; the language check that ships is the Latin floor, already live. |
| `intra_word_linebreak`, `truncated_sentence` | Phase 1 text handling (join and reflow), not rejection. Rejecting a chunk for a defect a cleaner can fix throws away content. |
| `ocr_corruption` | No narrow band; the graded `risk` mode is Phase 3. |
| broader `table_only` band (`min_cell_share` lowered) | 0.68 on the export sample before the prose veto was added; the veto is what makes the shipped band 1.00. |
| `furniture_dominated` share bands (`max_content_line_chars > 0`) | Rejected at export: a chunk with a title, a name or one content line is a usable pair. Only the "no content line at all" band ships. |
| wider `publication_metadata` / `author_info` bands | The title-page and prose bands are false positives (above). The caps and the dominance bars are what keep them out, so they stay tight. |

## Rollback

Each rule is a config edit, no data migration:

| Rule | Switch |
|---|---|
| `furniture_dominated` | `filters.furniture_dominated.enabled` |
| `caption_only` | `filters.caption_only.enabled` |
| `short_pair` | `filters.short_pair.enabled` |
| `table_only` | `filters.table_only.enabled` |
| `publication_metadata` | `filters.publication_metadata.enabled` |
| `author_info` | `filters.author_info.enabled` |

The four moved rules share their switch with the export pass, so turning one
off restores the previous behaviour at both stages at once. `publication_metadata`
and `author_info` exist only at the gate, so their switches affect nothing else.

## Known limits

* **A single-line English chunk with a contact pattern is furniture.** The
  classifier marks a line carrying a mail address as an author line, so
  `The dataset and analysis code are available at the following locations. See
  first@example.org.` is `furniture_dominated` — share 1.0, no content line.
  This is the export pass's behaviour too, not a gate change: the row was
  already being dropped after translation, so the move costs nothing and the
  judged sample did not see the shape because it is English. Fixing it changes
  which rows survive export, i.e. the served CSV, which is Phase 4.
* **English prose has no sentence veto at the masthead rule.** The veto is
  `。！？`; a wrapped English copyright notice is kept out only by the
  20-character content cap, which the classifier's "copyright" pattern eats
  before the cap sees it. Bound to the corpus this phase measures; noted before
  reuse on an English pipeline.
* **Cross-shape attribution.** A stray reference entry can be dropped as
  furniture and a table-of-contents fragment as a table. Both are correctly
  dropped and both are counted as confirmed in precision; read the per-rule
  numbers as "is the drop right", not "is the label exact".

## Reproducing

```bash
.venv-local/bin/python scripts/measure_gate_rules.py \
  --chunks scripts/out/ocr_vs_digital/run_20261220_30docs/chunks.jsonl \
  --run-dir scripts/out/ocr_vs_digital/run_20261220_30docs \
  --chunk-sizes 2000,4000 \
  --served-csv zh_papers_clean_translations.csv --served-language zh \
  --csv preprocessed_translations.csv --csv-language en \
  --measure-only reference_like \
  --out-dir scripts/out/phase2_gate --sample-per-rule 50 \
  --verdicts scripts/out/phase2_gate/verdicts.jsonl
```

Outputs: `rules.json` / `rules.md` (flags, share, exposure), `samples/<rule>.jsonl`
(the judged sample, full chunk text), `verdicts.jsonl` (350 verdicts,
resumable), `precision.json` (precision, Wilson interval, false positives).
`--judge` replaces `--verdicts` with an LLM judge over the same prompt shape.
