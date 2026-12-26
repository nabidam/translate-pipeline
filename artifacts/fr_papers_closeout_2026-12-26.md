# fr_papers — round close-out, 2026-12-26

Instance `/mnt/g/Translator/projects/abaspour_test/fr_papers_pipeline`, fr→fa,
DB `fr_papers_db`, gateway `:33000` alias `mdf-14`.

## 1. Round result

| | value |
|---|---|
| documents / chunks | 7,327 / 347,144 |
| approved | 200,217 |
| `DONE` | 196,999 |
| `FAILED` | 3,218 (**1.61 %** of approved, terminal, no requeue) |
| rejected at preprocess | 146,927 |
| chunks exported to `final_translations.csv` | 196,995 (4 `DONE` skipped as `no_en` — 5864:50, 5915:60, 6808:10, 7003:7) |
| accepted into served `preprocessed_translations.csv` | 171,510 (87.06 % of 196,995 input) |

Round window: started 2026-12-21/22 under staging paths, daemon stopped
2026-12-26T14:11:13Z (pid 625147), promoted 2026-12-26T14:56:46Z.

## 2. Why 3,218 failed

Not the gateway, not auth, not the alias. The last approved documents contain
junk source chunks (OCR debris, e.g. doc 7069 chunk 580 = 21 bytes,
`;K\nL $\n;;(K\nL $+K\nL $`). Replaying the exact request body three times
returned `{"fa":"__TRANSLATION_FAILED__"}`, HTTP 200, `finish=stop`, 0 reasoning
tokens — the model correctly emits the prompt's own refusal key. The pipeline
does not know that key is terminal (`normal_translator.py:255-275` maps
`fa == fail_key` to `provider_output_invalid`), so every such chunk burns four
attempts before it is marked `FAILED`.

Control probes in the same window: 32/32 synthetic 16-way concurrent requests and
the 3,984-char real French chunk all succeeded with `reasoning_effort: none`.

## 3. Promote (regeneration, per roadmap §7c)

The per-cycle cleaner cannot see duplicates that span export cycles, so the
staging `preprocessed_translations.backfill.csv` (173,784 rows) was **not**
promoted as-is. Whole-file regeneration produced the candidate:

```
dry-run --instance . --input final_translations.backfill.csv \
        --out-dir /tmp/opencode/rollout/fr_papers_closeout
```

| file | before (served) | after (promoted) |
|---|---|---|
| `final_translations.csv` | 574,516,786 B, 186,125 rows, `fa7a53dfc400…` | 574,165,914 B, **196,995 rows**, `7ad9763d3ea8…` |
| `preprocessed_translations.csv` | 555,172,460 B, 157,539 rows, `79fee5f1a976…` | 558,580,230 B, **171,510 rows**, `c3f28f090d91…` |

Candidate vs staging: 2,274 fewer rows = 1,827 cross-cycle duplicate pairs
removed + 511 whole-file rule decisions, plus 64 rows the per-cycle pass had
rejected that the whole-file pass accepts (all 64 present in the raw corpus).
`duplicate_ids=0`, `duplicate_pairs=0` in the promoted file.

Backups:

* `backup/2026-12-26T141134Z_pre_closeout_baseline/` — DB dump 111,604,168 B in
  12.9 s, both served CSVs, both configs, 7,008 chunk files, 408 batch files,
  plus `staging_preprocessed_per_cycle.csv` (561,361,089 B, sha `78bec67a1abe…`)
  kept as the per-cycle output for the record.
* `backup/2026-12-26T145646Z_pre_promote/` — the two served CSVs that the promote
  replaced.

Config diff (only change):

```diff
-    export_path: final_translations.backfill.csv
-    preprocessed_path: preprocessed_translations.backfill.csv
+    export_path: final_translations.csv
+    preprocessed_path: preprocessed_translations.csv
```

Rollback drill `rollback-verify --backup backup/2026-12-26T141134Z_pre_closeout_baseline`:
exact (`79fee5f1a976…` == `79fee5f1a976…`), 157,539 rows, **2.28 s**.

Instance script trap hit again: the deployed `scripts/rollout_instance.py` was the
stale copy with no `promote` subcommand. Copied the repo copy (`504e41d…`) over
it before promoting.

## 4. 13-issue audit, before → after

Served before = the 157,539-row C1 file; after = the promoted 171,510-row file.
Sum of issue rates **1.5450 → 1.2219 (−0.3231)**; clean rows 25,396 (16.1 %) →
40,008 (23.3 %).

| issue | served before | promoted | delta |
|---|---:|---:|---:|
| `running_header_footer` | 0.3427 | 0.1665 | −0.1762 |
| `truncated_sentence` | 0.6041 | 0.5592 | −0.0449 |
| `intra_word_linebreak` | 0.2310 | 0.1923 | −0.0387 |
| `broken_table` | 0.0782 | 0.0614 | −0.0168 |
| `figure_table_caption` | 0.1394 | 0.1236 | −0.0158 |
| `publication_metadata` | 0.0156 | 0.0032 | −0.0124 |
| `author_info` | 0.0126 | 0.0010 | −0.0116 |
| `ocr_corruption` | 0.0582 | 0.0506 | −0.0076 |
| `too_long_multi_topic` | 0.0208 | 0.0160 | −0.0048 |
| `reference_list` | 0.0031 | 0.0021 | −0.0010 |
| `furniture_dominated` | 0.0006 | 0.0002 | −0.0004 |
| `persian_hamza_omission` | 0.0001 | 0.0000 | −0.0001 |
| `wrong_source_language` | 0.0000 | 0.0000 | 0.0000 |
| `caption_only` / `short_pair` / `table_only` | 0.0000 | 0.0000 | 0.0000 |
| `too_short` | 0.0386 | 0.0458 | **+0.0072** |

Only regression is `too_short`, +0.0072, well inside the 0.02 bar.

Evidence: `/tmp/opencode/fr_audit_served_before/`, `/tmp/opencode/fr_audit_staged/`,
`/tmp/opencode/fr_audit_regen/` on the pod host; candidate and compare report in
`/tmp/opencode/rollout/fr_papers_closeout/`. These live on tmpfs — the numbers
above are the record.

## 5. Post-promote state

Daemon restarted as pid 841092 at 14:57Z, config pointing at the served names,
`approved_pending=0`. No further work is queued on this instance; `zh_books`
(875271) and `fr_books` (1742339) untouched throughout.
