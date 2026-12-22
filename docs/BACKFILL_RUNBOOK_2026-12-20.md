# Backfill runbook — C2 over an existing corpus (2026-12-20)

Companion to [`ROLLOUT_ZH_PAPERS_2026-12-20.md`](ROLLOUT_ZH_PAPERS_2026-12-20.md).
The first round (`zh_papers_pipeline`) found three things that are now part of
the procedure: the local gateway's expired instance key, the missing
`reasoning_effort` on that instance, and the append-dedup corpus loss.

Do these steps in order, on one instance at a time, with exactly one daemon
running. Every command below runs from the instance directory on the prod host
(`ssh -p 2257 hrms@hrms-wsl`), with `.venv/bin/python`.

## 0. Preconditions

```bash
# one daemon or none; duplicates double-submit and split the batch window
ps -eo pid,ppid,etime,args | grep 'main.py' | grep -v grep

# nothing paid for in flight: the backfill discards pending work anyway
docker exec scholarpipe-postgres psql -U pguser -d <db> -tAc \
  "select status, count(*) from api_batches group by 1;"

# deploy the current HEAD (protects config.yaml, overwrites
# preprocess_translations.yaml, so diff it first)
git log --oneline -1
```

`deploy.sh --clean --dir <instance>` ships `HEAD`. Diff the instance's
`preprocess_translations.yaml` against the repo's before deploying if the
instance carries local edits; `config.yaml` is protected but the other file is
not.

## 1. Back up

```bash
.venv/bin/python scripts/rollout_instance.py backup --instance . \
    --label backfill --db-container scholarpipe-postgres
```

Writes `backup/<UTC>_pre_backfill/` with both CSVs, both configs, the chunk
cache, the batch files and a `pg_dump`. **This is the only rollback for a
backfill**: the reset is not reversible from the DB alone.

## 2. Stop the daemon

```bash
kill -TERM <pid>        # confirm with ps before continuing
```

A clean stop lets the current cycle commit; a kill mid-cycle leaves rows in
`SUBMITTING`, which the next start returns to `PENDING`
(`Recovered N orphaned SUBMITTING chunk(s) -> PENDING`) but wastes those
translations.

## 3. Reset (archives the served CSVs itself)

```bash
.venv/bin/python scripts/reset_pipeline.py --config config.yaml          # dry run
.venv/bin/python scripts/reset_pipeline.py --config config.yaml --apply
```

The dry run prints documents, chunks, batch files and the two output CSVs it
would archive. `--apply` moves `final_translations.csv` and
`preprocessed_translations.csv` into `backup/<UTC>_pre_reset_outputs/`.

Do not skip the archive. Both files are append-only and idempotent by chunk
`id`; the reset restarts document ids at 1, so a stale served row silently
shadows the new row with the same id and the translation is lost (the chunk is
already `DONE` and never exported again). Measured before the fix:
`received=500 | appended=82`.

## 4. Re-ingest and translate

```bash
setsid nohup .venv/bin/python main.py </dev/null >>logs/service.log 2>&1 &
```

First cycle verifies the whole chain. In `logs/quick_pipeline.log`:

- `Ingested <pdf>: N pages -> M chunk(s)` — re-ingestion is running.
- `Approval progress: ... rejected [N by source-gate, no LLM]` — C3 is gating
  before spending.
- `Postprocess export summary | received=N | appended=N` — **appended must
  roughly equal received**. Any `Append ... dropped N row(s)` warning means the
  CSV was not archived (step 3) or the daemon is still writing to a file the
  instance no longer uses.
- `Normal translation ... failed (AuthenticationError)` — the instance key is
  dead; see §8.

## 5. Measure, once

```bash
docker exec scholarpipe-postgres psql -U pguser -d <db> -tAc \
  "select status, count(*) from chunks group by 1;"
```

Rate on the reference host: 500 chunks per cycle, 8 workers, ≈ 84 chunks/min
alone, ≈ 30 chunks/min per instance with three running in parallel
(`deepseek-4.1-flash`, `reasoning_effort: none`). Per-instance estimates are in
the rollout report.

## 6. Promote the staged CSVs (staging path only)

Rounds 2 and 3 write to `final_translations.backfill.csv` and
`preprocessed_translations.backfill.csv` so the published corpus is not partial
for the length of the round. Once the audit is clean:

```bash
kill -TERM <daemon>                     # never promote under a writing daemon
git log --oneline -1                    # promote exists from 9cddece
.venv/bin/python scripts/rollout_instance.py promote --instance .
```

`promote` refuses when the config still names the served files, when a staging
CSV is missing or empty, or when it carries duplicate ids. It copies the previous
served files into `backup/<UTC>_pre_promote/`, replaces them with `os.replace`,
points the config back at `preprocessed_translations.csv` /
`final_translations.csv`, and writes `<UTC>_promote.json`. Restart the daemon
afterwards.

