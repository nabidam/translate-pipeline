# Independent review results — MT fine-tune candidate corpora (2026-12-25)

Outcome of the review run against the prompt in
[`REVIEW_PROMPT_MT_CORPUS_2026-12-25.md`](REVIEW_PROMPT_MT_CORPUS_2026-12-25.md).
Reviewer was an independent read-only agent; raw deliverables are under `artifacts/review/2026-12-25/`
(`SUMMARY.md`, `per_instance/*.md`, per-instance `audit/`) and are git-ignored as review output.

Inputs: `zh_papers` 25,327 · `zh_books` 12,465 · `fr_books` 27,448 final rows, pulled and sha-verified
on 2026-12-25 (`artifacts/corpora/MANIFEST.md`). `fr_papers` excluded — its round was still running.

## 1. Verdict

**Conditionally ready.** All three corpora are usable as fine-tune input, none as exported. Each needs
a deterministic filter pass first; no corpus needs re-translation or re-ingestion.

| instance | verdict | retained after rules | ready? | residual defect on retained (sampled) |
|---|---|---:|---|---|
| zh_papers | keep-with-rules (`canonicalize_row` + R1–R4) | 22,215 (87.7%) | conditionally | 11.4% (8.6% excluding one `ێ`) |
| zh_books | keep-with-rules (`canonicalize_row` + R1–R4) | 11,649 (93.5%) | conditionally | 10.3% (7.7% after `ي` folding) |
| fr_books | keep-with-rules (`canonicalize_row` + R1–R3) | 23,390 (85.2%) | conditionally | 8.3% |

~57,254 retained rows total across the two directions (`zh→fa` 33,864, `fr→fa` 23,390).

## 2. What the review confirmed

- All 6 sha256s and parsed row counts match the intake manifest.
- `main` @ `27bf3ec`; no Python file under `scripts/` differs from the commit, so the audit code run is
  the committed code.
- All 51 deterministic audit counts (17 issues × 3 corpora) and the three clean-row counts
  (4,554 / 3,672 / 7,270) reproduce the baseline to the exact integer. No regression, no drift.
- 0 duplicate `id`s, 0 empty `en`, 0 empty `fa`.
- 0 shared `en`, 0 shared `(en, fa)`, 0 shared 15-char first lines across the three corpora.
- The hamza fix held: 1 required-form hit left in zh_papers, 0 in the other two.

## 3. Correction the review forced — `final` is raw, `preprocessed` is filtered

The intake manifest claimed `preprocessed_translations.csv` was an older snapshot and that the
final-only rows were later translations. **That was wrong, and the review refuted it.** Corrected in
the manifest, and re-verified independently here:

- Every shared `preprocessed` row equals `preprocess_translations.canonicalize_row(final_row, cfg)`,
  i.e. `preprocessed` is the normalized/filtered export and `final` is un-normalized.
- The `final`-only rows are **not** later translations; they are overwhelmingly rows the preprocess
  filters reject. Independent re-run (first-matching-filter, no dedup pass):
  zh_papers 731/778 rejected (`reject_language` 722) · zh_books 243/258 (`reject_language` 223) ·
  fr_books 3,710/4,189 (`reject_language` 3,103, `reject_foreign_language` 479).
  The reviewer's full pipeline including dedup gives 778/778, 256/258 and 4,189/4,189; the remaining
  zh_books pair (`34:47`, `40:24`) is a genuine export-window residue.
- Consequence: `final_translations.csv` is the unfiltered DB export and must never be trained on
  directly. Every count in the deterministic audit was measured on raw `final`, which is why it looked
  catastrophic (82% of zh_papers flagged) — thousands of those rows are already removed by preprocess.
- Provenance claim that did hold: `final` row count equals each instance's `DONE` chunk count
  (25,327 / 12,465 / 27,448), re-queried on the host. The reviewer could not reach the DBs; this
  closes its first open doubt.
