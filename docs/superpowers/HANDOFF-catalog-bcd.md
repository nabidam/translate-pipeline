# Handoff: Dataset Catalog, Specs B / C / D

**Written:** 2026-08-03
**For:** an engineer or agent with no prior context on this work.
**Read this first**, then the spec, then the plan:

1. This file — orientation, invariants, environment, and the mistakes already made.
2. `docs/superpowers/specs/2026-08-03-catalog-bcd-design.md` — what to build and why.
3. `docs/superpowers/plans/2026-08-03-catalog-bcd.md` — task-by-task implementation.

You do not need any prior conversation. Everything decided so far is written down.

---

## 1. What this project is

`quick_pipeline` translates PDFs into Persian through the OpenAI Batch API. It runs
as several independent **instances** (physics, biology, standards, books…), each
with its own Postgres database and its own output CSV. They keep running, so their
outputs keep growing.

The **dataset catalog** (`catalog/`, already built) aggregates those outputs into a
single corpus for fine-tuning a machine-translation model.

## 2. The problem the catalog exists to solve

If you split train/test by shuffling the current dataset, the split changes every
time the dataset grows. A row that was in train last month can land in test this
month. You then evaluate on data the model already trained on, and your scores are
silently inflated.

**The catalog's answer: the split is a pure function of stored content, recomputed
on every read and never persisted.**

```
split_key = cluster_key or (doc_key if split_level == "document" else src_key)
bucket    = sha256(f"{salt}:{split_key}").hexdigest()[:8] as int % 10000

bucket < test_bp                 -> "test"
bucket < test_bp + val_bp        -> "validation"
otherwise                        -> "train"
```

Nothing is stored, so nothing can drift. There is no "which rows were train last
run" list to maintain, because the answer is recomputable from the row itself.

## 3. Invariants — violating any of these is a defect, not a tradeoff

These were each verified at runtime during earlier reviews. Keep them.

1. **The split is never persisted.** No `split` column in Parquet, no split value in
   the manifest, no cache. If you write a computed `train`/`test`/`validation`
   anywhere, you have broken the design.
2. **`catalog/split.py` is pure.** It imports only `hashlib`. No I/O, no imports
   from other `catalog` modules. It takes an opaque key so it cannot couple to
   storage.
3. **`catalog/ingest.py` must not import `catalog.split`.** Adding data must be
   structurally unable to change an existing row's split. Importing the
   `SPLIT_LEVELS` constant for argparse choices is allowed; importing `split_of` or
   `split_key_of` is not.
4. **Both Parquet tables are append-only.** `rows` and `usage` are never updated in
   place. `usage` in particular must stay additive: exporting train then test under
   one `run_id` must preserve both. (A previous version destroyed the first export's
   records — see §7.)
5. **`src_key` must equal `Chunk.source_hash` in the pipeline database.** It is
   computed by reusing `source_gate.en_dedup_hash`. **Never edit
   `source_gate.py` or `preprocess_translations.py`** — their output is persisted
   on every chunk in Postgres. `tests/test_catalog_identity.py::test_en_dedup_hash_is_pinned`
   guards them with literal digests. If it fails, you changed something you must not.
6. **The frozen eval set overrides the hash.** Rows listed in a frozen set are
   subtracted from *both* sides of every export. Frozen sets are immutable —
   supersede `eval_v1` by writing `eval_v2`, never by editing `eval_v1`.
7. **Assignment-determining settings are guarded.** `salt`, `split_level`,
   `test_bp`, `val_bp` live in the manifest; readers assert them and refuse on
   mismatch. Changing one is `python -m catalog.migrate`, which is dry-run by
   default and applies only with `--confirm`.

## 4. Current state of the code

All of this is on `main` and passing. Do not re-derive it; use it.

