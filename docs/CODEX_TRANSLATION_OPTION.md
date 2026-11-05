# OpenAI Codex CLI Translation Option

## 1. Overview

`quick_pipeline` supports two translation backends:
1. **`batch`** (default): Asynchronous batch processing targeting the OpenAI Batch API (`/v1/chat/completions`) using multi-account rotation and scheduled polling.
2. **`codex`**: Synchronous per-chunk translation executing OpenAI's **Codex CLI** (`codex exec`) with **GPT-6 Luna**, reasoning effort control (`off`/`none` or `low`), and outbound proxy routing.

This document describes how the Codex CLI translation option works, how to configure it, how OpenAI's GPT-6 Luna is queried and controlled, and how to verify it with tests and live canary runs.

---

## 2. OpenAI Codex CLI Execution Architecture

### 2.1 Command Line Contract

Codex translation is executed non-interactively using `codex exec` via Python subprocess:

```bash
codex exec \
  --json \
  --ephemeral \
  -s read-only \
  --skip-git-repo-check \
  -m gpt-6-luna \
  -c 'model_reasoning_effort="none"' \
  --output-schema /path/to/schema.json \
  -o /path/to/last_message.txt \
  -
```

Key execution options:
- **`--json`**: Emits JSONL telemetry and events to `stdout` including `turn.completed` token usage (`input_tokens`, `output_tokens`, `reasoning_output_tokens`).
- **`--ephemeral`**: Prevents persistent session rollouts and database growth on disk (`~/.codex/sessions`).
- **`-s read-only`**: Enforces strict read-only sandbox mode, preventing any tool-assisted modifications.
- **`--skip-git-repo-check`**: Allows running safely in any working directory.
- **`-m gpt-6-luna`**: Targets OpenAI's GPT-6 Luna model.
- **`-c 'model_reasoning_effort="<effort>"'`**: Controls reasoning effort on the OpenAI model provider.
- **`--output-schema <file>`**: Enforces OpenAI structured output compliance directly at generation time.
- **`-o <file>`**: Directs the agent's final text message to an isolated output file, avoiding any terminal noise or hook output.
- **`-` (stdin)**: Streams the translation system prompt and JSON payload (`{"target": ...}`) securely into Codex CLI.

### 2.2 Reasoning Effort Mapping

The OpenAI API supports specific reasoning effort keywords:
`'none'`, `'minimal'`, `'low'`, `'medium'`, `'high'`, `'xhigh'`, and `'max'`.

Passing `'off'` directly to OpenAI API results in an error:
`"Invalid response.create payload: Invalid value: 'off'. Supported values are: 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', and 'max'."`

Our adapter (`codex_translator.map_reasoning_effort`) normalizes configuration values:
- `"off"`, `"none"`, `"0"`, `"false"`, or `"disabled"` $\rightarrow$ `"none"` (disables reasoning tokens, `reasoning_output_tokens: 0`).
- `"low"` $\rightarrow$ `"low"` (light, fast reasoning).
- `"minimal"`, `"medium"`, `"high"`, `"xhigh"`, `"max"` $\rightarrow$ passed through directly.

### 2.3 Authentication and Outbound Proxy

- **Authentication**: When `codex` executes, it automatically utilizes the active local user account stored in `~/.codex/auth.json`. Dedicated `OPENAI_API_KEY_*` variables in `.env` are not required for Codex mode.
- **Proxy**: All network requests routed through Codex CLI inherit standard proxy environment variables:
  - `HTTP_PROXY="http://127.0.0.1:10808"`
  - `HTTPS_PROXY="http://127.0.0.1:10808"`
  - `ALL_PROXY="http://127.0.0.1:10808"`

The proxy address is configurable in `config.yaml` (`translate.codex.proxy`).

---

## 3. Configuration

In [`config.yaml`](../config.yaml):

```yaml
translate:
  # Select execution backend: 'batch' (default) or 'codex'
  backend: codex

  # Codex CLI configuration
  codex:
    model: gpt-6-luna
    reasoning_effort: low        # 'off' / 'none' (disabled) or 'low'
    proxy: "http://127.0.0.1:10808"
    bin_path: codex              # path or binary name
    timeout: 120                 # per-chunk timeout in seconds
    max_retries: 3               # attempts on transient errors
    workers: 2                   # concurrent translation threads
    batch_size: 50               # chunks locked per cycle

  # Math protection, prompts, domain limits, and postprocessing remain active:
  math_protection:
    enabled: true
    contract_version: 1
```

> [!NOTE]
> When `backend: batch` is active (or if omitted), the entire pipeline operates with the traditional OpenAI Batch API and multi-account keys. No existing behavior is altered.

---

## 4. Pipeline Integration & Deduplication Lifecycle

When running under `backend: codex`:
1. **Pending Chunks Locked**: Up to `translate.codex.batch_size` approved chunks are locked.
2. **Completed Identical Sources Reused**: Chunks matching an already-completed `source_hash` in PostgreSQL are validated and immediately marked `DONE` without LLM calls.
3. **Canonical In-Flight Deduplication**: Chunks sharing identical source text within the cycle are deduplicated: only one chunk is sent to Codex CLI, and waiting duplicate chunks are updated upon successful validation.
4. **Math Protection**:
   - Source is masked into `__QP_MATH_*__` placeholders before prompt generation.
   - Restored Persian text is verified byte-for-byte against the durable manifest before committing.
5. **Direct Persistence**: Chunks transition from `SUBMITTING` $\rightarrow$ `DONE` (or `FAILED` if retries exceed threshold) and are passed to [`translation_postprocess.py`](../translation_postprocess.py).
6. **Document Completion**: [`SyncerWorker.mark_completed_documents`](../worker_syncer.py) automatically marks documents `COMPLETED` when all chunks reach a terminal state.

---

## 5. Live Canary Run

A dedicated canary evaluation script is provided at [`scripts/codex_translation_canary.py`](../scripts/codex_translation_canary.py).

### 5.1 Running the Canary

```bash
# Evaluate with effort low (default)
uv run python scripts/codex_translation_canary.py --model gpt-6-luna --effort low --workers 2

# Evaluate with effort off (none)
uv run python scripts/codex_translation_canary.py --model gpt-6-luna --effort off --workers 2

# Evaluate custom PDFs
uv run python scripts/codex_translation_canary.py --pdf-dir /home/dev/projects/scraper/data/pdfs/physics --limit 10
```

### 5.2 Canary Output & Metrics

The canary performs end-to-end evaluation:
- Real chunk selection (Russian prose, Russian with Math formulas, short headings, English control).
- Math protection masking & exact byte-for-byte restoration.
- Arabic/Persian character ratio calculation.
- Full replay of downstream postprocessing filters (`preprocess_translations.py`).
- CSV export saved to `scripts/out/codex_canary_<timestamp>.csv`.

Verified live test results on 4 representative academic chunks:
- **Math formula restoration**: 100% byte-for-byte exactness.
- **Latency**: ~8–12 seconds per chunk with 2 concurrent workers.
- **Postprocess pass rate**: 4/4 (100% acceptance, 0 rejections).

---

## 6. Test Suite

Run unit and integration tests:

```bash
# Run codex translator tests
uv run pytest tests/test_codex_translator.py

# Run full project test suite
uv run pytest -q
```