- Also true and previously unstated: `source_sha256` is empty `""` on all 65,240 `final` rows, so
  cross-instance dedup cannot be done by PDF hash from these files.

## 3b. Why the served file still holds rows that R1–R4 remove

Measured on the three exports, splitting every rule's drops by whether the row is still present in
`preprocessed_translations.csv`:

| rule | zh_papers drops / survivors | zh_books | fr_books |
|---|---|---|---|
| R1 exact duplicate pair | 92 / **80** | 140 / **24** | 1,289 / **1** |
| R2 low Persian ratio | 635 / **0** | 92 / **0** | 3,112 / **0** |
| R3 furniture dominated | 56 / **6** | 2 / 0 | 235 / 0 |
| R4 short residual Han | 3,000 / **2,361** | 737 / **649** | 0 / 0 |

Three separate causes, no single bug:

1. **The served file is filtered one batch at a time, not one corpus at a time.**
   `translation_postprocess.TranslationPostprocessor.process()` writes the raw row, then calls
   `preprocess_module.preprocess()` on **just the new batch** and appends what survives
   ([translation_postprocess.py:76](/mnt/data/projects/quick_pipeline/translation_postprocess.py:76)).
   Two corpus-level checks therefore only ever see one cycle: the exact-pair `seen` set
   (`dedup_reason`) and the repeated-line index (`build_repetition_index`,
   [preprocess_translations.py:2375](/mnt/data/projects/quick_pipeline/preprocess_translations.py:2375)).
   A header repeated once per cycle never reaches the repetition threshold, and a pair duplicated
   across two cycles never collides. That is all of R1 (105 pairs) and R3 (6 rows).
2. **It is append-only and deduplicated by `id`.**
   `_append_rows` refuses a row whose `id` is already in the file
   ([translation_postprocess.py:110](/mnt/data/projects/quick_pipeline/translation_postprocess.py:110)) and nothing ever re-examines a written row. A row exported before a filter or threshold change stays forever, which is why the file is not reproducible from the current config.
3. **The residual-Han gate has a threshold, not a bug.** `reject_language` rejects a Han run only
   when it exceeds `max_target_han_span` (12), plus a source-attested accumulation rule
   ([preprocess_translations.py:2154](/mnt/data/projects/quick_pipeline/preprocess_translations.py:2154)).
   Everything shorter passes by design. Measured: of 3,302 `preprocessed` zh_papers rows that contain
   Han in `fa`, the shipped gate rejects **0**. With `max_target_han_span` lowered to 2 it rejects
   1,357 (41.1%), and for zh_books 452 of 1,337 (33.8%). The name exemption
   (`max_target_han_name_chars`, 6) accounts for only 80 and 3 rows respectively — the threshold is
   the binding constraint, not the exemption.

R2 is a special case and worth stating plainly: `reject_language` already implements exactly that
predicate (Persian ratio < 0.25, < 0.20 for short pairs), so **0** of its drops survive. It cleans the
raw export, it is not evidence that the served file is dirty.

The honest summary: `preprocessed_translations.csv` is "filtered per cycle", not "filtered as a
corpus". It is not a defective file, it is a file whose filters never had the corpus in view.

## 4. Faithfulness (the axis no detector covers)

40 stratified rows per instance, seed 20261225, deterministic judgement only — the LLM judge endpoint
`http://127.0.0.1:40004/v1/models` returned `401 Unauthorized`, so no judge ran anywhere in this review.

| instance | defects | rate (95% Wilson) | dominant class |
|---|---:|---|---|
| zh_papers | 9/40 | 22.5% (12.3–37.5%) | untranslated Chinese/foreign word leaked into `fa` (6/40) |
| zh_books | 5/40 | 12.5% (5.5–26.1%) | untranslated Chinese term or OCR-garbled diagram CJK (3/40) |
| fr_books | 3/40 | 7.5% (2.6–19.9%) | lexical/technical mistranslation, English word leak |

