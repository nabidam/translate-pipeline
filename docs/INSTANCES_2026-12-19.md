# Instances: live inventory and Phase-4 state

**Snapshot:** 2026-12-20 11:29 UTC, read-only over SSH on `hrms-wsl`
(`DESKTOP-8GG6M06`). Produced by `scripts/rollout_instance.py inventory`;
regenerate rather than editing the table.

The roadmap asked for this inventory in Phase 0
([`ROADMAP_ZH_PAPERS_QUALITY_2026-12-19.md`](ROADMAP_ZH_PAPERS_QUALITY_2026-12-19.md)
§2.5) so the rollout could see, per instance, which config is a copy and which
corpus a change would touch. The Phase-4 report is
[`ROLLOUT_ZH_PAPERS_2026-12-20.md`](ROLLOUT_ZH_PAPERS_2026-12-20.md).

## 1. Inventory

| instance | src→tgt | DB | normalize | OCR | served rows | source chars | served sha | docs/chunks | newest backup |
|---|---|---|---|---|---:|---:|---|---|---|
| `books_pipeline` | en→fa | `books_pipeline_db` | off | off | 231,224 | 594,776,955 | `285c87e5e0a7` | 566 / 1,989,012 | — |
| `fr_papers_pipeline` | fr→fa | `fr_papers_db` | **on** | off | 157,539 | 223,838,934 | `79fee5f1a976` | 7,327 / 279,322 | `2026-12-20T093020Z_pre_phase4_c1` |
| `quick_pipeline` | en→fa | `quick_pipeline_db` | off | off | 117,312 | 111,489,244 | `4faaef5136a3` | 562 / 182,674 | — |
| `ru_books_pipeline` | ru→fa | `ru_books_db` | off | on (thin_text) | 27,337 | 53,677,664 | `5df820c8716a` | 149 / 516,566 | — |
| `ru_papers_pipeline` | ru→fa | `ru_papers_db` | off | off | 149,631 | 163,352,035 | `393755162825` | 66,142 / 4,873,145 | — |
| `stds_pipeline` | en→fa | `stds_pipeline_db` | off | off | 266,864 | 232,561,493 | `33933baba27e` | 857 / 464,421 | — |
| `zh_books_pipeline` | zh→fa | `zh_books_db` | **on** | on (thin_text) | 11,505 | 5,809,350 | `12b63efa11ff` | 39 / 29,209 | `2026-12-20T102158Z_pre_phase4_c1` |
| `zh_papers_canary_pipeline` | zh→fa | `zh_papers_canary_db` | on | off | — | — | — | 10 / 451 | — |
| `zh_papers_pipeline` | zh→fa | `zh_papers_db` | **on** | off | 24,012 | 16,629,891 | `9c4eefc102b7` | 2,841 / 54,369* | `2026-12-20T110610Z_pre_backfill` |

\* `zh_papers_pipeline` was mid-backfill at snapshot time: documents had been
re-ingested (2,841 rows, 408 quarantined) and the chunk table had been rebuilt
to 54,369 rows. The pre-backfill numbers were 2,841 documents and 64,035 chunks.

Rows and characters are counted with Python's csv module, not `wc -l`: every
`en`/`fa` field can contain newlines. `sha` is the first twelve hex digits of
the served file's SHA-256.

## 2. What the inventory changes for a rollout

1. **A copied config does not follow the repo.** Six instances carry their own
   `preprocess_translations.yaml`; a repo-only change is a no-op on them until
   the file is copied or the instance is redeployed. `deploy.sh` overwrites
   `preprocess_translations.yaml` and protects only `config.yaml`.
2. **`ru_books_pipeline` and `zh_books_pipeline` already run OCR** in
   `thin_text` mode. The Phase-3 schema adds `mode`, but adding the key changes
   no behavior: the default is `thin_text` (fail-closed on OCR error), which is
   what those instances had implicitly.
3. **Three corpora matter to Phase 4.** `fr_papers_pipeline`,
   `zh_papers_pipeline` and `zh_books_pipeline` were rolled out. The other six
   keep their old code and their served files: their language has no judged
   sample for the new masthead/author predicates yet, so applying the same
   filter chain there would be unmeasured.
4. **`zh_papers_canary_pipeline` has no served CSV** (it was an ingestion-only
   canary). The C1 canary is therefore a scratch regeneration of the primary
   instance's `final_translations.csv`, diffed before the swap, which is what
   the rollout did on every instance.

## 3. Reproduce

```bash
# on the pod host, from the deployed repo or a copy of the script
.venv/bin/python scripts/rollout_instance.py inventory \
    --instances-root /mnt/g/Translator/projects/abaspour_test \
    --out-dir /tmp/opencode/rollout/inventory \
    --db-container scholarpipe-postgres
```

`--no-sha` skips hashing the largest served files; `--db-container` adds the
document/chunk counts through `docker exec ... psql`. Both are optional, and
nothing in `inventory` writes outside `--out-dir`.

## 4. Snapshot 2026-12-22, after the Phase-4 rounds

