# Independent review prompt — MT fine-tune candidate corpora

Written 2026-12-25. Paste the block between the rules into a fresh agent that has shell access to
`/mnt/data/projects/quick_pipeline`. It is a read-only review: no edits, no regeneration, no DB
writes, no promote.

The corpora under review are the **new post-fix exports** of `zh_papers`, `zh_books` and `fr_books`.
The 13 defects that triggered the re-ingestion are defined in
`docs/QUALITY_REVIEW_ZH_PAPERS_2026-12-16.md`; what was shipped, measured and rejected against them
is in `docs/ROADMAP_ZH_PAPERS_QUALITY_2026-12-19.md` §7.

---

Independent, adversarial, read-only review.

You are deciding whether three translated corpora are good enough to be the input of a
machine-translation fine-tune (`zh→fa` and `fr→fa`), and exactly which rows must be thrown out
before they are. You are not here to defend the pipeline, the earlier audit, or the numbers in this
prompt. Where the data disagrees with the documentation, the data wins and you say so.

## 0. Red lines

- Read-only. Do not modify, sort, rewrite, re-export or "clean" any input CSV. Do not write to any
  instance database. Do not re-ingest, re-translate, promote or re-download anything.
- Do not edit files outside `artifacts/review/` (your own output directory).
- Every number you report must come from a command you ran in this session, quoted in your report.
  A number you did not measure is reported as "not measured", never copied from this prompt.
- If a sha256 or row count disagrees with §2, stop, report the mismatch, and do not continue.
- Findings only. If you believe a fix is needed, describe it; do not implement it.

## 1. Repo and code

- Repo: `/mnt/data/projects/quick_pipeline`, branch `main`, commit `27bf3ec`.
- The working tree has uncommitted edits, but only to `README.md`, `docs/README.md`,
  `docs/QUALITY_REVIEW_ZH_PAPERS_2026-12-16.md`, `scripts/README.md`, `tests/test_persian_hamza.py`.
  **No file under `scripts/` differs from `27bf3ec`**, so the audit code you run is the committed code.
  Record `git status --porcelain` and `git diff --stat` and state this yourself.