zh_papers is the weak corpus, and its weakness is one specific mechanism: **short unquoted Han runs in
`fa`**. `filters.language_validation.max_target_han_span` is 12, so 2–11 character leaks pass. Measured
on `preprocessed`: 2,969 zh_papers rows and 942 zh_books rows still carry a 2–11 Han run in `fa`
(crude count, includes legitimate quoted glosses; R4 removes 2,972 / 670 of the `final` rows after
stripping quotes, math and URLs). fr_books has none (5 rows).

## 5. Rules worth shipping

Applied after `canonicalize_row(row, cfg)`. All deterministic, no LLM at apply time.

| id | predicate | drops zh_papers / zh_books / fr_books |
|---|---|---|
| R1_dup_exact | `(en, fa)` pair already seen | 92 / 140 / 1,289 |
| R2_low_persian | Persian-script char ratio < 0.20 (short pairs) else < 0.25 | 73 / 16 / 3,112 |
| R3_furniture_dom | `reject_furniture_dominated` (`max_content_line_chars: 0`) | 56 / 2 / 235 |
| R4_residual_han | `zh` only: existing ≥12-Han rule **or** ≥2 contiguous Han in `fa` after stripping math spans, URLs and quoted/parenthesised glosses | 2,972 / 670 / 0 |
| union | | 3,112 / 816 / 4,058 |

Explicitly **not** shipped, with reason:

- The 12 broad audit detectors (`truncated_sentence`, `intra_word_linebreak`, `running_header_footer`,
  `figure_table_caption`, `broken_table`, `too_long_multi_topic`, `wrong_source_language`,
  `ocr_corruption`, `too_short`, `author_info`, `publication_metadata`, `reference_list`): shipping
  them would discard 69–81% of healthy rows. Their measured precision at n=5 is mostly 0/5–3/5, and
  several are layout traits, not defects.
- `reject_repetition`, `short_low_alpha_ratio`, `markup_like`: sampled hits were valid statistical
  prose, C++/HTML code and a unit calculation; 0/120 faithfulness samples showed a repetition loop.
- Any LLM drop rule: ~57k judge calls, uncalibrated, not library-ready.

## 6. Merge decision

Do not pool the three corpora unlabelled. Train `zh→fa` and `fr→fa` separately, or tag source and
domain. Evidence: 0 document/pair overlap, expansion ratio p50 3.12 / 2.80 (zh) vs 0.84 (fr), different
domain and register mix, and zh_papers' defect rate is 3× fr_books' — pooling without R4 would spread
its Chinese-copy bias into the French batches.

## 7. Instrument defects the review found in our own tooling

Worth fixing separately, they inflate the audit and would mislead the next measurement:

- `SYMBOL_RUN_RE` flags markdown headings (`####`) and ellipses (`..., `) as `ocr_corruption`.
- `PUBLICATION_LINE_RE` matches "accepted" inside "point accepted mutation" (zh_books `47:112`).
- `NUMBERED_HEADING_RE` reads decimal measurements (`0.00128 m`) as section headings (fr_books `22:374`).
- `BIO_ROLE_RE` fires on prose about doctorates/teaching (`教授`, zh_papers `963:15`).
- `detect_wrong_source_language` returns early unless `--source-language zh`; for fr it reports 0 by
  construction. The review worked around it with `preprocess_translations.reject_foreign_language` over
  all 27,448 rows: 0 flagged, so the French sources are genuinely French.

## 8. Next actions, in order

