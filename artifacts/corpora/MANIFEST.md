# Corpus intake — 2026-12-25

Pulled read-only from `hrms@hrms-wsl:2257`, `/mnt/g/Translator/projects/abaspour_test/<instance>_pipeline/`,
into `artifacts/corpora/<instance>/`. Every sha256 was computed on the host before the
copy and recomputed locally after it; all six match.

These files were then reviewed independently; the verdicts, the rules that make them usable and the
one provenance claim below that the review overturned are in
[`docs/REVIEW_RESULTS_MT_CORPUS_2026-12-25.md`](../../docs/REVIEW_RESULTS_MT_CORPUS_2026-12-25.md).
Short version: `final_translations.csv` is the **raw** export, `preprocessed_translations.csv` is the
**filtered** one, and neither is trainable without the R1–R4 filter pass. Nothing here is re-translated.

## Files

| instance | file | rows | cols | bytes | sha256 (verified) | remote mtime |
|---|---|---|---|---|---|---|
| zh_papers | final_translations.csv | 25,327 | 5 | 138M | `f8166289ae301f96ee1f57e3f041fa105dba3264d5b9fcfe7c856ff6edc1552b` | 2026-12-22 05:46 |
| zh_papers | preprocessed_translations.csv | 24,549 | 7 | 134M | `a5caa31d575297c18090559c496bf759abfb41ecf0a1642fde6e75d63e8c16f4` | 2026-12-22 05:46 |
| zh_books | final_translations.csv | 12,465 | 5 | 40M | `da4dea44b314e0a8c13e0f6b778feb4da007d0512fd6750ca8c69f70806e08cf` | 2026-12-22 10:32 |
| zh_books | preprocessed_translations.csv | 12,207 | 7 | 40M | `7c1203eb7d8b1c618e21ab45c7a2af8e39baf871f10c4cf5d592503d099c5b82` | 2026-12-22 10:15 |
| fr_books | final_translations.csv | 27,448 | 5 | 52M | `48a93e6d2ddb0b6b5b3a04833994a96131d059a39f0176a6ac6f5b9dcc37d552` | 2026-12-22 23:18 |
| fr_books | preprocessed_translations.csv | 23,259 | 7 | 52M | `b32127a91302901a8fd689ada11c7add83054581bda5ed39fad8ff6f9215debe` | 2026-12-22 23:01 |
| fr_papers | final_translations.csv | 196,990 | 5 | 548M | `c26fae54b20ed7b41107ebeae79bb07e134033c6d24401eb988058aedc124286` | 2026-12-26 13:12 |
| fr_papers | preprocessed_translations.csv | 173,782 | 7 | 536M | `36b1fef592204dad16523a7f0bf27acc89707086866f4540d84b56675d4e198a` | 2026-12-26 13:12 |

Row counts are CSV records (parsed, `utf-8-sig`), not `wc -l` — `en`/`fa` contain embedded newlines.

Schemas:

- `final_translations.csv`: `id, en, fa, domain, source_sha256`
- `preprocessed_translations.csv`: `id, en, fa, domain, math_parse_status, math_span_count, math_match_status`

`id` is `<document_id>:<chunk_idx>`; `en` is the source (Chinese or French), `fa` the Persian target.

### fr_papers: staging provenance (added 2026-12-26)

fr_papers was re-ingested with restarted document ids, so its round wrote to **staging** files
(`final_translations.backfill.csv`, `preprocessed_translations.backfill.csv`) rather than over the
published 2026-12-19 pair; the instance config `postprocess.export_path` still points at the staging
name. There is no promote yet — the published `final_translations.csv` on the host is the old corpus.
The local copies here are that staging pair, renamed to the plain names for uniformity:

- local `final_translations.csv` = host `final_translations.backfill.csv` (sha above)
- local `preprocessed_translations.csv` = host `preprocessed_translations.backfill.csv` (sha above)

Round state when pulled (2026-12-26 13:30): `DONE` 196,994 · `FAILED` 3,091 at attempts=4 · `PENDING`
147,057 of which 146,927 rejected, i.e. **130 approved chunks still untranslated** plus 2 `SUBMITTING`.
The daemon **exited at 13:28:38** mid-cycle (last log line: an `api_retry` timeout, then the
multiprocessing `leaked semaphore objects` shutdown warning); no `fr_papers_pipeline/main.py` process
was running when checked. The export is therefore frozen at 196,990 rows, which is 130 rows short of
its approved set and excludes the 3,091 exhausted-retry chunks (1.5%). Neither gap is a defect in the
pulled file; both are unfinished work.


## Provenance checks

**Corrected 2026-12-25 after independent review.** The first version of this section said
`preprocessed_translations.csv` was an older snapshot and the `final`-only rows were later
translations. That was wrong: `final` is the **raw, unfiltered** DB export and `preprocessed` is the
**filtered, canonicalized** export.