| Module | Public surface you will use |
|---|---|
| `catalog/identity.py` | `NORMALIZER_VERSION`, `SUPPORTED_LANGS`, `UnsupportedLanguageError`, `normalize_lang(code)`, `src_key_of(src_text)`, `row_key_of(src_key, src_lang, tgt_lang)`, `doc_key_of(source_sha256, source_instance, source_doc, src_key)` |
| `catalog/split.py` | `BUCKETS=10_000`, `DEFAULT_TEST_BP=500`, `DEFAULT_VAL_BP=0`, `SPLIT_LEVELS={"row","document"}`, `InvalidSplitLevelError`, `MissingSplitKeyError`, `split_of(split_key, salt, test_bp, val_bp)`, `split_key_of(record, split_level)` |
| `catalog/store.py` | `ROWS_SCHEMA`, `USAGE_SCHEMA`, `CatalogError` + subclasses (`NormalizerVersionError`, `CatalogLockedError`, `CatalogExistsError`, `IngestRunExistsError`, `SplitSettingsMismatchError`), `utc_now_iso()`, `init_catalog(root, salt, test_bp, val_bp, split_level)`, `check_split_settings(manifest, …)`, `read_manifest`, `write_manifest`, `check_normalizer_version`, `catalog_lock(root)`, `check_ingest_run_available(root, ingest_run)`, `append_rows(root, ingest_run, records)`, `append_usage(root, run_id, records)`, `existing_row_keys(root)`, `read_rows(root) -> pyarrow.Table`, `verify(root) -> list[str]` |
| `catalog/ingest.py` | `InstanceSpec`, `IngestStats`, `parse_instance(spec)`, `ingest(root, instances, ingest_run, filename)`, `main(argv)` |
| `catalog/export.py` | `EXPORT_FIELDS`, `SaltMismatchError`, `select_rows(root, split, …)`, `export(root, out_dir, split, run_id, …)`, `main(argv)` |
| `catalog/freeze_eval.py` | `freeze(root, name, domain)`, `load_frozen(root, name)`, `main(argv)` |
| `catalog/migrate.py` | `impact_of(root, …)`, `migrate(root, …, confirm)`, `main(argv)` |

`read_rows` returns a **pyarrow Table** — call `.to_pylist()` before iterating as
dicts.

### The rows schema

```
row_key, src_key, doc_key, cluster_key, src_lang, tgt_lang,
src_text, tgt_text, domain,
source_instance, source_id, source_doc, source_sha256,
created_at, ingest_run, curation_note, pipeline_version, gate_reason
```

- `row_key` = dedup identity = `hash(src_key, src_lang, tgt_lang)`
- `src_key` = `en_dedup_hash(src_text)` = `Chunk.source_hash`
- `doc_key` = document identity, resolved `source_sha256` → `hash(source_instance, source_doc)` → `src_key`
- `cluster_key` = near-duplicate hook, currently always empty; **Spec D populates it**

### On-disk layout

```
catalog/
  rows/ingest_run=<id>/part-0.parquet     append-only, partitioned
  usage/run_id=<id>/part-N.parquet        append-only event log
  rejects/                                created; not yet written to (see §8)
  eval_v1.json                            frozen set
  manifest.json                           salt, test_bp, val_bp, split_level, normalizer_version, ingest_runs
  .lock                                   flock, single-writer
```

`seen` is a **join against `usage`**, never a column:

```sql
SELECT r.* FROM rows r LEFT JOIN usage u USING (row_key) WHERE u.row_key IS NULL
```

## 5. Environment and conventions

- **Package manager is `uv`.** Always `uv run pytest`, `uv run ruff`. Never pip,
  poetry, or conda.
- Python 3.11. No 3.12+ syntax. `pathlib.Path`, not `os.path`.
- `snake_case` functions/variables, `PascalCase` classes, `UPPER_SNAKE_CASE`
  constants, `_` prefix for private helpers.
- Tests are flat `tests/test_*.py`. The repo root is flat too — modules like
  `source_gate.py` sit at the top level and tests use
  `sys.path.insert(0, ...)` to import them.
- **Conventional Commits**, lowercased subject under 72 chars.
  **Do not add a `Co-Authored-By: Claude` trailer** — the project owner forbids it.
  An implementer added one anyway during Spec A; check `git log --format=%B -1`
  after committing.
- Full suite must stay green: `uv run pytest -q` → **357 passed on `main`**.
- Lint: `uv run ruff check catalog/ tests/test_catalog_*.py` then `uv run ruff format`.

### Working in a git worktree — read this before you do

If you work in a git worktree, two gitignored things do not come with it and their
absence causes confusing failures:

1. **`.env`** — copy it from the main checkout.
2. **`translate_chunks/doc_*.chunks.jsonl`** — copy these too.
   `tests/test_pipeline.py::test_syncer_fans_out_canonical_translation_to_waiting_duplicate`
   is **not hermetic**: it reads that developer-local chunk cache. Without those
   files it fails with `legacy_raw_math_mismatch`. **This is a pre-existing defect
   in that test, not in your work.** Do not "fix" it, do not delete those files.
   Fixing it properly means giving it a fixture; that is nobody's current task.

## 6. How to exercise the catalog by hand

```bash
# create
uv run python -m catalog.ingest --catalog /tmp/cat --init --salt "$(openssl rand -hex 16)" \
  --split-level document --test-bp 500 --val-bp 500 \
  --instance physics=/srv/qp-physics

# add more later (never pass --init again)
uv run python -m catalog.ingest --catalog /tmp/cat --instance biology=/srv/qp-bio

# export a split (write each split to its own directory)
uv run python -m catalog.export --catalog /tmp/cat --out ./ft-001/train \
  --split train --run-id ft-001

# what would changing the split level cost?
uv run python -m catalog.migrate --catalog /tmp/cat --split-level row

# integrity
uv run python -c "from pathlib import Path; from catalog.store import verify; print(verify(Path('/tmp/cat')) or 'healthy')"
```

## 7. Mistakes already made — do not repeat them

Each of these was found by review after passing earlier checks. They are the
cheapest lessons in this document.

1. **A fifth CSV column broke the live pipeline.** `export_translations.py` gained
   `source_sha256`; `translation_postprocess.py` still declared four fields and
   hard-fails on header mismatch — and both append to the *same*
   `final_translations.csv`, which `worker_syncer.py` writes on every committed
   batch. **Lesson: when you change a file format, find every reader and writer of
   that file, not just the one you are editing.**
2. **`usage` events were being destroyed.** Exporting train then test under one
   `run_id` rmtree'd the first partition. **Lesson: run the normal workflow end to
   end; do not trust a docstring that claims append-only.**
3. **`--init` on an existing catalog silently regenerated the salt** and moved 8.6%
   of rows with exit code 0. **Lesson: any command that can change an
   assignment-determining setting must refuse by default and report impact first.**
4. **A guard glob and a read glob disagreed**, so leftover `.tmp-` staging
   directories were read as real data. **Lesson: check the value actually returned,
   not the one used in a nearby validation.**
5. **A "pinning" test pinned nothing** — it asserted `src_key_of(x) ==
   en_dedup_hash(x)` where the former *is* the latter. **Lesson: a test that cannot
   fail is worse than no test, because it advertises safety. Verify falsifiability
   by breaking the code and watching the test fail.**

## 8. Known open items (not blockers, but real)

- `rejects/` is created by `init_catalog` but nothing writes to it. The design says
  malformed rows should be sampled there for auditing; today they are only counted.
  **Spec B should start writing it.**
- `verify()` has no CLI entry point; it is documented as a `python -c` snippet.
- `select_rows`, `freeze`, and `impact_of` all materialise the whole rows table via
  `.to_pylist()`. Fine at current scale; will not hold at the 10M-row target.
  **Spec C and D should not make this worse** — prefer DuckDB aggregation.
- `export_manifest.json` is overwritten if two splits are exported into one
  directory. Documented; write each split to its own directory.
- `catalog.export`'s CLI can assert `--salt` and `--split-level` but not `test_bp`
  or `val_bp`, though `check_split_settings` supports all four.

## 9. What B, C, and D are

- **B — generic file ingest.** Ingest arbitrary CSV/TSV/JSONL with declared column
  mapping and per-file language/domain metadata, not just pipeline instance
  directories.
- **C — reporting.** `catalog report`: what is in the corpus, by domain, language
  pair, split, instance; usage coverage; duplication; growth across ingest runs.
- **D — curated test-set builder.** A port of an existing standalone script
  (`build_test_set.py`, path in the spec) that selects a stratified,
  diversity-maximised, contamination-safe evaluation set. Its output materialises
  as a **frozen set**, which is how curated selection coexists with the hash split.

The reasoning behind D's design — why a global selection algorithm can live
alongside a pure-function split — is in the spec's "Selection is not splitting"
section. Read it before implementing D; it is the least obvious decision here.

## 10. Order and independence

**B → C → D.** B is independent. C reads only. D depends on C's summarisers and on
B being able to ingest the corpora you will evaluate against.

Each is a separate spec section with its own tasks in the plan. Each ends with a
green suite and is independently mergeable.
