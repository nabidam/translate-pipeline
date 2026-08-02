# Dataset Catalog: split-safe, dedup-safe aggregation of continuously-growing MT data

**Date:** 2026-08-02
**Status:** Design approved, not yet implemented

## Problem

Multiple translation pipeline instances run independently and keep producing
rows. Each emits `final_translations.csv` (`id,en,fa,domain`) where `id` is
`{document_id}:{chunk_idx}` and is unique only within an instance, so a row is
identified by `(source_instance, id)`.

Two consequences make fine-tuning splits unsafe:

1. **Split instability.** Data grows between runs. A shuffle-based split over
   the current file assigns rows differently each time, so a row that was in
   train last month can land in test this month. Detecting that requires
   remembering every prior split.
2. **Duplicate rows.** The same source document ingested by two instances
   yields two different `id`s and therefore two rows. Aggregation must mark
   rows already seen.

Additional requirement: per-row metadata must be recorded — when a row was
first added, how it was curated, and which fine-tuning runs consumed it.

## Core principle

Do not split the file. Split the ID space.

Split assignment is a deterministic function of content identity, not of a
shuffle over the current dataset. "What was train in the previous run" then
needs no bookkeeping — it is recomputable at any time from the row itself.

The same principle applies to `seen`: it is an append-only event log, not a
mutable boolean. Mutable state must be kept correct across runs and loses
history; derived state cannot drift.

## Decisions

| Decision | Choice | Rationale |
|---|---|---|
| Split unit | Row / chunk | User requirement. See *Known limitation* below. |
| Dedup key | `src_key` = sha256 of normalized source text | Independent of `document_id`, which is unstable across instances. Catches the same source chunk re-translated by another instance or a re-run. |
| Multilingual identity | `row_key` = hash(`src_key`, `src_lang`, `tgt_lang`); split keyed on `src_key` | Lets en→fa and en→ar coexist as distinct rows while forcing every pair sharing a source onto the same side of the split. |
| Normalizer | Reuse `source_gate.en_dedup_hash` | Already the pipeline's dedup identity and already stored as `Chunk.source_hash`. A second normalizer would be a second definition of "same row" and would drift. |
| Storage | Parquet + DuckDB query engine | Columnar, no server, native SQL joins, scales far past current size. |
| Write pattern | Batch aggregation, single writer | Instances keep producing their own CSVs; one aggregator job merges. No write contention. |
| Test set growth | Hash split grows proportionally, plus a frozen `eval_v1` snapshot | Growing test stays representative of new domains; frozen eval keeps scores comparable across months. |

### Rejected alternatives

**Vector store.** An ANN index over embeddings, not a system of record. No
transactions, awkward metadata queries, and its unit is a vector with a
metadata blob attached. Only legitimate use here is *semantic* near-duplicate
detection — a side index built from the catalog, never the catalog itself.

**TimescaleDB.** Hypertables optimize append-heavy time-series with time-range
queries and retention policies. These rows are a slowly-growing catalog with a
`created_at` column, not a time series. Chunking overhead, no benefit.
(Timescale would suit pipeline throughput metrics — a different problem.)

**Storing the split in a registry.** Any stored split can drift, needs
consistency management across concurrent runs, and can be corrupted. A pure
function cannot.

**A `seen` boolean column.** Cannot answer "which rows did run 7 train on",
"which rows were never used", or "did this test row appear in an earlier train
run". The event log answers all three.

**Splitting on `row_key` (which includes the language pair).** The same source
text would then hash into different buckets per target language, landing in
train for en→fa and test for en→ar. Evaluating on a source the model was
trained from is leakage across language pairs. Splitting on `src_key` prevents
it structurally.

## Language pairs

Every row carries `src_lang` and `tgt_lang` as lowercase ISO 639-1 codes,
validated against an explicit allow-list at ingest. This makes the catalog a
multi-parallel corpus rather than an en→fa-only one.

```python
src_key   = en_dedup_hash(src_text)                        # source identity
row_key   = stable_hash(src_key, src_lang, tgt_lang)       # catalog row identity
split_key = src_key                                        # split follows the source
```

Consequences:

- The same source translated into two target languages produces two rows that
  never collide, and both land on the same side of the split.
- Re-translating the same source into the *same* target language is a duplicate
  and collapses to one row.
- `src_key` equals `Chunk.source_hash` in the pipeline database, so catalog
  rows join back to chunks, documents, and gate decisions without a new key.