- `preprocessed_translations.csv` is a strict `id` subset of `final` (0 ids only in preprocessed).
- Every shared `preprocessed` row equals `preprocess_translations.canonicalize_row(final_row, cfg)`.
  `final` carries un-normalized text (no reflow, no Persian folding, no furniture pass).
- The `final`-only rows are **not** later translations, they are rows the preprocess filters reject:
  zh_papers 731/778 (`reject_language` 722) · zh_books 243/258 (`reject_language` 223) ·
  fr_books 3,710/4,189 (`reject_language` 3,103, `reject_foreign_language` 479). With the full
  pipeline including dedup, the reviewer gets 778/778, 256/258 and 4,189/4,189; the last zh_books
  pair (`34:47`, `40:24`) is genuine export-window residue.
- **Therefore `final_translations.csv` must never be trained on directly.** It is the input to the
  filter, not the product. Its `en == fa` math blocks, `residual_han_in_target` leaks and exact
  duplicates are already removed from `preprocessed`.
- `final` row count equals each instance's `DONE` chunk count exactly: zh_papers 25,327 ·
  zh_books 12,465 · fr_books 27,448 (queried on the host, 2026-12-25). No duplicates: 0 repeated `id`s
  in any of the six files.
- `source_sha256` is empty on every `final` row, so cross-instance dedup by PDF hash is not possible
  from these files.
- The `final`-only rows carry no `math_parse_status` / `math_span_count` / `math_match_status`, since
  only the preprocessed schema has those columns.

## Deterministic audit baseline (my run, 2026-12-25 18:55)

```
.venv-local/bin/python scripts/audit_translation_quality.py \
  artifacts/corpora/<instance>/final_translations.csv \
  --source-language <zh|fr> --out-dir artifacts/corpora/audit/<instance>
```

Outputs per instance in `artifacts/corpora/audit/<instance>/` (`quality_audit_summary.json`,
`quality_audit_rows.jsonl`, `quality_audit_report.md`).

| issue | zh_papers | zh_books | fr_books |
|---|---:|---:|---:|
| rows audited | 25,327 | 12,465 | 27,448 |
| clean rows | 4,554 | 3,672 | 7,270 |
| ocr_corruption | 920 | 433 | 2,013 |
| truncated_sentence | 15,171 | 5,447 | 10,576 |
| intra_word_linebreak | 6,544 | 4,305 | 7,921 |
| running_header_footer | 6,471 | 2,713 | 4,055 |
| publication_metadata | 48 | 2 | 3 |
| author_info | 287 | 22 | 0 |
| reference_list | 126 | 23 | 1 |
| broken_table | 1,242 | 890 | 2,835 |
| figure_table_caption | 3,298 | 3,747 | 1,995 |
| too_short | 314 | 397 | 3,746 |
| too_long_multi_topic | 4,417 | 1,125 | 752 |
| wrong_source_language | 1,122 | 47 | 0 (detector is zh-only) |
| persian_hamza_omission | 2 | 0 | 0 |
| furniture_dominated | 56 | 2 | 235 |
| caption_only | 0 | 0 | 0 |
| short_pair | 0 | 0 | 0 |
| table_only | 0 | 0 | 0 |

Issue counts overlap (one row can be flagged many times), which is why the flagged total exceeds any
single count. Old zh_papers baseline for context — `ocr 792, truncated 14,412, intra-word 9,424,
header 8,681, pub-metadata 4,690, author 1,396, references 73, broken-table 1,287, caption 3,117,
too-short 277, too-long 4,111, wrong-language 556, hamza 0` — was measured on a **different row set**
(24,044 rows then vs 25,327 now), so only the direction is comparable, not the deltas.

## Cheap signals, measured — and mostly legitimate

Naive leakage metrics on `final_translations.csv`:

| instance | empty fa | en == fa | fa has CJK run | fa has Latin run | len ratio p10/p50/p90 | ratio <0.3 | ratio >3 |
|---|---:|---:|---:|---:|---|---:|---:|
| zh_papers | 0 | 20 | 3,955 | 3,328 | 2.12 / 3.13 / 3.64 | 5 | 14,855 of 24,914 |
| zh_books | 0 | 10 | 1,433 | 669 | 1.99 / 2.79 / 3.43 | 0 | 4,147 of 11,765 |
| fr_books | 0 | 2,333 | 5 | 340 | 0.75 / 0.84 / 0.98 | 1 | 1 of 20,584 |

Sampled, and the two largest counts are **mixed, not benign** (corrected 2026-12-25):

- fr_books `en == fa` (2,333) is overwhelmingly pure math blocks — `aa′ + bc′ / ab′ + bd′ …`,
  `(i1,...,ir) ∈E …` — correctly left untranslated. 0/10 sampled prose leaks.
- zh_papers `fa` containing CJK (3,955) is **about half real**: 5/10 sampled are untranslated source
  words leaked into Persian prose (`力度`, `各项工作`, `业务`, journal names, a Japanese header), 1/10
  mixed, 4/10 are legitimate quoted glosses in a linguistics paper. zh_books is worse: 9/10 sampled are
  real (untranslated terms, OCR-garbled diagram CJK).

