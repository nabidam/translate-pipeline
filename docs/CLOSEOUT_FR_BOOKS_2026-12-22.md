# Close-out: `fr_books_pipeline`, round 1 (2026-12-22)

First round of the French books corpus: 43 textbooks from `books/general`
(705 MB), fr→fa, `backend: normal`, model `mdf-14` on the local gateway. The
round is work-exhausted and the served corpus has been regenerated and swapped.
Everything below is measured; commands are in §8.

Companion reports: [`ROLLOUT_ZH_PAPERS_2026-12-20.md`](ROLLOUT_ZH_PAPERS_2026-12-20.md)
(the rollout procedure this follows) and
[`ROADMAP_ZH_PAPERS_QUALITY_2026-12-19.md`](ROADMAP_ZH_PAPERS_QUALITY_2026-12-19.md)
§6 (C1/C2/C3).

## 1. What ran

| | value |
|---|---|
| Corpus | `books/general/`, 43 PDFs, 705 MB |
| Ingest | 39 ACTIVE, **4 QUARANTINED** — 42,666 chunks |
| Approval | 27,222 approved (63.8%), 15,444 source-gate rejects, 0 unevaluated |
| Backend | `normal` (synchronous chat completions), `workers: 8`, `extra_body.reasoning_effort: none` |
| C2 | `source.normalize.enabled: true` — on a fresh corpus, so nothing was invalidated |
| C3 | the six Phase-2 gate rules, `source_gate.enabled: true` |
| OCR | **off** (decision 2026-12-21, before the ingest showed how many books lack a text layer) |

The four quarantines are recoverable and are the only documents missing from the
corpus:

| doc | file | reason |
|---|---|---|
| 6 | `0012_Introduction à la relativité restreinte.pdf` | `no_text_layer` (0 chars over 228 pages) |
| 13 | `0027_Éléments de géologie.pdf` | `no_text_layer` (57 chars over 395 pages) |
| 26 | `0047_Modélisation et simulation à base d_agents.pdf` | `no_text_layer` (0 chars over 350 pages) |
| 17 | `0033_Mécanique des fluides appliquée.pdf` | `foreign_language_document` (lingua=english, conf 1.000) |

Doc 17 is already explained in [`PROD_INSTANCES.md`](PROD_INSTANCES.md) §7: it is
not the book but a 3-page English book review from *J. Fluid Mech.* 413 (2000)
saved under the book's filename, so the quarantine is correct and the PDF needs
re-downloading if the title is wanted.

## 2. Round result

| | count |
|---|---:|
| Approved | 27,222 |
| `DONE` | 27,033 |
| `FAILED` | **189** (0.7%) |
| PENDING approved | 0 |

The daemon (pid 196392, started 2026-12-21 19:19) polls every 600 s and finds no
work; `check_ingestion_health.py` reports "all discovered PDFs on disk are fully
ingested". The 15,444 `PENDING` chunk rows are the source-gate rejects
(`approved = false`), not a backlog.

## 3. The 189 failures are formula fragments, not lost translations

| | value |
|---|---|
| Terminal failures | 189, all at `attempt = 4` (retries exhausted) |
| Distinct chunks that logged a failure | 353 (351 `provider_output_invalid`, 2 `api_error`) — 164 of them recovered |
| Stored `fa_text` on all 189 | `__TRANSLATION_FAILED__` |
| Source length | min 10, p25 19, **median 36**, p75 59, p90 98, max 3,993 chars |
| Share under 120 / 300 chars | 94.2% / 98.4% |

`provider_output_invalid` in `normal_translator.py:250-266` means the model
returned empty content, non-JSON, or the fail marker itself: all 189 stored
rows carry the 22-character `__TRANSLATION_FAILED__` marker, so this is the
model declining to translate, not a parse or truncation bug. Sampled sources are
bare formula fragments (`i=−m | aiek−i + | q`, `i=k | i! | (i −k)!ai−kπi =`),
which the export cleaner drops anyway (§4) — so the 189 cost almost no served
rows, they only make the `DONE` count short of `approved`.

## 4. Export: 27,033 → 22,863, and why 15% is rejected

Whole-file regeneration of `final_translations.csv` (22,863 accepted, 15.43%
rejected). The rejection mix is healthy for a maths-heavy book corpus:

| Reason | Rows | Share of rejects |
|---|---:|---:|
| `low_persian_script_signal` | 3,090 | 74.1% |
| `duplicate_exact_pair` | 685 | 16.4% |
| `furniture_dominated` | 235 | 5.6% |
| `short_low_alpha_ratio` | 68 | 1.6% |
| `markup_like` | 47 | 1.1% |
| `duplicate_normalized_pair` | 16 | 0.4% |
| `digit_dominated` | 10 | 0.2% |
| `duplicate_line_repetition` | 7 | 0.2% |
| `repeated_character_run` | 6 | 0.1% |
| `ngram_repetition` | 2 | <0.1% |
| `too_many_urls` | 2 | <0.1% |
| `math_spans_changed` | 1 | <0.1% |
| `target_too_short_for_source` | 1 | <0.1% |

