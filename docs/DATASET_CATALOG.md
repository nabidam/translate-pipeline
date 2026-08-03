# Dataset Catalog

Split-safe, dedup-safe aggregation of fine-tuning data from multiple pipeline
instances. Design: `docs/superpowers/specs/2026-08-02-dataset-catalog-design.md`.

## Why splits never move

The split is a pure function of a stored key, recomputed on every read:

```
split_key = cluster_key or (doc_key if split_level == "document" else src_key)
bucket    = sha256(f"{salt}:{split_key}")[:8] % 10000

bucket < test_bp                    -> test
bucket < test_bp + val_bp           -> validation
otherwise                           -> train
```

Nothing is stored, so nothing can drift. A row that was train last month is
still train this month. There is no "which rows were train last run" list to
keep, because the answer is recomputable from the row itself.

## Split levels

`split_level` is fixed at `init` and recorded in the manifest.

| Level | Keys on | Use when |
|---|---|---|
| `document` (default) | `doc_key` | Chunked documents. Every chunk of one PDF lands on one side, so a test chunk's siblings are never in train. |
| `row` | `src_key` | Corpora of independent sentence pairs, where there are no siblings to leak. |

### Document identity

`doc_key` resolves in this order:

1. `source_sha256` — the PDF's content hash. Stable across pipeline instances,
   so one book is one document however many instances ingested it.
2. `(source_instance, source_doc)` — used when the CSV carries no hash.
   `source_doc` comes from the `{document_id}:{chunk_idx}` id, and
   `document_id` is a per-instance key, so the same book seen by two instances
   counts as two documents here.
3. `src_key` — no document at all. The row becomes its own document, which
   under document-level splitting behaves exactly like row-level. This is the
   normal case for a bare TSV of sentence pairs.

A catalog may freely mix all three. There is no per-source configuration.

To get tier 1, export from the pipeline with a current `export_translations.py`,
which emits `source_sha256`. Older CSVs fall through to tier 2 and still work.

## Creating a catalog

```bash
uv run python -m catalog.ingest \
  --catalog /srv/catalog \
  --init --salt "$(openssl rand -hex 16)" \
  --split-level document --val-bp 0 \
  --instance physics=/srv/qp-physics
```

Record the salt. Changing it reshuffles every split, and there is no
supported way to change it later — it is baked into every row's bucket for
the life of the catalog (see "Changing split settings" below for the
settings that *can* be changed).

`--split-level` (`document`, the default, or `row`) and `--val-bp` are only
meaningful with `--init`: they set the catalog's `split_level` and
validation band once, at creation, and both are recorded in the manifest.
There is no way to pick a `split_level` at ingest time on an *existing*
catalog — that would mean two different rows in the same catalog splitting
under two different rules. To change `split_level`, `test_bp`, or `val_bp`
on a catalog that already exists, use `python -m catalog.migrate` (see
"Changing split settings" below), never `--init` again.

`--init` only works once: if `manifest.json` already exists at `--catalog`,
it fails with a non-zero exit code and leaves the existing salt, rows, and
ingest history untouched instead of silently regenerating the salt in place.
Running the block above a second time against the same `--catalog` path is a
mistake, not a way to add more data — use "Adding data" below for that.

## Changing split settings

`split_level`, `test_bp`, and `val_bp` all determine assignments once the
catalog exists. Not every read asserts all three: `catalog.export` accepts
`--salt` and `--split-level` and checks each against the manifest via
`check_split_settings` (raising `SplitSettingsMismatchError`, or its
`SaltMismatchError` subclass for the salt case) on mismatch, but it has no
`--test-bp`/`--val-bp` flags to assert, and `catalog.freeze_eval` takes no
operator-supplied split settings at all, so it has nothing to assert.
Changing one is its own command, and it never mutates anything on a dry run:

```bash
# dry run — reports how many rows would move, changes nothing
uv run python -m catalog.migrate --catalog /srv/catalog --split-level row

# apply
uv run python -m catalog.migrate --catalog /srv/catalog --split-level row --confirm
```

`--test-bp` and `--val-bp` work the same way and can be combined with
`--split-level` in one call. `salt` is not one of `migrate`'s options —
there is no supported way to change it after `init`; see "Creating a
catalog" above.

Rows that move sides may already have been trained on. Check the usage log
before confirming.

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

Writes `<split>.jsonl` and `export_manifest.json`, and records one usage
event per exported row.

`--split` accepts `train`, `validation`, or `test`. Validation exists only
when the catalog was created (or migrated) with a non-zero `val_bp`;
otherwise the band is empty and the export writes zero rows.

Write each split to its own `--out` directory, or the per-split
`export_manifest.json` of the second export overwrites the first —
`<split>.jsonl` itself is named per split, but the manifest is not.

`--salt` and `--split-level`, if given, are assertions, not configuration
knobs: each is checked against the catalog's stored value
(`check_split_settings`) and export raises `SplitSettingsMismatchError` (the
salt case is also exposed as `SaltMismatchError`, a subclass, for backward
compatibility) on any mismatch, because exporting under a different setting
would silently reshuffle every split. There is no flag to force a different
salt through — the catalog was created with one salt (via `catalog.ingest
--init --salt`) and every export uses that same salt for the life of the
catalog. Omit either flag to use the catalog's stored value as-is.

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
