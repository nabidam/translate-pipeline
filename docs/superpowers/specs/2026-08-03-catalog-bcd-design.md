# Catalog Specs B / C / D: file ingest, reporting, curated test-set builder

**Date:** 2026-08-03
**Status:** Design approved, not yet implemented
**Read first:** `docs/superpowers/HANDOFF-catalog-bcd.md`
**Builds on:** `2026-08-02-dataset-catalog-design.md`, `2026-08-03-catalog-split-core-design.md`

Three independent subsystems, specified together because they share vocabulary.
Implement in order B → C → D.

---

# Spec B: Generic file ingest

## Problem

`catalog/ingest.py` reads **pipeline instance directories**: a labelled directory
containing `final_translations.csv` with a fixed `id,en,fa,domain[,source_sha256]`
layout. That is the only way data can enter the catalog.

Real corpora do not look like that. Downloaded parallel datasets, scraped
collections, hand-curated glossaries, and exports from other tools arrive as
arbitrary CSV/TSV/JSONL with arbitrary column names, and often carry no document
structure at all.

## Decisions

| Decision | Choice | Rationale |
|---|---|---|
| Formats | CSV, TSV, JSONL | Auto-detected from extension, overridable. JSONL covers HuggingFace-style datasets, which are rarely CSV. All three stream line by line, so memory stays flat. |
| Metadata | CLI flags, with per-row column overrides | Explicit and scriptable, nothing to keep in sync. `--domain` sets a file-wide value; `--domain-column` overrides it per row when the file carries its own. |
| Module | New `catalog/ingest_file.py` | `ingest.py` stays focused on the fixed instance layout. Mixing two input shapes into one argparse would silently blend flags that apply to one but not the other. |
| Document identity | `--doc-column`, else `--id-column` + `--id-separator`, else each row its own document | Covers the three shapes that actually occur. Agreed during design. |
| Shared logic | Extracted to `catalog/ingest_core.py` | Both front ends need identical dedup, record building, stats, and manifest recording. Duplicating it would let the two drift. |

## Architecture

```
catalog/ingest_core.py     dedup, record building, partition append, run stats
        ^                          ^
        |                          |
catalog/ingest.py          catalog/ingest_file.py
(instance directories)     (arbitrary files + column mapping)
```

Neither front end imports `catalog.split`. Adding data must remain structurally
unable to change a split (handoff §3, invariant 3).

`ingest_core` exposes:

- `IngestStats` — `read`, `new`, `dup_existing`, `dup_in_run`, `malformed`
- `build_record(...) -> dict` — assembles one `ROWS_SCHEMA` row from normalised parts
- `ingest_rows(root, ingest_run, sources, *, dry_run=False) -> dict[str, IngestStats]`
  where `sources` is an iterable of `(source_name, iterable_of_normalised_dicts)`

A *normalised dict* is `{src_text, tgt_text, domain, src_lang, tgt_lang, source_id,
source_doc, source_sha256, curation_note}`. Each front end's only job is to produce
those from its own input shape.

`ingest.py` is refactored to call `ingest_rows`; its observable behaviour, CLI, and
tests must not change.

## CLI

```bash
uv run python -m catalog.ingest_file \
  --catalog /srv/catalog \
  --file /data/opus_en_fa.tsv \
  --name opus-en-fa \
  --src-column source --tgt-column target \
  --src-lang en --tgt-lang fa \
  --domain general \
  --doc-column book_id \
  --curation-note "OPUS v2024, filtered score>0.8"
```

| Group | Flags |
|---|---|
| required | `--catalog`, `--file`, `--src-lang`, `--tgt-lang` |
| mapping | `--src-column` (default `en`), `--tgt-column` (default `fa`), `--domain-column`, `--id-column`, `--doc-column`, `--sha-column` |
| fixed values | `--domain` (default `unknown`), `--curation-note` |
| parsing | `--format` (`auto`\|`csv`\|`tsv`\|`jsonl`), `--delimiter`, `--encoding` (default `utf-8-sig`) |
| identity | `--name` (defaults to file stem), `--id-separator` (default `:`) |
| safety | `--dry-run`, `--limit` |
| creation | `--init`, `--salt`, `--split-level`, `--test-bp`, `--val-bp` |

`--name` becomes `source_instance` and therefore participates in tier-2 `doc_key`.
Two different files both using `book_id=1` stay distinct because their `--name`
differs. This is why it is not optional in effect, only in syntax.

## `--dry-run` is not optional polish

With a pipeline directory the layout is known. With a downloaded TSV you are
guessing at column names, and **getting `--src-column` and `--tgt-column` backwards
ingests a reversed corpus that looks entirely valid** — every row well-formed, every
hash correct, the model trained to translate Persian into English.

`--dry-run` reads the first `--limit` rows (default 20), prints the resolved column
mapping, one fully-built sample record, and the projected stats, and **writes
nothing**. It is the cheapest guard against the one error this feature makes easy.

## Rejects