- Python: `.venv-local/bin/python` (already has the audit script's deps).

## 2. Inputs — verify before anything else

| instance | file | rows | cols | sha256 |
|---|---|---:|---:|---|
| zh_papers | `artifacts/corpora/zh_papers/final_translations.csv` | 25,327 | 5 | `f8166289ae301f96ee1f57e3f041fa105dba3264d5b9fcfe7c856ff6edc1552b` |
| zh_papers | `artifacts/corpora/zh_papers/preprocessed_translations.csv` | 24,549 | 7 | `a5caa31d575297c18090559c496bf759abfb41ecf0a1642fde6e75d63e8c16f4` |
| zh_books | `artifacts/corpora/zh_books/final_translations.csv` | 12,465 | 5 | `da4dea44b314e0a8c13e0f6b778feb4da007d0512fd6750ca8c69f70806e08cf` |
| zh_books | `artifacts/corpora/zh_books/preprocessed_translations.csv` | 12,207 | 7 | `7c1203eb7d8b1c618e21ab45c7a2af8e39baf871f10c4cf5d592503d099c5b82` |
| fr_books | `artifacts/corpora/fr_books/final_translations.csv` | 27,448 | 5 | `48a93e6d2ddb0b6b5b3a04833994a96131d059a39f0176a6ac6f5b9dcc37d552` |
| fr_books | `artifacts/corpora/fr_books/preprocessed_translations.csv` | 23,259 | 7 | `b32127a91302901a8fd689ada11c7add83054581bda5ed39fad8ff6f9215debe` |

Row counts are parsed CSV records, not `wc -l`; `en`/`fa` contain embedded newlines.

Schemas: `final` = `id, en, fa, domain, source_sha256`;
`preprocessed` = `id, en, fa, domain, math_parse_status, math_span_count, math_match_status`.
`id` is `<document_id>:<chunk_idx>`. `en` is the source (Chinese for the zh corpora, French for
fr_books), `fa` is the Persian target. Context: `artifacts/corpora/MANIFEST.md`.

Claims to check rather than assume: `final` row count equals the instance's `DONE` chunk count;
`preprocessed` is a strict older subset of `final` (gaps +778 / +258 / +4,189); no duplicate `id`s
anywhere; the `final`-only rows carry no `math_*` metadata.

## 3. What is being judged

The corpora are training data. A healthy pair teaches a correct mapping; a broken pair teaches a
defect that the fine-tune will reproduce at inference. A dropped healthy pair costs volume only.
Report both, but state explicitly which failure the corpus is closer to.

The target language for every corpus is Persian. The source language differs, so a merged corpus is
one direction with two sources — §4.6 asks whether merging is defensible.

## 4. Required checks

### 4.1 Structural hygiene

Per instance, on `final_translations.csv`: sha256, parsed row count, unique `id` count, duplicate
`id`s, empty `en`, empty `fa`, `en == fa`, and the `len(fa)/len(en)` distribution (p10/p50/p90 plus
count below 0.3 and above 3, on rows with `len(en) >= 50`).

Then two leakage candidates, **sampled, not counted**: `fa` rows containing a CJK run (zh corpora),
`fa` rows containing a long Latin run (fr corpus), plus untranslated source spans in general. For
each, print at least 5 examples with ids and say what share of the sample is a real defect. A count
alone is not a finding.

### 4.2 Reproduce the deterministic audit

```
.venv-local/bin/python scripts/audit_translation_quality.py \
  artifacts/corpora/<instance>/final_translations.csv \
  --source-language <zh|fr> \
  --out-dir artifacts/review/2026-12-25/<instance>/audit
```

(`zh` for zh_papers and zh_books, `fr` for fr_books.) Run all three. Compare every issue count with
the §5 baseline. Any issue that rose, any issue at 0 where the baseline was not, and any row count
that differs must be called out with a hypothesis.

Optional LLM judge, only if `http://127.0.0.1:40004/v1` answers a plain `/models` request first:

```
--llm-mode candidates --llm-config local_deepseek --model /models/deep --thinking off
```

If it does not answer, say so and continue deterministically. Never wait on it.

### 4.3 Detector precision — this decides what may become a drop rule

The 17 detectors check corpus hygiene. `docs/QUALITY_REVIEW_ZH_PAPERS_2026-12-16.md` §7 records how
often each was wrong when it was last checked; reproduce that for the current files.

For every issue with non-zero rows: draw 5 flagged rows with a fixed seed, judge each as a true
defect or a detector false positive, and report the estimated precision with 2 evidence ids. An
issue whose precision you cannot defend is `reporting-only`, no matter how large its count. Note the
sample size is small — present precision as a rough range, not a point estimate with false confidence.

### 4.4 Faithfulness — the axis no detector covers

This is the check that matters most for fine-tuning, and nothing in the pipeline tests it. Per
instance, sample 40 rows (fixed seed, ideally stratified by length tercile) and judge each pair:

- meaning preserved / partial / lost
- omission (target drops content), addition (target invents content), hallucination
- number, unit, formula or name corrupted
- degenerate repetition or loop
- untranslated source span left in `fa`
- Persian orthography: hamza seat, ZWNJ, Arabic `ي`/`ك` instead of Persian `ی`/`ک`

Report the defect rate per instance, the dominant class, and 3 concrete ids per class. This number,
not the detector counts, is the honest quality figure of the corpus. Say how it was sampled and how
much uncertainty 40 rows carries.

### 4.5 Drop rules

Propose the minimal deterministic rule set that removes what you found. For each rule: id, exact
predicate (code-expressible, no LLM at apply time), rows dropped per instance, overlap with the other
rules, and 2 examples. Then compute, per instance, rows retained and an estimated residual defect
rate = (share of retained rows still flagged) × (precision you measured). If you want an LLM-based
rule, it must be costed and marked as not-library-ready.

Say plainly which rules you would ship, which you would not, and what volume they cost. Dropping is
acceptable; an unjustified rule that removes thousands of healthy rows is a defect in the review.

### 4.6 Merge decision

All three corpora target Persian. Answer: train on one merged set, or keep sources separate?
Evidence: domain overlap, length and register differences, quality difference between instances,
duplicate `en` across instances, duplicate `(en, fa)`. Also check whether `zh_papers` and `zh_books`
overlap in documents or `source_sha256`.

## 5. Baselines to compare against (measured 2026-12-25 18:55, same script, same files)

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
| wrong_source_language | 1,122 | 47 | 0 (not run) |
| persian_hamza_omission | 2 | 0 | 0 |
| furniture_dominated | 56 | 2 | 235 |
| caption_only | 0 | 0 | 0 |
| short_pair | 0 | 0 | 0 |
| table_only | 0 | 0 | 0 |

Counts overlap; one row can carry many flags, so "clean rows" is much smaller than rows minus any
single count.

One artifact to read correctly: `detect_wrong_source_language` returns early unless
`--source-language zh`, so `wrong_source_language = 0` on fr_books is **not evidence the French
corpus is clean** — that check never ran on it. Treat the fr source-language risk as unmeasured and
propose how to measure it (§4.4 sampling, or a script-level check you specify).

The pre-fix zh_papers audit, for direction only — measured on a **different row set** (24,044 rows):
`ocr 792, truncated 14,412, intra-word 9,424, header 8,681, pub-metadata 4,690, author 1,396,
references 73, broken-table 1,287, caption 3,117, too-short 277, too-long 4,111, wrong-language 556,
hamza 0`. Deltas are not attributable to the fixes because the rows changed; say so if you use it.

## 6. Deliverables

Write to `artifacts/review/2026-12-25/`, one `SUMMARY.md` plus `per_instance/<instance>.md`.
Nothing in `artifacts/corpora/` may be modified.

1. **Verification block** — sha256, row counts, `git status`, and whether §2's claims held.
2. **Issue table** — `[instance, issue, rows, share, precision estimate, verdict: drop-rule |
   reporting-only | fixed, evidence ids, reproducible from code?]`. "Reproducible from code?" means:
   does the shipped code contain the rule the documentation claims for that issue.
3. **Faithfulness table** — `[instance, sampled, defects, rate, dominant class, examples]`.
4. **Rule table** — `[rule id, predicate, drops per instance, overlap, retained after rules]`, plus
   the residual-defect estimate and its assumptions.
5. **Verdict** — per instance: keep / keep-with-rules / drop, retained row count, and an explicit
   answer to "ready to be an MT fine-tune input — yes / no / conditionally", with the single thing
   most likely to poison the corpus, and what you would do about it next.
6. **Doubts** — anything you could not verify, and what it would take.

## 7. Out of scope

- `fr_papers`: its round is still running (177,393 of 200,217 at 2026-12-25 18:46). Nothing about it
  is in scope, and the `*.backfill.csv` files on the host are not a finished corpus.
- `zh_books` 16,580 rejected / 1,364 `FAILED`, `fr_books` 15,547 rejected / 220 `FAILED`: never
  exported, so not reviewable here. Mention them only as known missing volume.
- Pipeline internals, ingestion changes, prompt or model choice, cost.
- Do not re-derive this prompt's numbers and present them as your own measurements without running
  the commands; do not treat any number here as confirmed until you have.

## 8. Escalate early

Stop and report instead of improvising if: a sha256 mismatches, a row count differs, `scripts/`
shows uncommitted changes, the audit script crashes or changes its issue set, or the corpus looks
truncated (row count far below §2).
