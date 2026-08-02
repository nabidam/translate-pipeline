# Operations scripts

## Aggregate pipeline instance outputs

`aggregate_instance_outputs.py` combines the two CSV artifacts produced by
multiple independently running pipeline instances:

- `final_translations.csv`
- `preprocessed_translations.csv`

It is file-only: it does not connect to PostgreSQL or any other service.

### Inputs

Pass every pipeline output directory with a stable, meaningful label. Each
directory must contain both CSV files.

```bash
uv run python scripts/aggregate_instance_outputs.py \
  --instance physics=/srv/quick-pipeline-physics \
  --instance biology=/srv/quick-pipeline-biology \
  --output-dir /srv/quick-pipeline-aggregated
```

Use stable labels such as the service/corpus name rather than a temporary host
name. Run the command against stable copies of the source files, or while the
pipeline writers are idle, so an append cannot be read halfway through.

### Outputs

The output directory receives:

- `final_translations_aggregated.csv`
- `preprocessed_translations_aggregated.csv`
- `tsv_sample_ids.json` only when TSV sampling is enabled

Both aggregate CSVs have exactly these columns:

```text
source_instance,id,en,fa,domain
```

`source_instance` is the label passed with `--instance`. The original `id` is
preserved, so the global identity of a pipeline row is `(source_instance, id)`.
Extra columns in an input CSV, including preprocessing metadata such as
`math_parse_status`, are intentionally ignored. Every source CSV must still
provide `id`, `en`, `fa`, and `domain`.

Each aggregate file is written to a temporary file then atomically replaces its
previous version. Invalid inputs therefore do not corrupt an existing output.

### Add a random TSV sample to the clean aggregate

The Shenasa dataset is a headerless two-column TSV (`English<TAB>Persian`). To
append a reproducible random sample only to the clean aggregate, add both TSV
flags:

```bash
uv run python scripts/aggregate_instance_outputs.py \
  --instance physics=/srv/quick-pipeline-physics \
  --instance biology=/srv/quick-pipeline-biology \
  --output-dir /srv/quick-pipeline-aggregated \
  --tsv-sample-path /mnt/data/Data/shenasa/English-Persian-Parallel-Dataset/translation_data.tsv \
  --tsv-sample-rows 10000 \
  --tsv-sample-seed 42
```

The sampler uses uniform reservoir sampling, so its memory use is proportional
to the requested sample size rather than the full TSV size. It adds exactly N
rows to `preprocessed_translations_aggregated.csv`; the raw aggregate is never
changed by this option. Keep the seed fixed to reproduce the same selection.

TSV rows have no native IDs. The script creates deterministic IDs using the
source line number, for example `shenasa:12345`. The generated
`tsv_sample_ids.json` records the selected IDs, TSV line numbers, and a
SHA-256 hash of each English/Persian pair. Keep this manifest with your dataset
split so selected rows can be excluded from a later test set.

By default, TSV rows use `source_instance=shenasa`, `domain=shenasa`, and the
`shenasa` ID prefix. Change these when appropriate:

```bash
  --tsv-source-instance external-parallel \
  --tsv-domain general \
  --tsv-id-prefix external
```

### Logging

Progress is shown in the terminal. A rotating log is written to
`logs/aggregate_instance_outputs.log` by default. Select another location with
`--log-file /path/to/aggregate.log`.

Run `uv run python scripts/aggregate_instance_outputs.py --help` for every
available option.

## Books corpus readiness report

`books_readiness_report.py` replays ingest + source gate against a tree of book
PDFs and reports what the pipeline *would* do — no database, no chunk cache, no
translation, no submission, no writes outside `--out-dir`.

```bash
uv run python scripts/books_readiness_report.py --root /path/to/books --jobs 8
uv run python scripts/books_readiness_report.py --root /path/to/books --jobs 8 \
    --extractor pymupdf4llm --out-dir scripts/out/books-md
```

It uses the production code paths (`extractors.extract` with
`source.extraction_fallback`, the ingester quarantine checks,
`translate_text` chunking, `source_gate.source_gate_reason` with the approver's
config), so the numbers match what a real run would produce. LLM approval is a
separate stage and is not simulated.

Outputs in `--out-dir`: `summary.json`, `documents.csv` (per-PDF gate-reason and
advisory-flag columns), and `docs/*.json` with chunk samples. Per-document JSON
is reused on re-run, so a long corpus run is resumable; `--force` recomputes.

Check first: `quarantined`, `unmapped_directories` (a directory absent from
`source.domain_dirs` is skipped silently by the ingester),
`duplicates_would_quarantine`, `fragmented_documents`, then `approved_pct` and
`approved_tiny_chunks`.

The advisory quality flags reported alongside the gate are **advisory only** —
they are not gate rules and are not proposed as ones. They size the population of
chunks that pass the deterministic EN-only gate but that a reviewer would not pay
to translate. Findings from the first run are in `analysis/BOOKS_REPORT.md`.

### Comparing two backend runs

Run the readiness report twice over the same tree with different `--extractor`
values, then join the two output directories per document:

```bash
uv run python scripts/compare_books_backends.py \
    --baseline scripts/out/books \
    --candidate scripts/out/books-md
```

The decisive metric is **approved dense characters**, never the gate approval
rate: markdown backends isolate every junk unit into its own chunk, so their
approval *rate* collapses while retained text is unchanged. A document goes to
the candidate when it keeps at least `--min-retention` (default 0.95) of the
baseline's approved characters *and* needs fewer approved chunks — approved
chunks are translation requests, so that difference is the bill.

Outputs `books_backend_comparison.json` / `.csv` plus a corpus verdict and a
regression list (documents that lose text) to inspect before switching anything.