`init_catalog` already creates `rejects/`, and nothing has ever written to it
(handoff §8). Spec B starts: dropped rows are sampled to
`rejects/<ingest_run>.parquet` with the raw row and a lowercase `reject_reason`
(`blank_source`, `blank_target`, `missing_column`, `unsupported_language`).

Reason strings are append-only after release, per project convention.

## Errors

| Condition | Behaviour |
|---|---|
| Declared column absent from the file | Refuse before any write; name the column and list the columns actually present |
| Unsupported language code | Refuse before any write (`UnsupportedLanguageError`) |
| Blank source or target | Count `malformed`, drop, sample to `rejects/` |
| Unparseable JSONL line | Count `malformed`, sample to `rejects/`, continue |
| Catalog predates document-level splitting | Refuse before any write (existing guard) |
| File does not exist / is empty | Refuse with a clear message, non-zero exit |

All CLI errors exit non-zero with a stderr message, never a traceback.

## Testing

- Round trip per format: CSV, TSV, JSONL each produce identical records for the
  same logical content.
- Column mapping: non-default `--src-column`/`--tgt-column` map correctly; a missing
  declared column refuses before writing.
- Document identity: `--doc-column`; `--id-column` with separator; neither (each row
  its own document, `doc_key == src_key`).
- `--name` scoping: the same `--doc-column` value in two files under different
  `--name` yields different `doc_key`s.
- Dedup: the same source text ingested from a file and from a pipeline instance
  collapses to one row.
- `--dry-run` writes nothing — assert the catalog is byte-identical afterwards.
- Rejects: blank rows land in `rejects/<run>.parquet` with the right reason.
- Language pairs: same file ingested twice with different `--tgt-lang` yields two
  rows sharing one `split_key`.
- `ingest.py` behaviour is unchanged by the refactor — its existing tests must pass
  untouched.

---

# Spec C: Catalog reporting

## Problem

There is no way to ask what is in the catalog. Operators need to answer: how much
data is there, how is it distributed, how much has been used, and how is it growing.

## Decisions

| Decision | Choice | Rationale |
|---|---|---|
| Engine | DuckDB aggregation over Parquet | Do not materialise the corpus in Python. `select_rows` already does that and will not hold at the 10M-row target (handoff §8). Reporting must not add to the problem. |
| Output | Rich table by default, `--json` for machines | Matches the project's existing `rich` usage; JSON makes it usable in CI. |
| Split counts | Computed, not stored | Report must not violate invariant 1. Compute via a DuckDB UDF or by pulling only the key columns. |
| Scope | Read-only, always | A reporting command must never take the write lock or modify anything. |

## Sections

```bash
uv run python -m catalog.report --catalog /srv/catalog
uv run python -m catalog.report --catalog /srv/catalog --json > report.json
uv run python -m catalog.report --catalog /srv/catalog --section usage
```

| Section | Content |
|---|---|
| `summary` | Total rows, documents, distinct sources; catalog settings (salt fingerprint — not the salt itself, split level, bands); normalizer version; created/last-ingest timestamps |
| `distribution` | Rows by domain × language pair; by `source_instance`; document counts and chunks-per-document (mean, median, max) per instance |
| `split` | Rows per train/validation/test, overall and per domain; how many rows the frozen sets remove; realised percentages against configured bands |
| `usage` | Rows never used; rows by `purpose`; per `run_id`: row count, purposes, timestamp; rows used in more than one run |
| `growth` | Per `ingest_run`: new rows, duplicates skipped, malformed, timestamp — read from `manifest["ingest_runs"]` |
| `duplication` | Distinct `src_key` vs total rows (multi-target-language factor); distinct `doc_key`; largest documents by chunk count |

`--section` restricts output to one section; default prints all.

## Split counts without materialising the corpus

The split is a Python function, so DuckDB cannot compute it directly. Read only
`row_key, src_key, doc_key, cluster_key, domain` — never `src_text`/`tgt_text` —
and aggregate in Python over that projection. Parquet is columnar, so the payload
never leaves disk. Document the reason in the code, or someone will "simplify" it
into a `SELECT *`.

## Testing

- Every section against a seeded catalog with known contents; assert exact numbers.
- `--json` output parses and contains every section.
- Read-only: assert the catalog is byte-identical after a report, and that the
  report succeeds while another process holds the write lock.
- Empty catalog produces a valid report rather than crashing.
- The projection really is a projection — assert `src_text` is not among the columns
  read (guard against a future `SELECT *`).

---

# Spec D: Curated test-set builder

**Source script to port:** `docs/superpowers/reference/build_test_set.reference.py`
(vendored into this repo so the handoff is self-contained; see that directory's
README). Read it before starting. It is ~900 lines and its module docstring
explains each stage, including a long note on `selection.max_test_documents` that
is worth understanding.

## Selection is not splitting — read this before implementing

The hash split is a **pure function**: stable, order-independent, immune to corpus
growth. `build_test_set.py` is a **global optimisation**: k-center selection depends
on every other point in the pool, and quota allocation depends on the whole
distribution. It cannot be a function of a single row, and re-running it on a grown
corpus legitimately produces a different answer.