Existing pipeline CSVs carry no language columns — they are implicitly en→fa.
Ingest therefore takes `--src-lang` / `--tgt-lang` per instance, defaulting to
`en` / `fa`, and stamps them onto every row from that instance.

## Architecture

Six units, pure-in/pure-out where possible.

| Unit | Purpose | Depends on |
|---|---|---|
| `identity.py` | Compute `src_key` / `row_key`, validate language codes. Pure. Single source of truth for what "same row" means. Delegates normalization to `source_gate.en_dedup_hash`. | source_gate |
| `split.py` | `split_of(split_key, salt, ratios) -> "train" \| "test"`. Pure, stateless. | — |
| `catalog.py` | Append/read the Parquet tables; DuckDB query surface. | identity |
| `ingest.py` | CLI: scan instance dirs, normalize, drop rows already in catalog, append. | identity, catalog |
| `export.py` | CLI: emit `train.jsonl` / `test.jsonl`, write `usage` events. | split, catalog |
| `freeze_eval.py` | One-shot: snapshot a frozen `eval_v1` row_key list. | catalog, split |

`ingest` has no knowledge of splits — adding data cannot change any split.
`export` is the only writer of `usage`.

## Split function

```python
split_key = src_key                                # = en_dedup_hash(src_text)
bucket    = int(sha256(f"{salt}:{split_key}").hexdigest()[:8], 16) % 10_000
split     = "test" if bucket < test_bp else "train"   # test_bp=500 -> 5%
```

Properties:

- **Stable.** The same source text maps to the same side regardless of arrival
  time, producing instance, or target language.
- **Leak-safe for exact duplicates.** Two instances translating the same source
  chunk produce the same `src_key`, so they cannot straddle the split.
- **Leak-safe across language pairs.** All target languages for one source
  share a `split_key` and therefore a side.
- **Order-independent.** No shuffle, no seed over the current file. Aggregating
  in a different order yields an identical split.

`salt` lives in `manifest.json`. Changing it regenerates the split — a
versioned, deliberate event.

## Data model

### `catalog/rows/` — immutable, append-only, partitioned by `ingest_run`

| Column | Notes |
|---|---|
| `row_key` | hash(`src_key`, `src_lang`, `tgt_lang`); primary identity |
| `src_key` | `en_dedup_hash(src_text)`; equals `Chunk.source_hash` |
| `split_key` | Equals `src_key` today; near-duplicate hook |
| `src_lang`, `tgt_lang` | ISO 639-1, lowercase, allow-list validated |
| `src_text`, `tgt_text`, `domain` | Payload |
| `source_instance`, `source_id` | Provenance: the `(source_instance, id)` pair |
| `source_doc`, `source_sha256` | Back-reference to the source PDF |
| `created_at` | First time this `row_key` entered the catalog |
| `ingest_run` | Aggregation that added it (partition key) |
| `curation_note` | Free text: how the row was curated |
| `pipeline_version` | Code version that produced it |
| `gate_reason` | Why it passed the source gate |

Never updated. Re-ingesting an existing `row_key` is a no-op; first writer
wins, so `created_at` stays honest.

### `catalog/usage/` — append-only event log, partitioned by `run_id`

| Column | Notes |
|---|---|
| `row_key` | Joins to `rows` |
| `run_id` | Fine-tuning run identifier |
| `purpose` | `train` \| `test` \| `eval` |
| `used_at` | Timestamp |
| `model_tag` | Model the run targeted |

`seen` is a query:

```sql
SELECT r.* FROM rows r
LEFT JOIN usage u USING (row_key)
WHERE u.row_key IS NULL          -- never used in any run
```

### `catalog/eval_v1.parquet`

Frozen list of `row_key`s, written once. Superseded by adding `eval_v2`, never
by editing `eval_v1`.

### `catalog/manifest.json`

`salt`, `test_bp`, `NORMALIZER_VERSION`, code version, ingest run history, and
per-run row counts.

### Layout

```
catalog/
  rows/
    ingest_run=2026-08-02T1200Z-a1b2c3d/part-0.parquet
  usage/
    run_id=ft-003/part-0.parquet
  rejects/
    2026-08-02T1200Z-a1b2c3d.parquet
  eval_v1.parquet
  manifest.json
  .lock
```

## Ingest flow

```
uv run python -m catalog.ingest \
  --instance physics=/srv/qp-physics \
  --instance biology=/srv/qp-biology \
  --catalog /srv/catalog
```