So these are candidate filters to be sampled, never counted as defects. A high `ratio >3` on the
Chinese corpora is normal (Persian is much longer per character than Chinese), not truncation.

The review's consequence for this corpus: `filters.language_validation.max_target_han_span` is 12, so
2–11 character Han leaks pass the filter. On `preprocessed`: 2,969 zh_papers rows and 942 zh_books rows
still carry a 2–11 Han run in `fa` (crude count, includes quoted glosses), against 0 for fr_books. This
is the single defect most likely to poison a `zh→fa` fine-tune. See
[`docs/REVIEW_RESULTS_MT_CORPUS_2026-12-25.md`](../../docs/REVIEW_RESULTS_MT_CORPUS_2026-12-25.md).

One detector is gated by source language: `detect_wrong_source_language` returns early unless the
audit ran with `--source-language zh`. fr_books' `wrong_source_language = 0` is therefore "never
checked", not "clean". The review closed the gap with
`preprocess_translations.reject_foreign_language` over all 27,448 rows: 0 flagged, so the French
sources are genuinely French.

## Not included

- **fr_papers** — its round is still running. At host 2026-12-25 18:46 it was 177,393 of 200,217
  approved chunks DONE (22,824 left, ~0.3–0.5 chunk/s), ETA the morning of 2026-12-26. Partial files
  exist on the host as `preprocessed_translations.backfill.csv` / `final_translations.backfill.csv`
  and are **not** a finished corpus (cross-cycle regeneration rules in the roadmap §7c apply before
  any promote). Re-run this intake when the round closes.
- zh_books and fr_books each still hold rejected and failed chunks (zh_books: 16,580 rejected +
  1,364 `FAILED`; fr_books: 15,547 rejected + 220 `FAILED`). Those never reached the export and are
  not part of any review of these CSVs.

## Training sets built from these exports

`scripts/build_mt_corpus.py` rebuilds a trainable corpus from `final_translations.csv` in one
whole-corpus pass and applies the short-Han rule (see §3b of the review results). Outputs are
git-ignored under `artifacts/corpora/mt/<instance>/` (`train.csv`, `drops.csv`, `report.json`):

| instance | train rows | retained | drops |
|---|---:|---:|---:|
| zh_papers | 22,092 | 87.23% | 2,373 |
| zh_books | 11,636 | 93.35% | 549 |
| fr_books | 23,258 | 84.73% | 0 |
| fr_papers | 171,508 | 87.06% | 0 |
| **total** | **228,494** | — | **2,922** |

Run again with:

```
.venv-local/bin/python scripts/build_mt_corpus.py artifacts/corpora/<instance>/final_translations.csv \
  --lang <zh|fr> --out-dir artifacts/corpora/mt/<instance>
```

## Canonical clean corpora (shipped to the instances)

The builder output is delivered into each instance directory on the host as
`mt_corpus_clean.csv` plus a `mt_corpus_clean.sha256` sidecar. It is a **new** file: it never
overwrites `final_translations.csv`, `preprocessed_translations.csv`, or the `*.backfill.csv` staging
pair, so a promote decision stays separate from corpus delivery.

| instance | instance path | rows | sha256 |
|---|---|---:|---|
| zh_papers | `/mnt/g/Translator/projects/abaspour_test/zh_papers_pipeline/mt_corpus_clean.csv` | 22,092 | `22ba169e1101ffc5bf0c2129a2bf1e37303b36cdd9628e42c0b9de3a98d5af74` |
| zh_books | `/mnt/g/Translator/projects/abaspour_test/zh_books_pipeline/mt_corpus_clean.csv` | 11,636 | `671bdc44c240cbf1e63aed2a5a75dcb40bf06e7e82d86a6875144ffc0208e298` |
| fr_books | `/mnt/g/Translator/projects/abaspour_test/fr_books_pipeline/mt_corpus_clean.csv` | 23,258 | `a88ab745b90d614cd37e8cfa34e77a11daaa13d937275a84ae20fd4caa8ee204` |
| fr_papers | `/mnt/g/Translator/projects/abaspour_test/fr_papers_pipeline/mt_corpus_clean.csv` | 171,508 | `e3cf36eabd3a1a19b2ddd409fc612b2dd5b4421b9a3f6141d9930c62fe3c1df3` |

Schema of every file: `id,en,fa,domain,source_sha256` (the `source_sha256` column is empty, as in the
raw exports). Rows already have the shipped filters and the R1–R3 rules applied corpus-wide; R4
(short residual Han in `fa`) is applied for the two zh corpora and is vacuous for the two fr corpora,
whose drops file is empty.

Each file is the same one available locally under `artifacts/corpora/mt/<instance>/train.csv`, where
`drops.csv` and `report.json` record what was removed and why.
