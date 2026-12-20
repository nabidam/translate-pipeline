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
