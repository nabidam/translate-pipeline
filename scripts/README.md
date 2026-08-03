# Operations scripts

## Postprocess a standalone CSV/TSV file

`postprocess_file.py` applies the pipeline's postprocessing rules to any
delimited file, without a database, the pipeline output paths, or the
timestamped naming scheme. Use it for corpora that arrive from outside the
pipeline: vendor exports, scraped parallel data, hand-edited samples.

The rules are not reimplemented: the script imports `preprocess_translations`
and drives its normalizer, filter chain and deduplicator directly, so a row this
script accepts is a row the pipeline accepts. Only the I/O differs — any
delimiter in, any delimiter out, headerless input supported.

```bash
uv run python scripts/postprocess_file.py raw.tsv clean.csv
uv run python scripts/postprocess_file.py in.csv out.tsv \
  --rejects rejected.tsv --report report.json
```

Delimiters are inferred from the file extensions (`.tsv`/`.tab`/`.txt` → tab,
everything else → comma). Override either side with `--input-delimiter` /
`--output-delimiter`, which accept `tab`, `comma`, or a literal character.

### Input columns

A header row is mapped through the pipeline's alias table, so `english`,
`source`, `target_text`, `field` and friends resolve to `id`, `en`, `fa`,
`domain`. Only `en` and `fa` must be present; a missing `id` is generated from
the source line number (`--id-prefix`, default `row`) and a missing `domain`
falls back to `--domain` (default `unknown`). Generated ids are stable across
runs, so a later dataset split can exclude rows by id.

For a headerless file such as the Shenasa `English<TAB>Persian` dump, state the
positional order:

```bash
uv run python scripts/postprocess_file.py shenasa.tsv clean.tsv \
  --no-header --columns en,fa --domain general --id-prefix shenasa
```

### Outputs

Accepted rows are written to the output path with the pipeline's columns:

```text
id,en,fa,domain,math_parse_status,math_span_count,math_match_status
```

Pass `--no-math-columns` for a plain `id,en,fa,domain` file. `--rejects` writes
every discarded row with a leading `reason` column (`digit_dominated`,
`duplicate_exact_pair`, `reference_like`, …) — the fastest way to see whether a
threshold is wrong for your corpus. `--report` writes the same JSON statistics
report the pipeline produces. Summary tables print to the terminal unless
`--quiet`.

Rules come from the repository `preprocess_translations.yaml` by default; point
`--config` at a copy to try different thresholds without touching the pipeline's
own config.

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

A document is skipped on re-run only when its report matches the file's current
sha256 and the configured extractor, so resuming is safe but pointing two
backends at one out-dir re-runs everything — keep one out-dir per backend.
Cached `error` reports always re-run (they are usually environmental); cached
`timeout` / `stalled` reports are terminal unless `--retry-failed`.

Runaway documents are bounded twice: `--doc-timeout` (default 1800s) aborts one
document from inside its worker, and `--stall-timeout` (default 3600s) kills the
pool when nothing completes for that long, so one pathological PDF cannot hold a
finished corpus hostage — the summary is still written, with the abandoned
documents recorded.

Check first: `quarantined`, `timeouts`, `unmapped_directories` (a directory absent from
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