Regenerated with the §3 command (`2026-12-22T130230Z`), now **10 instances** —
`fr_books_pipeline` exists since 2026-12-21. §1 stays as the Phase-0 snapshot
the rollout was planned against; this is the state after it.

| instance | src→tgt | DB | normalize | OCR | served rows | source chars | sha | docs/chunks | newest backup |
|---|---|---|---|---|---:|---:|---|---|---|
| `books_pipeline` | en→fa | `books_pipeline_db` | off | off | 231,224 | 594,776,955 | `285c87e5e0a7` | 566/1,989,012 | — |
| `fr_books_pipeline` | fr→fa | `fr_books_db` | on | off | 22,863 | 20,575,731 | `3a6312b867be` | 43/42,666 | `2026-12-22T162344Z_pre_closeout_baseline` |
| `fr_papers_pipeline` | fr→fa | `fr_papers_db` | on | off | 171,510 | 224,403,762 | `c3f28f090d91` | 7,327/347,144 | `2026-12-26T141134Z_pre_closeout_baseline` |
| `quick_pipeline` | en→fa | `quick_pipeline_db` | off | off | 117,312 | 111,489,244 | `4faaef5136a3` | 562/182,674 | — |
| `ru_books_pipeline` | ru→fa | `ru_books_db` | off | on (thin_text) | 27,337 | 53,677,664 | `5df820c8716a` | 149/516,566 | — |
| `ru_papers_pipeline` | ru→fa | `ru_papers_db` | off | off | 149,631 | 163,352,035 | `393755162825` | 66,142/4,873,145 | — |
| `stds_pipeline` | en→fa | `stds_pipeline_db` | off | off | 266,864 | 232,561,493 | `33933baba27e` | 857/464,421 | — |
| `zh_books_pipeline` | zh→fa | `zh_books_db` | on | on (thin_text) | 12,207 | 5,836,235 | `7c1203eb7d8b` | 39/30,409 | `2026-12-22T093536Z_pre_promote` |
| `zh_papers_canary_pipeline` | zh→fa | `zh_papers_canary_db` | on | off | 0 | 0 | — | 10/451 | — |
| `zh_papers_pipeline` | zh→fa | `zh_papers_db` | on | off | 24,549 | 17,087,171 | `a5caa31d5752` | 2,841/54,369 | `2026-12-21T163128Z_pre_gateway_repoint` |

Rows and shas are the served `preprocessed_translations.csv`; §1's counting
notes apply unchanged.

### 4.1 What the rollout changed

| | before (§1) | after |
|---|---|---|
| `zh_papers` served rows / sha | 24,012 / `9c4eefc102b7` | **24,549** / `a5caa31d5752` |
| `zh_books` served rows / sha | 11,505 / `12b63efa11ff` | **12,207** / `7c1203eb7d8b` (promoted 2026-12-22T093536Z) |
| `fr_papers` chunk table | 279,322 | 347,144 (reset + re-ingest) |
| `fr_books` | did not exist | 43 PDFs → 39 active, 42,666 chunks, round 1 closed: 27,033 `DONE` + 189 `FAILED`, served 22,863 rows after the close-out regeneration |
| code | mixed | `fr_papers`, `zh_papers`, `zh_books` on the Phase-4 chain; the other seven untouched |

Two things a reader must not misread:

1. **`fr_papers` was promoted 2026-12-26T145646Z.** Its round wrote to
   `*.backfill.csv` until the audit and was then promoted by whole-file
   regeneration, not by copying the staging file: served
   `preprocessed_translations.csv` went 157,539 → 171,510 rows
   (`79fee5f1a976` → `c3f28f090d91`, `duplicate_pairs=0`) and
   `final_translations.csv` 186,125 → 196,995 rows (`fa7a53dfc400` →
   `7ad9763d3ea8`). The pre-promote served files are in
   `backup/2026-12-26T145646Z_pre_promote/`.
2. **`fr_books` had no backup before its close-out.** Its first round wrote
   straight to the served names on a fresh corpus with no prior file to lose, so
   the rollout rule (back up before a write) had nothing to archive. The
   close-out took the instance's first backup
   (`2026-12-22T162344Z_pre_closeout_baseline`: DB dump, both CSVs, both configs,
   chunk cache, batches) and regenerated the served file in one pass — 23,181 →
   22,863 rows, sha `19db2de3…` → `3a6312b8…` — which removed 311 cross-cycle
   duplicate rows the per-cycle cleaner cannot see. Details:
   [`CLOSEOUT_FR_BOOKS_2026-12-22.md`](CLOSEOUT_FR_BOOKS_2026-12-22.md).

### 4.2 Config warnings are unchanged

The six instances with their own `preprocess_translations.yaml` still lack the
phase-2 blocks (`books`, `quick`, `ru_books`, `ru_papers`, `stds`,
`zh_papers_canary`), so a repo-only change is still a no-op on them — and they
are the same six that have no judged sample for the masthead/author predicates
(roadmap §7b.2).