1. **The corpus builder exists: [`scripts/build_mt_corpus.py`](/mnt/data/projects/quick_pipeline/scripts/build_mt_corpus.py).**
   It rebuilds the training set from the raw `final_translations.csv` in one whole-corpus pass, which
   fixes causes 1 and 2 of §3b by construction (the dedup set and the repetition index now see every
   row), and then applies the short-Han rule the pipeline does not have. It writes `train.csv`,
   `drops.csv` and `report.json`, never modifies its input, and has 8 tests in
   `tests/test_build_mt_corpus.py`. Run:

   ```
   .venv-local/bin/python scripts/build_mt_corpus.py \
     artifacts/corpora/<instance>/final_translations.csv \
     --lang <zh|fr> --out-dir artifacts/corpora/mt/<instance>
   ```

   Measured on the 2026-12-25 exports with `--han-min 2`:

   | instance | input | after shipped filters | after short-Han rule | retained |
   |---|---:|---:|---:|---:|
   | zh_papers | 25,327 | 24,465 | 22,092 | 87.23% |
   | zh_books | 12,465 | 12,185 | 11,636 | 93.35% |
   | fr_books | 27,448 | 23,258 | 23,258 | 84.73% |

   57,000 rows total, and every zh_papers faithfulness evidence id plus `23:298` in zh_books lands in
   `drops.csv` with the offending Han run recorded.

   Retention is 13–132 rows lower than the reviewer's R1–R4 figures because the builder runs the
   **full shipped filter set**, not the reviewer's minimal three or four rules. `--skip-filter` covers
   that gap: on fr_books, `--skip-filter artifacts --skip-filter short_text` recovers 104 rows (23,362
   instead of 23,258), which makes the reviewer's objection about C++/HTML blocks and a unit
   calculation actionable without editing the shared config.

   `--han-min` is a knob, not a constant: ≥2 removes 2,373 zh_papers rows, ≥3 removes 840, ≥4 removes
   540, ≥6 removes 96. 2 is the value the reviewer validated as 10/10 genuine; 3 is the conservative
   choice that still kills `控制系统`-class leaks while keeping short quoted names.
2. **Fix the root cause too**: lower `max_target_han_span` (12 → ~2–3), and teach the source-attested
   exemption that an untranslated common word is also "present in the source". That is a code change
   to `preprocess_translations.py` and needs the usual protocol: one attributable change, measured on
   the instance's own corpus, regenerate rather than copy. The builder is the data-side stopgap until
   then.
3. **Fix cause 1 at the source as well**: have the incremental postprocessor carry its dedup set and
   repetition index across batches, or regenerate the served file periodically. Otherwise every future
   ingest reintroduces cross-cycle duplicates and per-batch furniture misses.
4. **Normalize, don't drop**: `ي`/`ك`/`ة` folding and broken `می `/`نمی ` ZWNJ (27 / 1 / 2 rows) are
   lossless repairs — `canonicalize_row` already does this.
5. **Fix the four detector bugs** in §7 before the next audit, or the next comparison is against noisy
   instrument readings.
6. **fr_papers** when its round closes: same intake, same review, then the same builder command.
7. Not in scope and unchanged: 220 fr_books `FAILED` chunks, 1,364 zh_books `FAILED`, rejected volume.

## 9. Confidence

The verdicts rest on n=5 detector samples and n=40 faithfulness samples per instance; faithfulness
carries ±10–14 percentage points at 95%, detector precision much more. Deterministic counts are exact
and reproducible. No LLM judgement was used anywhere, so "mistranslation" classes are human-agent
assessment, not measured model error. The one thing that would sharpen this most is a working judge
endpoint — it was unauthorized for the entire review.

## 10. fr_papers — added 2026-12-26, NOT independently reviewed

The fourth corpus joined after its round closed. Read this section as **intake plus build**, not as a
review: no adversarial pass was run on it, no faithfulness sample exists, and none of the §4 rates
apply to it.

**Provenance.** Re-ingested with restarted document ids, so the round wrote to staging files
(`*.backfill.csv`); the instance config still points at the staging name and **no promote has
happened** — the published `final_translations.csv` on the host is the old 2026-12-19 corpus. The copy
in `artifacts/corpora/fr_papers/` is that staging pair, renamed and sha-verified:

| file | rows | sha256 |
|---|---:|---|
| final | 196,990 | `c26fae54b20ed7b41107ebeae79bb07e134033c6d24401eb988058aedc124286` |
| preprocessed | 173,782 | `36b1fef592204dad16523a7f0bf27acc89707086866f4540d84b56675d4e198a` |

**The round did not end cleanly.** `DONE` 196,994 · `FAILED` 3,091 at attempts=4 · **130 approved
chunks never translated** + 2 `SUBMITTING`. The process was gone by 13:30 and still gone at 13:53;
its last log line is an `api_retry` timeout followed by the multiprocessing `leaked semaphore objects`
shutdown warning. So the export is 130 rows short of its approved set and misses 1.5% of it entirely.
Neither is a defect in the file, both are unfinished work. (Whether that exit was a crash or a
deliberate stop is not established from the log alone; the published `final_translations.csv` and
`preprocessed_translations.csv` on the host are still the **2026-12-19 / 2026-12-20** pair, so no
promote happened either way.)

**Failure profile**: of the 3,091 failures, `provider_output_invalid` 2,918 · `api_error` 170 ·
`target_tex_invented` 2 · `placeholder_missing` 1 · **`placeholder_reordered` 0**. fr_papers ran with
`allow_inline_reorder` off, and 197k chunks produced not one reorder reject. T4's recovery was real
where it was measured (fr_books, 30/30 recovered) but it **does not generalise** to fr_papers; the flag
would have bought nothing here and stays off.

The `provider_output_invalid` label needs qualifying, per the parallel diagnosis in
[`artifacts/fr_papers_tail_failures_2026-12-26.md`](../artifacts/fr_papers_tail_failures_2026-12-26.md):
`translate_normal_request` maps a literal `__TRANSLATION_FAILED__` sentinel to that reason
(`normal_translator.py:267`), and replaying six stored batch bodies through the live gateway returned
the sentinel for five and a real 1,099-character translation for the sixth. The sampled sources are
OCR/formula debris, so the model was declining junk and the pipeline recorded it as invalid provider
output. That makes these 3,091 chunks **junk-source declinations, not translation defects** — they
would mostly have been removed by the filters anyway, which is why the built corpus loses nothing by
excluding them.

**Build** (`scripts/build_mt_corpus.py --lang fr`, same command as §8):

| stage | rows |
|---|---:|
| input | 196,990 |
| shipped filters | 171,508 (−25,482) |
| short-Han rule | not applicable (fr) |
| **train** | **171,508 (87.06%)** |

Rejection mix: `low_persian_script_signal` 15,202 · `furniture_dominated` 5,178 ·
`duplicate_exact_pair` **4,091** · `duplicate_normalized_pair` 312 · `ngram_repetition` 173.

The 4,091 exact duplicate pairs are the cross-cycle duplicates the roadmap §7c flagged for fr_papers,
and the whole-corpus pass is what removed them — the incremental served file could not, for the reason
in §3b. That is the single strongest justification for rebuilding rather than promoting the staging
file as-is.

Built corpus: 171,508 rows, 11 domains (Earth and Environmental Sciences 43,069 · Mathematics 36,422 ·
Computer Science 30,119 · Life Sciences 19,705 · Physics 17,186 · Chemical Sciences 14,442 · Mechanical
Engineering 6,536 · Interdisciplinary 1,830 · Materials Science 1,507 · Electrical 549 · Energy 143).
`en == fa` down to 1 row, length ratio p50 0.82 — consistent with fr_books' 0.84, so the French source
and Persian target proportions behave the same across the two fr corpora.

**What is missing before this is as trustworthy as the other three:** an independent review of the
same kind (§2–§6), especially the faithfulness sample — `low_persian_script_signal` rejecting 7.7% of
rows is high enough that either fr_papers carries unusually much formulas/code, or the threshold is
wrong for it, and only a sample can tell which.
