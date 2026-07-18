# quick_pipeline

Translate domain-categorized English PDF documents into Persian with the
OpenAI Batch API. A port of the s2orc v1 translation pipeline with PDF
directories replacing parquet shards as the input source.

PostgreSQL is the durable source of truth: every chunk's state, translation,
and batch linkage lives in the database, so the daemon can be killed and
restarted at any point without losing data. Batch input files are kept on
disk, and every completed batch is appended incrementally to the output CSVs.

## Pipeline overview

```
input_root/<domain_dir>/**/*.pdf
        │  pdf_ingester: PyMuPDF extract → quarantine scanned → pysbd chunking
        v
documents + chunks (PENDING) in PostgreSQL  +  translate_chunks/doc_{id}.chunks.jsonl
        │  worker_approver: deterministic source gate (+ optional LLM approval)
        v
approved chunks
        │  worker_extractor: batch JSONL → upload → OpenAI Batch (24h window)
        v
api_batches (in flight)
        │  worker_syncer: poll → download output/error → apply results
        v
chunks.fa_text (DONE) ── postprocess ──> final_translations.csv (raw)
                                         preprocessed_translations.csv (cleaned)
```

- **Chunk identity**: a document's integer database id is its `corpus_id`.
  Batch `custom_id` and CSV `id` are `{document_id}:{chunk_idx}`.
- **CSV columns**: `id,en,fa,domain`.
- **Retries**: failed/errored chunks return to PENDING up to
  `max_chunk_retries` times, then are marked FAILED with the `fail_key`
  sentinel.
- **Domain caps**: `domain_clean_limits` soft-caps each taxonomy domain by its
  *cleaned* row count; capped domains stop being approved/submitted but
  in-flight work still drains.

## Requirements

