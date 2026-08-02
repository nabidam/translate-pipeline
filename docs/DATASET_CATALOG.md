# Dataset Catalog

Split-safe, dedup-safe aggregation of fine-tuning data from multiple pipeline
instances. Design: `docs/superpowers/specs/2026-08-02-dataset-catalog-design.md`.

## Why splits never move

The train/test assignment is a pure function of the source text:

```
src_key = en_dedup_hash(source_text)        # == Chunk.source_hash
bucket  = sha256(f"{salt}:{src_key}")[:8] % 10000
split   = "test" if bucket < test_bp else "train"
```

Nothing is stored, so nothing can drift. A row that was train last month is
still train this month. There is no "which rows were train last run" list to
keep, because the answer is recomputable from the row itself.

## Creating a catalog

```bash
uv run python -m catalog.ingest \
  --catalog /srv/catalog \
  --init --salt "$(openssl rand -hex 16)" \
  --instance physics=/srv/qp-physics
```

Record the salt. Changing it reshuffles every split.

`--init` only works once: if `manifest.json` already exists at `--catalog`,
it fails with a non-zero exit code and leaves the existing salt, rows, and
ingest history untouched instead of silently regenerating the salt in place.
Running the block above a second time against the same `--catalog` path is a
mistake, not a way to add more data — use "Adding data" below for that.

## Adding data

```bash
uv run python -m catalog.ingest \
  --catalog /srv/catalog \
  --instance physics=/srv/qp-physics \
  --instance biology=/srv/qp-biology
```

Re-running against unchanged inputs is a no-op *as long as you omit
`--ingest-run` or pass a fresh one*: rows already present are counted as
`dup_existing` and skipped. Idempotence comes from that dedup, not from
partition replacement — do NOT pass the same `--ingest-run` id twice on
purpose. Reusing an id that already has a partition on disk or a manifest
entry fails loudly (non-zero exit, no rows touched) instead of silently
deleting that run's previously-written rows.

## Language pairs

Instances default to `en` → `fa`. Declare others explicitly:

```bash
--instance arabic=/srv/qp-ar:en:ar
```

The same source translated into several languages produces distinct rows that
all land on the same side of the split, so training on the en→fa version can
never leak into an en→ar test set.

## Exporting

```bash
uv run python -m catalog.export \
  --catalog /srv/catalog --out ./ft-004 \
  --split train --run-id ft-004 --model-tag base-v1
```

Writes `train.jsonl` and `export_manifest.json`, and records one usage event
per exported row.

`--salt`, if given, is an assertion, not a configuration knob: it is checked
against the catalog's stored salt and export raises `SaltMismatchError` on any
mismatch, because exporting under a different salt would silently reshuffle
every split. There is no flag to force a different salt through — the catalog
was created with one salt (via `catalog.ingest --init --salt`) and every
export uses that same salt for the life of the catalog. Omit `--salt` to use
the stored salt as-is.

## Frozen evaluation set

```bash
uv run python -m catalog.freeze_eval --catalog /srv/catalog --name eval_v1
```

Frozen rows are excluded from every later train and test export, so scores
stay comparable across months. Frozen sets are immutable: supersede `eval_v1`
by creating `eval_v2`.

## Querying

```bash
uv run python -c "
import duckdb
# Use '*=*/*.parquet', not '*/*.parquet': duckdb's '*' also matches
# dot-prefixed names, so the looser pattern can pick up a leftover
# '.tmp-<run>/' staging directory from an interrupted ingest.
rows = '/srv/catalog/rows/*=*/*.parquet'
usage = '/srv/catalog/usage/*=*/*.parquet'
print(duckdb.sql(f'''
  SELECT r.domain, r.tgt_lang, count(*) AS never_used
  FROM read_parquet(\"{rows}\") r
  LEFT JOIN read_parquet(\"{usage}\") u USING (row_key)
  WHERE u.row_key IS NULL
  GROUP BY 1, 2 ORDER BY 3 DESC
'''))
"
```

`seen` is a join against the usage log, not a column. That is what lets you ask
which run consumed a row, not merely whether something did.

## Integrity check

```bash
uv run python -c "
from pathlib import Path
from catalog.store import verify
problems = verify(Path('/srv/catalog'))
print('\n'.join(problems) if problems else 'healthy')
"
```

Besides duplicate `row_key`s, orphan usage events, and manifest/disk
divergence, `verify` also reports leftover `.tmp-` staging directories from
an ingest that crashed after writing rows but before the final
`os.replace`. Readers already ignore these, but they are not cleaned up
automatically unless the exact same `--ingest-run` id is retried, so treat a
report here as a signal to investigate and remove the stale directory by
hand.

## Known limitations

- **Near-duplicate leakage.** Exact duplicates collapse via `src_key`; a clause
  reworded by 5% does not. Chunk-level splitting was chosen deliberately.
  Measure with `scripts/analyze_corpus_duplication.py` before adding
  clustering.
- **Invisible characters.** The shared `normalize_for_hash` does not strip
  ZWSP, BOM, ZWJ, or word-joiner, so two copies of a chunk differing only by a
  stray ZWSP survive as two rows. Conservative: costs redundancy, not split
  stability.
