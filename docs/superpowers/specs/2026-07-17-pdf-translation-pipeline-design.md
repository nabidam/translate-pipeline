# quick_pipeline — PDF Translation Pipeline (Design Spec)

**Date:** 2026-07-17  
**Status:** Approved  
**Scope:** Refactor of s2orc v1 translation pipeline

## GOAL

Refactor the s2orc v1 translation pipeline to replace parquet-shard input with domain-categorized PDF directories (e.g., `thesis/physics`). Translate English academic text to Persian via the OpenAI Batch API. Target quick deployment by reusing proven v1 modules. Guarantee no data loss (especially API batch data). Maintain memory efficiency.

## DECISIONS (User-Approved)

- **Domain mapping:** Explicit `dir→domain` map in `config.yaml` (10 top-level domains from `domains.json`). Unknown directories skipped with log entry.
- **Document identity:** `corpus_id` = integer ID of a `documents` Postgres row (path + SHA256 stored for provenance). CSV ID format: `{document_id}:{chunk_idx}`.
- **Scanned PDFs:** Quarantine documents with no text layer; no OCR applied.
- **Postgres durability:** `fa_text` stays in chunks table permanently. Outputs are incremental CSVs (`final_translations.csv` raw + `preprocessed_translations.csv` cleaned via `preprocess_translations.yaml`). `export_translations.py` rebuilds CSVs from DB on demand. Columns: `id,en,fa,domain`.
- **Input root:** The s2orc repo's `thesis/` directory.

## ARCHITECTURE (Flat Repo, v1-Style)

### Core Modules

**pdf_ingester.py** (NEW)
- Scans `input_root/<domain_dir>/**/*.pdf`
- Detects new files (rel_path not in DB) → compute SHA256
- PyMuPDF text extraction → quarantine if below `min_chars_per_page`
- Chunk splitting: pysbd, max_chars 4000, process pool
- Per-document chunk cache: `translate_chunks/doc_{id}.chunks.jsonl`
- Inserts PENDING chunk rows with domain

**models.py**
- `Document(id, rel_path unique, sha256, domain, status, quarantine_reason, page_count)`
- `Chunk(document_id, chunk_idx, domain, status, approved, attempts, fa_text, batch_id)`
- `APIBatch`, `DatasetMetric` (adapted from v1)

**db_manager.py**
- Ported from v1
- `lock_pending_chunks` with SKIP LOCKED two-phase (fresh/retry)
- `reset_submitting_chunks` recovery (releases SUBMITTING chunks *and* abandons
  the unlinked PREPARED requests a killed extractor left behind, or the chunk
  comes back PENDING and can never be prepared again)
- `status_snapshot`

**worker_approver.py**
- Ported from v1
- Deterministic source gate (`source_gate.py`, thresholds from `preprocess_translations.yaml`)
- Optional LLM approval

**worker_extractor.py**
- Ported from v1
- Builds batch JSONL (`chunks_per_batch_file`)
- Multi-account key pool with `disabled_keys` + proxy
- Uploads to OpenAI, creates batch, records `APIBatch`
- Batch input files retained forever in `translate_batches/`

**worker_syncer.py**
- Ported from v1 (minus parquet write-back)
- Polls active batches concurrently
- Downloads output/error files
- Applies results (retry up to `max_chunk_retries`, orphan revert)
- Marks documents completed when all chunks terminal
- Hands records to `translation_postprocess.py` (appends raw + cleaned CSVs, updates metrics)

**domain_limits.py**
- Soft caps per domain from `translate.domain_clean_limits`
- Based on clean `dataset_metrics` counts

**main.py**
- Daemon loop identical to v1
- Flags: `--once`, `--poll-only`
- Ingester + approver background threads
- Adaptive poll backoff
- Account-exhaustion sleep to UTC midnight

### Verbatim-Ported Modules

`translate_batch.py`, `translate_accounts.py`, `translate_text.py`, `source_gate.py`, `preprocess_translations.py`, `translation_postprocess.py`, `preprocess_translations.yaml`, `domains.json`

(`chunk_cache.py` is ported with one change: `cache_path` takes a document id
and returns `doc_{id}.chunks.jsonl` instead of deriving from a parquet name.)

## CONFIG

**config.yaml** preserves all v1 `translate.*` keys:
- `llm`: `api_key_envs`, `disabled_keys`, `proxy`
- `max_chars`, `chunks_per_batch_file`, `domain_clean_limits`, `max_concurrent_batches`
- `poll`/`submit` worker counts, poll intervals
- `max_chunk_retries`, approval (source_gate), fail_key, postprocess

**New section `source`:**
```yaml
source:
  input_root: "/path/to/thesis"
  min_chars_per_page: 100
  domain_dirs:
    physics: Physics
    # ... (10 top-level domains)
```

**Removed:** `shards_dir`, `sync_min_completed_rows`, `max_cached_shards`

## DATA SAFETY

- Postgres is source of truth
- Batch input JSONL retained indefinitely; batch results are committed straight to Postgres (re-exportable at any time)
- SUBMITTING recovery at startup
- Failed submissions roll chunks back to PENDING
- Postprocess failure never fails DB commit

## DB SETUP (Operator)

```sql
CREATE DATABASE quick_pipeline_db;
```

Set `POSTGRES_URL` env var in `.env`

## TESTING

- Unit tests: PDF extraction, domain mapping, `custom_id` round-trip, ingest idempotency
- Smoke run: `python main.py --once` over `thesis/physics` sample