1. Mint an `ingest_run` id: `{utc_iso}-{git_sha}`. Recorded in the manifest and
   on every row written.
2. Load the existing `row_key` set with one DuckDB scan of `rows/`, projecting
   only `row_key`. Columnar layout means `src_text` and `tgt_text` are never
   read. At roughly 10M keys this is about 640MB in a Python set; beyond that,
   switch to a DuckDB anti-join.
3. Stream each instance CSV. Per row, compute `src_key` from the source text,
   then `row_key` from `src_key` plus the instance's language pair. Drop if
   present in the existing set. Drop if already seen within this run — the
   first instance wins, ordered by instance name for determinism.
4. Write survivors to `rows/ingest_run=<id>/part-0.parquet`. A new directory
   and new files; existing partitions are untouched.
5. Append run statistics to `manifest.json`: per instance, counts of rows read,
   new, duplicate-existing, duplicate-within-run, and malformed.

Ingest is idempotent: re-running against the same inputs writes an empty
partition and changes nothing.

## Export flow

```
uv run python -m catalog.export --catalog /srv/catalog --run-id ft-004 --purpose train
```

1. Read `rows/`, computing `split` on the fly via `split.py`.
2. Subtract `eval_v1` row_keys. The frozen eval set never enters train or test
   regardless of its hash buckets — an explicit list overrides the function.
3. Filter to the requested split; apply optional `--domain` and `--since`
   filters.
4. Write `train.jsonl` and `export_manifest.json` (row count, salt, code sha,
   filters, `run_id`).
5. Append one `usage` event per exported row.

## Failure modes

**Normalization drift.** Changing `normalize_for_hash` changes every `src_key`:
dedup breaks and splits reshuffle, silently moving train rows into test. The
catalog shares this function with the pipeline, so a pipeline-side edit can
break the catalog. Mitigations:

- `NORMALIZER_VERSION` constant, stamped into `manifest.json` at first ingest.
- A test pins `en_dedup_hash` output for a fixed corpus, failing loudly if
  anyone edits `normalize_for_hash` without bumping the version.
- Ingest hard-fails when the manifest version differs from the current one.
  Recovery is an explicit `migrate --rehash` that rewrites all `row_key`s and
  records the old-to-new mapping, keeping historical `usage` events joinable.
- A golden-file test pins the normalizer against tricky inputs: Persian ZWNJ,
  Arabic versus Persian yeh and kaf, NBSP, combining marks, math placeholders.

**Interrupted ingest.** Write to `rows/.tmp-<run>/` and `os.replace` into the
final partition directory on success. A crash leaves a `.tmp-` directory that
readers ignore (the read glob is `*=*/*.parquet`, which only matches a real
`key=value` partition directory — duckdb's `*` also matches dot-prefixed
names, so a looser `*/*.parquet` glob would have picked the staging directory
up too). A half-written partition is never visible to a reader.

A crashed write is only auto-removed if the exact same `ingest_run` id is
retried before the partition was ever finalized — `_write_partition` rmtree's
its own `.tmp-<value>` before rewriting it. Because ids default to a random
suffix and an explicit reuse of an id that already has a finalized partition
is now a hard error (see "Ingest-run reuse" below), a `.tmp-` directory left
by a crash under a *different* id (the common case) is not cleaned up by any
later run. `catalog verify` reports these as leftover staging directories so
an interrupted ingest stays visible to an operator instead of accumulating
silently; removing them is a manual, deliberate action.

**Ingest-run reuse.** `append_rows` refuses an `ingest_run` id that already
has a partition on disk or an entry in the manifest's `ingest_runs`, raising
`IngestRunExistsError`. This is not idempotence protection — idempotence
already comes from `existing_row_keys` deduping incoming rows before they
reach `append_rows` — it exists because a second write under an id that was
already finalized would, after that dedup, contain only the handful of
genuinely new rows, and `_write_partition`'s replace semantics would delete
every row the first write under that id produced. The default id is
random-suffixed and effectively collision-free; this only fires on an
explicit `--ingest-run` reuse, which must fail loudly rather than silently
drop data.

**Catalog re-init.** `init_catalog` refuses to run against a root that
already has a `manifest.json`, raising `CatalogExistsError`. The salt is
baked into every row's train/test bucket
(`sha256(f"{salt}:{src_key}")[:8] % 10000`); regenerating it in place would
silently reshuffle every existing row's split while leaving the `rows/`
partitions untouched, and would erase `ingest_runs` history. There is no
in-place re-init; starting over means removing the catalog directory first.