`low_persian_script_signal` is `< 25%` Persian-script characters in `fa`. Six
sampled rows show what it actually catches — formula, code and label chunks the
model correctly copies instead of translating:

```
EN: p2 + 20p + 100                      FA: p2 + 20p + 100
EN: P(x, y), Q(x, y)                    FA: P(x, y)، Q(x, y)
EN: int multiplication(int x, int y) { … FA: int multiplication(int x, int y) { …
```

So the 15% rejection is not a model problem; it is a book corpus whose pages are
full of equations.

## 5. The finding: the served CSV carried duplicates the cleaner never saw

The daemon postprocesses **one export cycle at a time** (batches of 1–26 rows in
this round). `dedup_reason()`/`mark_seen()` in `preprocess_translations.py` keep
their `seen` sets per `preprocess()` call, so `duplicate_exact_pair` and
`duplicate_normalized_pair` can only see duplicates inside the current cycle.
Duplicates that span cycles stay in the served CSV for good.

Measured on the served file:

| | rows | exact duplicate `(en, fa)` | share |
|---|---:|---:|---:|
| `fr_books` served, before | 23,181 | **311** | 1.34% |
| `fr_books` regenerated | 22,863 | 0 | 0% |
| `zh_papers` served | 24,549 | 79 | 0.32% |
| `zh_books` served | 12,207 | 24 | 0.20% |
| `fr_papers` staging (mid-round) | 42,196 | **905** | 2.14% |

311 of the 319 rows a fresh pass drops are duplicate copies (the other 8 are
doc-context and furniture decisions that need the whole document in one pass).
Examples from the served file: `TABLE DES MATIÈRES → فهرست مطالب` twice,
`1 • Notion de système → ۱ • مفهوم سامانه` twice.

This is C1's job, not a new rule: a whole-file regeneration is the cleaner
applied to the corpus instead of to a batch, and it is deterministic — two runs
produced byte-identical output (`sha 3a6312b8…`).

## 6. What was applied

1. **Backup** `backup/2026-12-22T162344Z_pre_closeout_baseline/` — DB dump
   9,947,700 B, both CSVs, both configs, 39 chunk files, 64 batch files. This is
   the instance's first backup: round 1 wrote straight to the served names on a
   fresh corpus.
2. **Regeneration** — `preprocess_translations.py` over
   `final_translations.csv` with the instance's own config, twice, identical:
   22,863 rows, 51,751,665 B, `sha 3a6312b867be81bf…`.
3. **Swap** at `2026-12-22T163533Z` through
   `rollout_instance.py swap` (which refuses a stale backup and verifies the
   post-swap sha).

| | before | after |
|---|---|---|
| rows | 23,181 | **22,863** (−318) |
| source chars | — | −13,406 |
| sha256 | `19db2de30a21…` | `3a6312b867be…` |
| exact duplicate pairs | 311 | **0** |
| bytes | 51,797,615 | 51,751,665 |

### Audit, before → after

Deterministic 17-detector audit (`scripts/audit_translation_quality.py`,
`--source-language fr`, same config as the instance):

| Issue | served 23,181 | regenerated 22,863 | delta |
|---|---:|---:|---:|
| `ocr_corruption` | 0.0789 | 0.0795 | +0.0006 |
| `truncated_sentence` | 0.3979 | 0.3961 | −0.0017 |
| `intra_word_linebreak` | 0.3166 | 0.3206 | +0.0041 |
| `running_header_footer` | 0.1619 | 0.1638 | +0.0019 |
| `publication_metadata` | 0.0001 | 0.0001 | 0.0000 |
| `author_info` | 0.0000 | 0.0000 | 0.0000 |
| `reference_list` | 0.0000 | 0.0000 | 0.0000 |
| `broken_table` | 0.1192 | 0.1209 | +0.0016 |
| `figure_table_caption` | 0.0843 | 0.0855 | +0.0012 |
| `too_short` | 0.0783 | **0.0716** | −0.0066 |
| `too_long_multi_topic` | 0.0320 | 0.0325 | +0.0004 |
| `wrong_source_language` | 0.0000 | 0.0000 | 0.0000 |
| `persian_hamza_omission` | 0.0000 | 0.0000 | 0.0000 |
| `furniture_dominated`, `caption_only`, `short_pair`, `table_only` | 0.0000 | 0.0000 | 0.0000 |
| **sum** | **1.2693** | **1.2707** | **+0.0014** |
| rows flagged / clean | 16,949 / 6,232 | 16,667 / 6,196 | — |