## 7. Audit when the translation finishes

```bash
.venv/bin/python scripts/audit_translation_quality.py \
    preprocessed_translations.csv --out-dir /tmp/opencode/rollout/<inst>_final \
    --config preprocess_translations.yaml --pipeline-config config.yaml \
    --source-language <src>
```

Compare against the pre-backfill table. Target-side issues (`too_short`,
`persian_hamza_omission`) are only meaningful on a fully translated corpus.

Terminal failures are part of the delta, not a bug to chase. On 2026-12-22
`zh_books` had 563 chunks at `attempts=4`, nearly all `target_tex_invented`
(the model writes TeX the source never had) on the math and physics books, and
the owner accepted the row loss instead of a requeue pass. Report the shortfall
per instance against the pre-backfill row count and leave those rows out.

## 8. Failure modes seen in round 1

| Symptom | Cause | Fix |
|---|---|---|
| `401 Unauthorized` on every request | instance key expired; the gateway also renamed its model alias | replace the key in `.env` (stdin, never in a command line), fix `translate.llm.model` |
| `model_not_found` / `Model <alias> is not configured` | the gateway renamed its alias again (2026-12-21: `deepseek-4.1-flash` → `mdf-14`) | `curl /v1/models` with that instance's key and put the returned id in `translate.llm.model` **and** the OCR judge section |
| every document `ocr_quality_gate_unavailable: judge circuit open` | the judge 404ed on the stale alias, so the circuit breaker quarantined the queue | delete those document rows (`delete from documents where quarantine_reason like 'ocr_quality_gate_unavailable%'`); the ingester re-discovers them and re-runs the gate on the cached OCR text |
| Same, only on some cycles | a second daemon from an older run still alive | `ps`, kill the older one, keep exactly one |
| 114 s and 14k tokens per chunk | `translate.normal.extra_body.reasoning_effort` missing | add `reasoning_effort: none` |
| `appended` far below `received` | served CSV not archived before the reset | stop, archive both CSVs, return `DONE` chunks to `PENDING`, restart |
| Served CSV shrinking | expected while a backfill runs: it is append-driven and starts from zero | see the rollout report's risk 6 |
| One document ingests for tens of minutes at 100% CPU, no LLM sockets, translation frozen at the same time | `furniture_line_kind` ran `FURNITURE_CONTACT_RE` before the length cap; `[\w.+-]+@` backtracks over a million-char OCR line (zh_books 0028, fixed in `ca4c6da`) | deploy `HEAD`, restart one daemon. Diagnose with `py-spy record -- …` on a copy, or compare `awk '{print $14+$15}' /proc/<pid>/task/*/stat` twice: one `ingester` thread taking 100 ticks/s while every other thread takes 0 means a GIL-bound ingest, not a slow model |
| `promote` missing from the instance's CLI (`invalid choice: 'promote'`) | the deployed `scripts/rollout_instance.py` predates `9cddece`; `deploy.sh` does not ship it to already-deployed instances | copy the repo's `scripts/rollout_instance.py` over the instance copy (sha `b52cca79…` at `1ca6f0c`), then run `promote` with the daemon stopped |
| Row counts disagree between `wc -l`, `awk 'END{print NR-1}'` and the promote record | the CSVs quote multi-line fields, so physical lines ≫ rows | compare logical rows: `csv.DictReader` or `csv_stats` in `rollout_instance.py` (zh_books 2026-12-22: 314,174 physical lines = 12,207 rows) |
| A promoted corpus has `id`s that the served file did not have and vice versa | the reset restarts document ids, so ids are not stable across a round | compare document counts and hashes, not id overlap (zh_books: 10,309 new ids, 9,607 retired) |

## 9. Instance specifics

- **`zh_books_pipeline`** — OCR is on in `thin_text` mode with a
  `local_deepseek` quality-gate judge (`:33000`, `mdf-14`,
  `max_tokens: 8192`). The reset cleared `documents`, so every book is
  re-discovered and re-gated from the OCR cache. Round 2 closed on 2026-12-22
  with 37 of 39 books ingested: one document quarantined as
  `foreign_language_document` (`han_ratio=0.088`) and one at OCR-gate clean
  ratio 0.06 against the 0.20 floor, so it is a per-document loss, not a
  corpus-wide gate failure. The round was promoted at `2026-12-22T093536Z`
  (`backup/2026-12-22T093536Z_pre_promote/`); the daemon is idle with no
  approved work left. Confirm `curl -s http://127.0.0.1:50005/health` returns
  200 before starting, or every thin-text document fails closed.
- **`fr_papers_pipeline`** — the largest corpus (279,322 chunks before
  normalization). Its OCR is off; the run is translation-bound. Round 3 runs it
  with staging paths (§6), so the published corpus keeps the audited C1 file
  until the round is promoted. Since the `mdf-14` rename all three instances
  share the `:33000` gateway with a 51-character token; none uses `:40004`.