**Manifest / data divergence.** A `catalog verify` command checks that
partition directories match manifest runs, row counts agree, no `row_key`
appears in two partitions, every `usage.row_key` exists in `rows`, and no
`.tmp-` staging directory is left over from an interrupted write. Runs in CI
and after every ingest.

**Concurrent ingest.** The single-writer assumption is enforced with `flock` on
`catalog/.lock`. A second aggregator fails loudly instead of interleaving
partitions.

**Empty or malformed rows.** Blank `en`, blank `fa`, or `fa == fail_key` —
already screened by `export_translations.py`. Dropped at ingest, counted in the
manifest, and sampled into `rejects/<run>.parquet` so drops stay auditable.

**Salt change.** `export.py` raises `SaltMismatchError` when a caller passes a
salt differing from the stored one. `--salt` is a pure assertion: pass it to
verify the catalog is the one you think it is, omit it to use the stored salt.
This prevents the worst outcome: a quiet reshuffle moving previously-trained
rows into test.

An earlier draft of this design gave export an `--accept-split-regeneration`
escape hatch. It was removed during implementation: the flag discarded the
operator's explicit salt, exported under the stored one anyway, and wrote a
manifest asserting the stored salt had been used — so an operator who believed
they had regenerated the split silently received the old one. Regenerating a
split is a deliberate, separate operation, not a flag on the most-run command.

## Testing

- **Property (hypothesis)** — split determinism: the same key and salt always
  produce the same side.
- **Property** — split distribution: over 100k random keys, the test share
  falls within 5% ± 0.3%.
- **Property** — ingest idempotence: `ingest(X)` then `ingest(X)` leaves the
  catalog identical.
- **Property** — order independence: ingesting instances in any permutation
  yields an identical `row_key` set and identical splits.
- **Golden file** — normalizer output pinned for the tricky-input corpus.
- **Integration** — two fake instance directories sharing one chunk: assert the
  overlap appears once, on one side, and that a later ingest of new data leaves
  every prior row's split unchanged. This test encodes the central property of
  the design.
- **Integration** — `eval_v1` rows never appear in any train or test export.
- **Integration** — the same source ingested as en→fa and en→ar yields two
  distinct rows that share a split side.
- **Regression** — `en_dedup_hash` output pinned for a fixed corpus, so a
  pipeline-side normalizer edit fails the catalog tests.

## Known limitation: near-duplicate leakage

Chunk-level splitting was chosen deliberately. Exact duplicates collapse to one
side via `src_key`, but a standards clause reworded by 5% does not, so
evaluation scores will read somewhat optimistic.

`split_key` exists as its own column to make the fix additive. A later
clustering pass (MinHash/SimHash over normalized `en`, or embeddings for
semantic near-duplicates) writes a `cluster_id`, and `split_key` is repointed
at it. No schema migration required.

Measure before building: run `scripts/analyze_corpus_duplication.py` to
quantify duplication in the current corpus and decide whether the clustering
pass is warranted.

## Known limitation: invisible characters in the shared normalizer

`normalize_for_hash` applies NFKC, the Persian character map, control-character
stripping, whitespace collapse, and casefold — but not the `INVISIBLE_CHARS`
map that `normalize_text` uses. NFKC does not remove ZWSP (`​`), BOM
(`﻿`), ZWJ (`‍`), or word-joiner (`⁠`), and PDF extraction emits
them. Two copies of one source chunk differing only by a stray ZWSP therefore
produce different `src_key`s and survive as two catalog rows.

Not fixed here. Changing `normalize_for_hash` invalidates every stored
`Chunk.source_hash`, which is a pipeline migration and out of scope for this
work. The failure direction is conservative: a duplicate survives as two rows,
and because both rows still hash deterministically, splits stay stable and no
row moves between train and test. It costs some redundancy, not correctness.

Fixing it later means bumping `NORMALIZER_VERSION`, running the pipeline-side
`source_hash` migration, and running the catalog's `migrate --rehash`.

## Out of scope

- The near-duplicate clustering pass (hook only; see above).
- Migrating existing `final_translations*.csv` into the catalog — a separate
  one-shot backfill, run through `ingest.py` with each file labelled as an
  instance.
- Any change to the translation pipeline itself. The catalog reads pipeline
  outputs and never writes back.
