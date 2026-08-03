# Catalog Spec A: split core — document-level splitting and three-way splits

**Date:** 2026-08-03
**Status:** Design approved, not yet implemented
**Supersedes parts of:** `2026-08-02-dataset-catalog-design.md`

## Context

The catalog splits train/test as a pure function of source content, recomputed on
every read and never stored, so growing the corpus cannot move a row between
sides. That property is sound and verified.

Two gaps remain:

1. **Chunk-level splitting leaks sibling chunks.** Row-level splitting was chosen
   deliberately, with the leakage cost flagged at design time. With books
   averaging ~200 chunks per document, a test chunk's siblings are almost always
   in train — same author, same terminology, often overlapping sentences.
   Evaluation scores read optimistic.
2. **No validation split.** The existing SFT workflow uses train/validation/test.

This spec is the first of four (A: split core, B: generic file ingest,
C: reporting, D: curated test-set builder). It comes first because B and D both
depend on what "document" means here.

## The tension this resolves

Two existing scripts do splitting differently, and neither can simply be adopted:

| Mechanism | Keying | Growth-stable | Ratio precision | Scope |
|---|---|---|---|---|
| Catalog today | `hash(src_key)` | yes — pure function | approximate | row |
| `split_dataset.py` | `rng.shuffle` + greedy fill | **no** | exact | document |
| `build_test_set.py` | k-center over embeddings + quotas | **no** — global optimization | exact | row, doc holdout |

`split_dataset.py` shuffles the current group list and greedily fills toward
targets, so adding one document changes the shuffle order and reassigns existing
documents. `build_test_set.py` selects by k-center over embeddings, where every
pick depends on every other point in the pool. Neither is a function of a row.

**Resolution: selection and splitting are different layers.** Curated selection
(Spec D) runs once, globally, and materialises its answer as an immutable frozen
set — which the catalog already honours by subtracting frozen rows from both
sides of every export. Stored lists do not drift, so a curated set is stable for
the same reason a hash is. The hash split continues to govern everything not
frozen.

Document-level holdout, which both scripts provide and the catalog lacks, does
not require the unstable shuffle. It only requires changing *what the hash keys
on*.

## Decisions

| Decision | Choice | Rationale |
|---|---|---|
| Split level | Configurable `row` \| `document`, default `document` for new catalogs | Books average ~200 chunks/document, where sibling leakage dominates. Row-level stays available for corpora of many small documents. |
| Ratio precision | Approximate (hash buckets) | Exact ratios require order-dependent greedy fill. Growth stability is worth more than hitting 5.0% exactly. |
| Split arity | Three-way train/validation/test | Matches the existing SFT workflow. `val_bp = 0` reproduces today's two-way behaviour. |
| Document identity | `source_sha256`, falling back to `(source_instance, source_doc)`, then `src_key` | The PDF content hash is stable across instances; per-instance `document_id` is not. |
| `source_sha256` source | New column in `export_translations.py` | Keeps ingest free of a database dependency; the exporter already loads the `Document` row. |

## Schema change: replace `split_key` with inputs

The current `split_key` column stores a *decision*. That is the one thing this
design otherwise refuses to do: a stored decision must be kept correct, and
switching split level would mean rewriting every row.

`rows` gains `doc_key` and `cluster_key`; `split_key` is removed.

| Column | Notes |
|---|---|
| `src_key` | `en_dedup_hash(src_text)`; unchanged |
| `doc_key` | Document identity; see resolution order below |
| `cluster_key` | Nullable. The near-duplicate hook, now explicit rather than overloaded onto `split_key`. Always empty today. |

```python
# ingest time — both are inputs, not decisions
doc_key = stable_hash("doc",  source_sha256)                     if source_sha256
        = stable_hash("inst", source_instance, source_doc)       elif source_doc
        = src_key                                                 else

# read time — never stored
split_key = cluster_key or (doc_key if split_level == "document" else src_key)
```

### Rows with no document

Many sources have no document structure at all — a bare TSV of sentence pairs
(Spec B), a scraped corpus, an existing parallel dataset. For those rows
`doc_key` falls through to `src_key`, which means **each text is its own
document**.

The consequence is deliberate and worth stating plainly: under
`split_level = "document"`, a document-less row splits by its own content, which
is precisely row-level behaviour. That is the correct degenerate case — a
document of one chunk has no siblings to leak — not a special case needing
separate handling.