- Python 3.11+ and [uv](https://docs.astral.sh/uv/)
- PostgreSQL (any recent version; tested against a local 16)
- OpenAI API key(s) with Batch API access

## Setup

```bash
git clone <this repo> && cd quick_pipeline
uv sync
```

Create the database:

```sql
CREATE DATABASE quick_pipeline_db;
```

Create `.env` (see `.env.example`):

```bash
POSTGRES_URL="postgresql+psycopg://USER:PASS@127.0.0.1:5432/quick_pipeline_db"
OPENAI_API_KEY_1=sk-...
OPENAI_API_KEY_2=sk-...
```

Tables are created automatically on first run.

### Input layout

Point `source.input_root` in `config.yaml` at a directory whose top-level
subdirectories are domain folders. PDFs may be nested arbitrarily below them:

```
thesis/
├── physics/
│   ├── 1342.pdf
│   └── more/deep/dirs/ok.pdf
├── mathematics/
└── computer_science/
```

Directory names are mapped to taxonomy domains **explicitly** by
`source.domain_dirs` in `config.yaml`. A top-level directory that is not
listed there is skipped (logged once per run). The mapped domain values must
match the top-level keys of `domains.json` exactly — `domain_clean_limits`,
the approval cap logic, and the exported `domain` column all use them.

## Configuration (`config.yaml`)

| Section | Key | Meaning |
|---|---|---|
| `source` | `input_root` | Root of the domain-categorized PDF tree. |
| | `min_chars_per_page` | Below this average, a PDF is quarantined as scanned (no OCR). |
| | `domain_dirs` | Explicit `dir_name: Taxonomy Domain` map. |
| `translate.llm` | `model`, `base_url`, `timeout`, `max_retries` | OpenAI client settings. |
| | `api_key_envs` | Ordered env-var names; each is one account in the rotation pool. |
| | `disabled_keys` | Keys blocked from **new** submissions (still poll their in-flight batches). |
| | `proxy` / `proxy_env` | Optional outbound proxy for all accounts. |
| `translate` | `max_chars` | Chunk size budget (pysbd sentence packing). |
| | `chunks_per_batch_file` | Max requests per Batch API file. |
| | `max_concurrent_batches` | Global cap on in-flight batches. |
| | `split_workers` | Process pool size for sentence splitting. |
| | `poll_workers`, `submit_workers` | Thread pool sizes. |
| | `min_poll_seconds`, `poll_interval_minutes` | Adaptive poll backoff floor/ceiling. |
| | `max_chunk_retries` | Attempts before a chunk is terminally FAILED. |
| | `domain_clean_limits` | Soft cap per domain by cleaned-row count; omit a domain for unlimited. |
| `translate.approval` | `source_gate.enabled` | Deterministic EN-only junk filter (thresholds from `preprocess_translations.yaml`). |
| | `llm.enabled`, `llm.config` | Optional semantic approval LLM (section name, e.g. `llm_a`). |
| | `batch_size`, `workers`, `max_per_cycle` | Approval throughput knobs. |
| `translate.postprocess` | `export_path` | Raw incremental CSV (every successful translation). |
| | `preprocessed_path` | Cleaned incremental CSV (rows that pass the preprocess filters). |
| | `preprocess_config` | Shared thresholds file, also used by the source gate. |

`preprocess_translations.yaml` holds all normalization/filter/dedup thresholds
used both by the pre-translation source gate and the post-translation cleaning
pass. Keep the two pipelines agreeing by editing only this file.

### Mathematics and LaTex training pairs

Equation-bearing prose is retained for translation fine-tuning. `pylatexenc`'s
LaTeX parser identifies structured TeX spans (`$...$`, `\(...\)`, `\[...\]`,
and common display environments); the target must contain the exact same raw
spans in the same order. Each cleaned row records `math_parse_status`,
`math_span_count`, and `math_match_status` for auditing.
Formula-only samples are rejected before translation, saving an API request;
they do not teach prose translation. The pipeline deliberately does **not**
infer or repair broken PDF/OCR notation. Parser failures are marked
`untrusted`, retained only when the surrounding prose passes ordinary quality
filters, and should be sampled during audit.

The cleaned CSV schema includes the three math-audit columns. After upgrading,
rebuild `preprocessed_translations.csv` from the database export before starting
the daemon; the incremental writer refuses to append metadata rows to the old
four-column file.

When generating synthetic translations, protect each recognized math span with
a placeholder, translate only the prose, then restore the original span before
writing the final training pair. Store the restored TeX—not placeholders—in the
fine-tuning dataset.

The batch request currently sends parsed spans as `protected_math` alongside
the untouched source text and instructs the translator to copy them exactly;
the post-translation parser verifies that promise. It does not replace source
math with placeholders in transit, so malformed PDF/OCR notation remains
verbatim rather than being reconstructed.

### Reapproving chunks rejected by an older gate

Use the read-only scan first. It finds only PENDING chunks with `approved=false`
that now pass the current source gate:

```bash
uv run python reapprove_rejected_chunks.py
```

After reviewing its counts and sample IDs, reset those candidates for the
normal approver (which reruns the current gate and optional approval LLM):

```bash
uv run python reapprove_rejected_chunks.py --apply
```

## Running

### Local math-protection self-test

Run the built-in contract check before enabling math-safe translation or after
updating its dependencies:

```bash
uv run python math_protection_dryrun.py --self-test
```

It uses only representative in-memory fixtures and makes no writes or network
calls. The grouped report ends in `PASS` only when every masking, validation,
and exact mask-to-restore round trip succeeds; any `FAIL` has a nonzero exit
status and includes bounded fixture identifiers and stable reason keys.

### Read-only chunk-cache audit

Audit a bounded sample of retained source chunks without starting the daemon,
opening a database connection, changing cache files, or making network calls:

```bash
uv run python math_protection_dryrun.py --chunks-dir translate_chunks --limit 1000
```

`--limit` is required and must be positive. The report gives requested and
examined counts, grouped protection/parse outcomes, protected-span and exact
round-trip totals, and only bounded cache identifiers for failures. It exits
nonzero for inaccessible or malformed cache input, no examined chunks, or any
round-trip mismatch.

Math protection covers only recognized literal TeX in extracted chunk text. It
cannot reconstruct rendered equations from a compiled PDF, and it does not
guarantee safety for equations that the literal-TeX recognizer cannot identify.

Before first running a checkout upgraded to source-level deduplication, migrate
and backfill the existing database. New installations need no extra step:

```bash
uv run python migrate_source_hash.py
```

Before enabling math-safe translation on an existing database, install the
durable request envelope. The migration is idempotent:

```bash
uv run python migrate_translation_requests.py
```

To pause or reverse rollout, disable `translate.math_protection.enabled` and
restart the daemon. Do not run the down migration for feature disablement:
existing protected batches still need their durable manifests to synchronize.
For an explicit schema rollback after all protected work has drained, run
`uv run python migrate_translation_requests.py --down`.

The daemon translates one canonical normalized-English source at a time.
Identical approved chunks wait for that request, receive its completed Persian
text, and are exported normally without another API request.

User-facing CSV exports are UTF-8 with BOM so Windows Excel recognizes Persian
text correctly when opening files directly. Existing CSVs need to be rebuilt;
alternatively import them in Excel using **Data → From Text/CSV** and select
**UTF-8 (65001)**.

```bash
uv run python main.py            # full daemon: ingest + approve + submit + poll
uv run python main.py --once     # single inline cycle, then exit (smoke test)
uv run python main.py --poll-only  # drain in-flight batches, submit nothing
```

Daemon behavior:

- Ingester and approver run as background threads; the main loop polls,
  syncs, and submits.
- Poll interval backs off from `min_poll_seconds` up to
  `poll_interval_minutes` when idle, resets while batches are active.
- When every account is rate-limited for the day and nothing is in flight,
  the daemon sleeps until UTC midnight.
- On startup, chunks stranded in SUBMITTING by a crash are recovered to
  PENDING automatically.

Logs: console + rotating `logs/quick_pipeline.log` (10 MB × 10).

Run exactly **one** daemon per database. Nothing enforces single-daemon
operation; two submitters would double-submit the same chunks.

### Deploying as a service (systemd example)

```ini
[Unit]
Description=quick_pipeline translation daemon
After=network-online.target postgresql.service

[Service]
WorkingDirectory=/opt/quick_pipeline
ExecStart=/opt/quick_pipeline/.venv/bin/python main.py
Restart=on-failure
RestartSec=30

[Install]
WantedBy=multi-user.target
```

Killing the daemon at any point is safe; see Data safety below.

## Outputs

| File | What |
|---|---|
| `final_translations.csv` | Raw incremental export; one row per successfully translated chunk. |
| `preprocessed_translations.csv` | Cleaned subset (preprocess filters + dedup applied per batch). |
| `translate_batches/*.jsonl` | Every submitted Batch API input file, kept permanently. |
| `translate_chunks/doc_{id}.chunks.jsonl` | Per-document English chunk cache, kept permanently. |
| `translate_fails.jsonl` | Terminally failed chunk report (append-only). |

Rebuild the full CSV from the database at any time (the incremental CSVs are
conveniences; PostgreSQL is authoritative):

```bash
uv run python export_translations.py my_export.csv
```

Prints per-domain counts on completion.

## Monitoring

Each loop iteration logs a stats line:

```
STATS | chunks: pending=567 submitting=0 submitted=512 done=0 failed=0 | approval: unevaluated=0 approved=512 rejected=55
```

Useful SQL:

```sql
-- Chunk state funnel
SELECT status, count(*) FROM chunks GROUP BY status;

-- Documents by state and domain
SELECT domain, status, count(*) FROM documents GROUP BY domain, status;

-- Quarantined PDFs and why
SELECT rel_path, quarantine_reason FROM documents WHERE status = 'QUARANTINED';

-- In-flight batches
SELECT api_batch_id, env_key, status, created_at FROM api_batches
WHERE status IN ('VALIDATING','IN_PROGRESS','FINALIZING');

-- Cleaned rows per domain (what domain_clean_limits compares against)
SELECT domain, count FROM dataset_metrics WHERE dataset = 'clean';
```

## Data safety model

- **No deletion**: done chunks keep `fa_text` in the database forever; batch
  input files and chunk caches are never removed.
- **Submission atomicity**: chunks are locked PENDING→SUBMITTING
  (`FOR UPDATE SKIP LOCKED`), moved to SUBMITTED only after the OpenAI batch
  is created, and rolled back to PENDING if any step fails.
- **Crash recovery**: startup resets stranded SUBMITTING chunks; batches
  already created on OpenAI keep being polled by id.
- **Silently dropped results**: chunks a completed batch never answered are
  reverted to PENDING (attempt counted).
- **Postprocess isolation**: a CSV/postprocess failure never rolls back the
  database commit of downloaded translations — they are re-exportable via
  `export_translations.py`.

## Operational notes

- **Scanned PDFs** are quarantined, not OCRed. To retry one after fixing the
  source file: `DELETE FROM documents WHERE rel_path = '...' AND status =
  'QUARANTINED';` — it will be re-ingested on the next cycle.
- **New PDFs** can be dropped into the input tree at any time; the ingester
  discovers them by relative path. Replacing an already-ingested file's
  *content* is not detected (identity is `rel_path`); add it under a new name
  instead.
- **Adding a domain directory**: add the mapping to `source.domain_dirs`
  (and optionally a cap in `domain_clean_limits`), restart.
- **Disabling a leaked/exhausted key**: add its env name to
  `llm.disabled_keys`; it stops submitting but continues polling its own
  in-flight batches.
- **Config changes** require a daemon restart; nothing hot-reloads.

## Development

```bash
uv run pytest -q
```

Tests cover PDF extraction, domain-directory discovery/mapping,
quarantine of text-less PDFs, idempotent ingestion, chunking bounds, and
custom-id round-trips. Design spec:
`docs/superpowers/specs/2026-07-17-pdf-translation-pipeline-design.md`.
