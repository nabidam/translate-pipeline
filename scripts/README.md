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

## Live Pipeline Status Monitor

`watch_pipeline.py` provides a live, interactive Rich terminal UI dashboard for monitoring the pipeline in real-time.

### Features
- **Chunk Approval breakdown**: Total chunks, approved, rejected, pending evaluation, approval rate %.
- **Pipeline Execution lifecycle**: Pending queue, Submitting, Submitted in-flight, Done (translated), Failed.
- **Batch API & Spend Guard**: Active submitted OpenAI batches, in-flight translation requests, spend safety status.
- **Output Artifacts**: Live row counts and sizes of `final_translations.csv` and `preprocessed_translations.csv`.
- **Domain Distribution**: Table with domain-level chunk volume, approved, rejected, pending eval, and translated counts.
- **Document Ingestion & Quarantine**: Active docs, completed docs, quarantined docs, and top quarantine causes.
- **Throughput & Velocity**: Chunks evaluated per second/minute and estimated time to completion (ETA).
- **Process Health**: Daemon PID, CPU, Memory, and Uptime.

### Usage

```bash
# Real-time interactive dashboard (refreshes every 3s):
uv run python scripts/watch_pipeline.py

# Single-shot report (print once and exit):
uv run python scripts/watch_pipeline.py --once

# Custom refresh interval:
uv run python scripts/watch_pipeline.py --interval 5.0
```

## Check Ingestion Health & Deduplication Audit

`check_ingestion_health.py` provides deep diagnostic inspection of running processes, database deduplication integrity, disk vs DB ingestion status, and OpenAI spend protection.

```bash
# Snapshot report:
uv run python scripts/check_ingestion_health.py

# Continuous live monitoring:
uv run python scripts/check_ingestion_health.py --watch
```