These are not competing splitters. They are different layers:

- **Selection runs once**, offline, over the current catalog.
- Its output **materialises as a frozen set** — an immutable list of `row_key`s.
- The catalog already subtracts frozen rows from **both** sides of every export.
- A stored list cannot drift, so the curated set is stable for the same reason the
  hash is.
- The hash keeps governing everything not frozen.

Re-running selection later produces `eval_v2`. It never mutates `eval_v1`.

**This is the design's central idea. If an implementation makes the builder a third
kind of split, or writes split assignments into the rows table, it is wrong.**

## Document-level holdout, in catalog terms

`build_test_set.py` stage 8 removes every sibling chunk of a selected document from
the train pool, because training on siblings leaks author style and terminology.

The catalog's frozen set excludes rows from both sides — but only the rows listed.
So the builder must **freeze every row of every selected document**, not only the
rows it picked. Selecting 1,000 rows from 40 documents freezes all rows of those 40
documents.

Two consequences to surface in the report:

1. The frozen set is much larger than the test set. That is correct and must be
   reported, because it is the real cost of the evaluation set.
2. With `split_level = "document"` already in force, the hash split alone would
   never straddle a document. The builder's holdout adds the guarantee that a
   *curated* eval document contributes nothing to train either.

## Stages to port

All of them. Optional heavy dependencies degrade gracefully, exactly as the original
does.

| Stage | Notes |
|---|---|
| 1. Load | Read from the **catalog**, not a CSV. Honour `--domain` / `--tgt-lang` filters. |
| 2. Feature annotation | Length buckets, math, numbers/units, acronyms, mixed script, rare-term novelty. **Computed on demand, never stored** — derived state must not enter the rows table. |
| 3. Dedup | Exact → MinHash (`datasketch`, optional) → embedding (optional). |
| 4. Embeddings | LaBSE via `sentence-transformers` if available, TF-IDF+SVD fallback otherwise. Cache keyed by a content hash. |
| 5. Quotas | Domain × length bucket, proportional or flattened. |
| 5b. `max_test_documents` | Cap candidate documents. Matters here: books average ~200 chunks/document, so unrestricted selection quarantines a large share of the corpus. |
| 6. k-center greedy | Farthest-point selection per cell on normalised embeddings. |
| 7. Hard-phenomena quotas | Minimum shares per flag, with swap-out of unflagged rows. |
| 8. Document holdout | Expand to all rows of selected documents (see above). |
| 9. Dev/test split | Optional; both go into the frozen set, tagged. |
| 10. Gold subset | Flag rows for human verification. |
| 11. Report + manifest | sha256 of every artifact. |

## Output

```
<out>/
  eval_v1.json            frozen set, written into the CATALOG root
  testset_report.json     per-stage counts, quotas, coverage, holdout cost
  testset_manifest.json   config used, catalog salt fingerprint, sha256 of artifacts
  selected.csv            the selected rows with their feature annotations
```

The frozen set is written through `catalog.freeze_eval`'s existing immutability
guard — it must refuse to overwrite an existing name.

## `cluster_key`

Stage 3 computes near-duplicate clusters, which is exactly what the unused
`cluster_key` column is for. Populating it is **optional and out of scope for the
first implementation** — it requires a rewrite of existing partitions, which the
append-only design does not currently support. Record the cluster assignment in the
report instead, and leave the column empty.

## Configuration

YAML, following the source script's `testset_config.yaml` shape, so an existing
config transfers with minimal edits. CLI takes `--config`, `--catalog`, `--out`,
`--name` (frozen-set name, default `eval_v1`), and `--dry-run`.

## Dependencies

Add as an **optional extra**, not core dependencies: `numpy`, `pandas`,
`scikit-learn`, and optionally `sentence-transformers`, `datasketch`. The catalog's
core ingest/export path must keep working without them — import them lazily inside
the builder and fail with a clear message naming the missing package.

## Testing

- Determinism: same catalog, same config, same seed → identical frozen set.
- Quotas: domain × length allocation sums to `total_size` and respects availability.
- Holdout: every row of every selected document is in the frozen set.
- Frozen rows are absent from both train and test exports afterwards.
- Immutability: re-running against an existing name refuses.
- Graceful degradation: with `sentence-transformers` and `datasketch` absent, the
  builder still completes via TF-IDF and skips MinHash, and says so.
- k-center falsifiability: selection with diversity enabled differs from random
  selection on the same seed — otherwise the diversity stage is not doing anything.
- No stored split, no stored features: the rows table is byte-identical before and
  after a build.

---

# Out of scope for all three

- Rewriting existing partitions (needed for `cluster_key` population).
- Streaming/chunked processing of the rows table. Known limitation; do not make it
  worse, but solving it is separate work.
- Fixing the non-hermetic `test_syncer_fans_out_canonical_translation_to_waiting_duplicate`.
- Any change to `source_gate.py` or `preprocess_translations.py`.