The ratios move by at most 0.0066 because the corpus lost 318 rows, not because
anything got worse; the absolute flagged count fell (16,949 → 16,667). Duplicates
are not one of the 13 audited dimensions, so this is an orthogonal improvement
and no dimension breaches the 0.02 tolerance.

### Verified after the swap

- `preprocessed_translations.csv`: 22,863 rows, `sha 3a6312b8…`, **0 exact
  duplicate pairs** (2 normalized pairs remain, both legitimate formula text).
- `check_ingestion_health.py`: green, all PDFs ingested, daemon idle.
- The daemon cannot undo it: every chunk is `DONE` and the postprocessor's append
  is idempotent by chunk id, so nothing is re-exported.
- **Rollback**: `cp backup/2026-12-22T162344Z_pre_closeout_baseline/preprocessed_translations.csv .`
  restores the 23,181-row file (`sha 19db2de3…`) exactly; the DB dump is in the
  same directory if the corpus itself must be rebuilt.

## 7. Tooling change from this close-out

`scripts/rollout_instance.py` now makes the gap visible instead of relying on
memory (commit `7f4ec18`):

- `csv_stats(path, pairs=True)` counts exact duplicate `(en, fa)` rows, so the
  number is part of every record the tool writes;
- `dry-run`'s `compare.md` prints duplicates before and after next to the row and
  character deltas;
- `promote` **warns** (does not refuse) when a staged served CSV still carries
  cross-cycle duplicates and points at `dry-run`.

`promote` is deliberately not a refusal: a duplicate pair can be legitimate
content, and the operator decides.

## 8. Reproduce

```bash
# on the pod host, in the instance directory
./.venv/bin/python scripts/rollout_instance.py backup --instance . \
    --label closeout_baseline --db-container scholarpipe-postgres
./.venv/bin/python scripts/rollout_instance.py dry-run --instance . \
    --out-dir /tmp/opencode/rollout/fr_books_closeout      # candidate + compare.md
./.venv/bin/python scripts/rollout_instance.py swap --instance . \
    --candidate /tmp/opencode/rollout/fr_books_closeout/candidate_*.csv \
    --backup backup/<stamp>_pre_closeout_baseline

# audit (deterministic, read-only)
./.venv/bin/python scripts/audit_translation_quality.py preprocessed_translations.csv \
    --config preprocess_translations.yaml --pipeline-config config.yaml \
    --source-language fr --out-dir /tmp/opencode/fr_books_audit
```

Artifacts from this close-out on the pod host:
`/tmp/opencode/fr_books_audit/` (served, pre-swap),
`/tmp/opencode/fr_books_audit_regen/` (regenerated candidate),
`/tmp/opencode/fr_books_regen_a|b/` (the two identical regenerations).

## 9. Open items for this instance

1. **OCR for three books — ran 2026-12-22 21:11→23:01.** Docs 6, 13 and 26 are
   `no_text_layer` over 973 pages combined. `source.ocr` is now on (config shape
   copied from `zh_books_pipeline`: `mode: thin_text`,
   `quality_gate.config: local_deepseek`, `min_clean_ratio: 0.2`,
   `local_deepseek.max_tokens: 8192`), and the three rows were deleted with
   `scripts/reingest_no_text_layer.py --apply` so the ingester re-discovered the
   PDFs and sent them through dots.ocr. Results per book, including the
   `placeholder_reordered` losses and the correct `ocr_quality_gate` quarantine
   of the Boxoft-watermarked geology scan, are in `docs/PROD_INSTANCES.md` §7
   ("OCR round"). The cost was one OCR pass (4,558 s of GPU) plus 8 gate workers
   on the 33000 gateway, which `fr_papers_pipeline` is also saturating.
2. **Doc 17 — rejected, no re-download (decision 2026-12-23).** The file saved as
   `0033_Mécanique des fluides appliquée.pdf` is a 3-page English *book review*
   from J. Fluid Mech. 413 (2000), not the book; the language quarantine is
   correct and the instance stays at 43 documents. The `documentstatus` enum has
   no `REJECTED` value (`ACTIVE`, `COMPLETED`, `QUARANTINED`), so `QUARANTINED` +
   `foreign_language_document` is the terminal state — do not re-ingest it and do
   not chase the title.
3. **No duplicate work left in round 1.** The corpus was 39 books / 22,863 rows
   and every document terminal when this round closed. The OCR round brings it
   to **43 documents**: 41 COMPLETED (0012 and 0047 recovered, 415 chunks
   translated) and 2 quarantined (doc 17 foreign-language, 0027 watermarked
   scan).
4. **Promote-time regeneration is now the rule for fr_papers.** Its staging file
   already carries 905 duplicate pairs (2.14%) at 42,196 rows and grows with
   every cycle, so `dry-run` before `promote` — not `promote` alone — is what
   should produce its served file. The same regeneration would remove 79 rows
   from `zh_papers` and 24 from `zh_books`; **declined 2026-12-23** — both stay
   as served.