So one catalog may freely mix both kinds. Book chunks group by their PDF and move
as a unit; standalone sentence pairs split individually; both obey the same
`split_level` setting and the same hash function. No per-source configuration and
no second code path.

Two document-less rows sharing a `src_key` cannot occur: ingest would have
collapsed them into a single row before any split is computed.

Because `split_key` is derived at read time, switching a catalog between row and
document level is a manifest edit plus a re-freeze, not a data migration.

No production catalog exists yet, so this schema change costs nothing now. After
real ingestion it would require a rebuild.

## Three-way split function

```python
bucket = int(sha256(f"{salt}:{split_key}").hexdigest()[:8], 16) % 10_000
if bucket < test_bp:                    return "test"
if bucket < test_bp + val_bp:           return "validation"
                                        return "train"
```

Properties preserved from the original design:

- **Stable.** Same key maps to the same side regardless of arrival time,
  producing instance, or target language.
- **Order-independent.** No shuffle, no seed over the current file.
- **Leak-safe across language pairs.** All target languages of one source share a
  `src_key`, and all chunks of one document share a `doc_key`, so either split
  level keeps related rows together.

`val_bp` defaults to 0. A catalog created before this change, read with
`val_bp = 0` and `split_level = "row"`, produces byte-identical assignments to
today.

`test_bp + val_bp` must not exceed `BUCKETS`; `init` and `migrate` both validate
this.

## Why document-level splitting does not reintroduce duplicate leakage

The obvious objection: two documents sharing a boilerplate sentence could land on
opposite sides, putting the same text in train and test.

It cannot happen here. Ingest collapses identical source text by `row_key` before
any split runs, so only one copy of that sentence exists in the catalog, owned by
whichever document was ingested first. Near-duplicates — text differing by a few
characters — remain the known open gap, unchanged by this spec and addressed by
`cluster_key` when Spec D lands.

## Manifest guards

`split_level`, `test_bp`, and `val_bp` join `salt` as assignment-determining
settings. All four get identical treatment:

- Recorded in `manifest.json` at `init`.
- `export` and `freeze_eval` assert against the stored values and raise
  `SaltMismatchError` (or a sibling) on any mismatch, rather than silently
  producing a different split.
- Changing one requires `python -m catalog.migrate --split-level ... --confirm`,
  which reports how many rows change sides before applying, and refuses without
  `--confirm`.

This closes the same class of hazard as the `--init`-on-existing-catalog bug
found in the final review of the original build: an assignment-determining
setting must never change as a side effect of a routine command.

## Pipeline change

`export_translations.py` gains a `source_sha256` column, emitted alongside
`id,en,fa,domain`. It already loads the `Document` row to read `domain`, so this
reads `doc.sha256` from the same object.

Ingest reads the column when present and falls back silently when absent, so
existing CSV exports keep working — they simply get instance-scoped document
identity instead of content-addressed identity.

This is the only change to existing pipeline code. `source_gate.py` and
`preprocess_translations.py` remain untouched, so no stored `Chunk.source_hash`
is invalidated.

## Testing

- **Property** — every chunk of one document lands on one side, at any catalog
  size, under `split_level = "document"`.
- **Property** — `val_bp = 0` with `split_level = "row"` reproduces the
  pre-change assignments exactly, for a fixed corpus and salt.
- **Property** — three-way distribution: over 100k keys, test and validation
  shares each fall within their configured band ± 0.3%.
- **Growth** — ingest, record every assignment, ingest more (new documents *and*
  a new language pair), assert not one existing row changed sides. This is the
  existing linchpin test, extended to document level.
- **Cross-instance** — the same `source_sha256` arriving from two instances with
  different `source_doc` values yields one `doc_key` and one side.
- **Fallback chain** — `source_sha256` present; absent but `source_doc` present;
  neither present. Each produces a stable, distinct `doc_key`.
- **Guard** — mutating `split_level`, `test_bp`, or `val_bp` in the manifest
  makes `export` refuse rather than silently reshuffle.
- **Migration** — `migrate --split-level` without `--confirm` changes nothing and
  reports the row-movement count.

## Out of scope

- Generic CSV/TSV ingest (Spec B).
- Reporting (Spec C).
- The curated test-set builder and `cluster_key` population (Spec D).
- Backfilling `source_sha256` into already-exported CSVs. Re-export from the
  pipeline instead.
