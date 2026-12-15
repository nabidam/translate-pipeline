# Math-Safe Scientific Translation Architecture

## 1. Architecture objective

Extend the existing single-process PDF-to-Persian daemon with a deterministic safety boundary around literal TeX. A protected request is masked before provider submission, paired with an immutable durable manifest, validated before restoration, restored byte-for-byte, and only then allowed to become `DONE` or enter exports. Cached and source-hash fan-out candidates cross the same raw-math boundary before reuse.

This is an in-place extension. It keeps the flat Python repository, worker lifecycle, OpenAI Batch API, PostgreSQL truth, retained JSONL artifacts, CSV outputs, and one-daemon operating model. It introduces one focused domain module and one audit table; it does not introduce a service, queue, dashboard, parser replacement, or second execution runtime.

## 2. Concrete stack commitment

| Concern | Committed choice |
|---|---|
| Runtime | CPython 3.11 |
| Packaging and lockfile | `uv`, `pyproject.toml`, and `uv.lock` |
| Application shape | Existing single-process daemon with background ingester/approver threads and polling/submission loop |
| CLI | Python `argparse` |
| Persistence | PostgreSQL 16 through SQLAlchemy 2.x and psycopg 3 |
| Durable manifest encoding | Canonical UTF-8 JSON stored as PostgreSQL `TEXT`; manifest fields are not queried independently |
| TeX recognition | Existing `pylatexenc==2.10` behavior plus the project’s conservative delimiter scanner |
| Provider | OpenAI Batch API targeting `/v1/chat/completions` (`backend: batch`), OpenAI Codex CLI with GPT-6 Luna (`backend: codex`), or synchronous OpenAI-compatible chat completions (`backend: normal`) |
| Provider client | Existing OpenAI Python SDK (`batch`, `normal`) and `codex exec` non-interactive CLI adapter (`codex`) |
| Configuration | Existing YAML configuration plus environment-held secrets |
| Operator output | Existing Python logging for S1; deterministic line-oriented stdout reports for S2/S3 |
| Domain unit harness | `pytest>=8` plus Hypothesis state/property generation |
| Persistence/service integration harness | `pytest` with the existing in-memory SQLite `FakeDB`, temporary directories, and portable SQLAlchemy mappings |
| Provider adapter harness | `pytest` with `FakeOpenAIMessageBatch`, an in-process fake that validates JSONL request lines and emits ordered or out-of-order output/error lines |
| End-to-end journey harness | `pytest` running the real extractor/syncer/protection modules against `FakeDB`, temporary retained artifacts, and `FakeOpenAIMessageBatch`; no network and no live database |
| Final verification | One `uv run pytest -q` invocation, both read-only dry-run commands, and `git diff --check` |

Hypothesis is the only added development dependency. No runtime dependency is added for the protection feature.

## 3. System overview

```text
raw chunk-cache text
        |
        v
approval/source gate
        |
        v
Math Protection Core
  discover -> mask -> immutable manifest
        |                 |
        |                 v
        |       translation_requests (PostgreSQL)
        v
Batch Request Adapter -> retained input JSONL -> OpenAI Batch API
                                                |
                                                v
Syncer <- retained/downloaded output JSONL <- poll/download adapter
  |
  +-> protected result: validate placeholders -> restore -> verify
  |
  +-> legacy result: strict source/target raw-math validation
  |
  +-> plain/disabled result: established result path
  |
  v
candidate Persian text
  |
  +-> canonical chunk: persist DONE
  |
  +-> each source-hash duplicate: raw-source reuse validation -> persist or leave pending
  |
  v
existing postprocess/export lifecycle
```

The local application exposes no HTTP API. Its product contract is a set of typed internal domain operations, durable state transitions, CLI reports, and the versioned external provider wire contract in section 9.

## 4. Module responsibilities and boundaries

### 4.1 `math_protection.py` — pure domain core

Owns all math-specific logic:

- discover parser-valid and confidently delimited literal TeX from raw source;
- classify the parse/protection outcome;
- generate collision-free deterministic placeholders;
- construct and serialize manifest version 1;
- validate manifest structure;
- validate protected provider output with fixed reason precedence;
- restore a validated response;
- verify restored span bytes and sequence;
- validate legacy or cached restored Persian text against current raw source;
- classify formula-only content using the same discovered spans.

Boundary rules:

- Pure functions only: no database, files, configuration loading, logging, network, or provider SDK.
- Accept and return Unicode strings; exactness means equality of their UTF-8 byte encoding.
- Never normalize raw spans.
- Never log or format raw content.
- The module returns structured values and reason keys; callers decide persistence and retry.

### 4.2 `models.py` and migration — durable request envelope

Own:

- the `TranslationRequest` mapping;
- its relationship to one chunk and optionally one submitted API batch;
- immutable contract fields;
- request lifecycle, validation reason, and timestamps.

The row is created and committed before the corresponding provider input file is uploaded. The request-time manifest is never reconstructed during synchronization.

### 4.3 `translate_batch.py` — provider request/response adapter

Own:

- current batch request-line shape;
- translation response schema;
- prompt construction;
- `custom_id` construction/parsing;
- serialization of masked target text;
- extraction of a candidate Persian string from provider output;
- provider retry categorization already used by workers.

It calls `math_protection` to build a request payload but does not implement span logic. A protected user payload contains only `target` with masked prose and `math_contract_version`; it does not contain raw spans or the manifest.

### 4.4 `worker_extractor.py` — preparation, reuse gate, and submission

Own:

1. lock approved pending chunks through the existing DB manager;
2. load raw source once from chunk cache;
3. check completed source-hash candidates;
4. validate each candidate against that chunk’s current raw source before reuse;
5. build one canonical provider request for remaining identical sources;
6. create one immutable `TranslationRequest` per actual provider request;
7. commit prepared request rows before upload;
8. write and retain the batch JSONL;
9. upload and create the OpenAI batch;
10. atomically link the returned `APIBatch`, prepared request rows, and submitted chunks;
11. return waiting duplicates to `PENDING` until the canonical result is valid.

It does not inspect placeholder counts or restore provider output.

### 4.5 `worker_syncer.py` — correlation, validation, restoration, and disposition

Own:

1. poll each durable API batch;
2. download output/error content;
3. correlate each line by `(local batch id, custom_id)`, never file order;
4. select result path:
   - `protected`: require the exact request row and manifest;
   - `plain`: use the established result behavior;
   - no request row: classify as legacy and inspect current raw source;
5. validate and restore protected results;
6. strictly validate legacy math results;
7. persist accepted restored Persian text and request outcome in one transaction;
8. route rejected/provider-error results through existing bounded attempts;
9. validate a canonical accepted Persian result separately against every waiting duplicate’s current raw source before fan-out;
10. leave an invalid duplicate `PENDING` for its own protected canonical request;
11. preserve per-line failure isolation and existing postprocess handoff.

The syncer never reconstructs a protected manifest from chunk-cache text.

### 4.6 `source_gate.py` and `worker_approver.py` — consistent formula-only policy

Both use `math_protection.discover` and its source-with-spans-removed prose count. The deterministic source gate remains authoritative when enabled. The optional LLM approval prompt describes the same rule but cannot override a deterministic formula-only rejection.

### 4.7 `math_protection_dryrun.py` — read-only S2/S3 adapter

Own:

- mutually exclusive `--self-test` and `--chunks-dir` modes;
- a required positive limit for cache scans;
- built-in fixture enumeration;
- bounded streaming read of chunk-cache JSONL;
- aggregate outcome counts and bounded failure identifiers;
- stable line-oriented reports and exit status.

It imports only the pure protection core, argument parsing, JSON reading, hashing, and report formatting. It does not import database managers, worker modules, dotenv, OpenAI, HTTP clients, or writable artifact helpers. It opens cache files read-only and never opens its own report file.

### 4.8 `codex_translator.py` — per-chunk Codex execution adapter

Own:

- synchronous per-chunk non-batch translation execution via `codex exec`;
- OpenAI model targeting (`gpt-6-luna`) and reasoning effort normalization (`off`/`none` -> `none`, `low` -> `low`);
- outbound proxy configuration via process environment (`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`);
- read-only sandbox enforcement (`-s read-only --skip-git-repo-check --ephemeral`);
- strict JSON schema enforcement via `--output-schema` and direct file extraction via `-o`;
- math protection placeholder masking and byte-for-byte span restoration before committing;
- bounded retries on transient errors and thread pool execution (`translate_many`).

### 4.9 `normal_translator.py` — synchronous OpenAI-compatible adapter

Own:

- synchronous per-chunk execution through `chat.completions.create`;
- request bodies byte-compatible with the batch JSONL line's `body` (model,
  temperature 0, strict `fa` JSON schema, system/user messages);
- protected request shape (`__QP_MATH_*__` placeholders plus
  `math_contract_version: 1`) and manifest-backed validation/restoration;
- bounded retries from `translate_batch.with_api_retry` and thread-pool
  execution (`translate_many`) up to `translate.normal.workers`.

It is selected by `translate.backend: normal` and uses `translate.llm` for
`base_url`, model, keys, and retries. It intentionally creates no
`api_batches`/`translation_requests` rows: there is no provider batch identity
to poll. `worker_extractor` keeps an audit JSONL of the prepared lines under
`translate_batches/` and applies the same canonical-deduplication and
chunk-attempt rules as the Codex backend.

### 4.10 Existing modules unchanged in responsibility

- `db_manager.py`: row locking and sessions.
- `chunk_cache.py`: read existing raw chunk text.
- `translation_postprocess.py`: raw/clean CSV handoff after `DONE`.
- `preprocess_translations.py`: downstream pair audit; it consumes restored text and remains defense in depth, not the acceptance boundary.
- `main.py`: lifecycle, feature-state startup log, worker orchestration, and existing status output.

## 5. Domain contracts

### 5.1 Manifest v1

Canonical JSON object:

```json
{
  "version": 1,
  "strategy": "literal_tex_v1",
  "source_sha256": "64 lowercase hex characters",
  "masked_sha256": "64 lowercase hex characters",
  "namespace": "16 lowercase hex characters",
  "parse_status": "none|parsed|mixed|delimited_untrusted",
  "spans": [
    {
      "ordinal": 0,
      "placeholder": "__QP_MATH_<namespace>_0000__",
      "raw": "\\(x = 1\\)",
      "start": 14,
      "end": 23,
      "confidence": "parsed|confident_delimited"
    }
  ]
}
```

Invariants:

- UTF-8 JSON uses sorted keys and compact separators for a canonical serialized value.
- `source_sha256` hashes the exact raw source UTF-8 bytes.
- `masked_sha256` hashes the exact masked target UTF-8 bytes.
- `namespace` is the first 16 hexadecimal characters of `SHA-256("qp-math-v1\0" + raw_source)`. If any generated placeholder occurs in raw source, append `\0<counter>` before hashing and select the lowest nonnegative counter whose entire placeholder set is absent.
- Each ordinal is contiguous from zero.
- `start:end` slices the raw source to exactly `raw`.
- Spans are non-overlapping and strictly ordered.
- Every placeholder is unique and absent from raw source.
- `spans` may be empty only for a `plain` request.
- Manifest raw fields are inserted once and never updated.

### 5.2 Mask contract

`mask(raw_source) -> MaskResult`

```text
MaskResult
  mode: "plain" | "protected"
  masked_text: str
  manifest: ManifestV1 | null
```

- Plain input returns the unchanged raw string and no manifest.
- Protected input replaces source slices from end to start so offsets remain source-relative.
- Text outside selected spans remains byte-identical.

### 5.3 Protected validation contract

`validate_protected(candidate_fa, manifest) -> ValidationResult`

```text
ValidationResult
  accepted: bool
  reason: stable reason key | null
  expected_count: int
  observed_count: int
```

Fixed rejection precedence:

1. `manifest_missing`
2. `manifest_corrupt`
3. `placeholder_unknown`
4. `placeholder_altered`
5. `placeholder_missing`
6. `placeholder_duplicate`
7. `placeholder_reordered`
8. `target_tex_invented`
9. `restoration_mismatch`

The validator scans the unmodified candidate string once, recognizes only the exact v1 placeholder grammar for unknown/altered checks, verifies each expected token’s count and sequence, and runs the same literal-TeX discovery over candidate text with placeholders removed. Any discovered target TeX before restoration yields `target_tex_invented`.

### 5.4 Restore contract

`restore(validated_candidate_fa, manifest) -> restored_fa`

- Callable only after accepted protected validation.
- Replaces exact placeholders with exact `raw` values.
- Re-discovers spans in restored output and compares the ordered raw sequence to the manifest.
- Any mismatch returns `restoration_mismatch`; partial output is discarded.

### 5.5 Legacy and reuse contract

`validate_restored_candidate(raw_source, candidate_fa) -> ValidationResult`

- Discover raw source spans with the v1 recognizer.
- Discover candidate spans with the same recognizer.
- Accept only when the ordered candidate raw-span list equals the ordered source raw-span list byte-for-byte.
- Extra, missing, changed, duplicated, or reordered target spans reject the candidate.
- When the source has no recognized spans, return accepted and preserve the established path.
- Legacy rejection reason is `legacy_raw_math_mismatch`.
- Cached/fan-out rejection reason is `reuse_raw_math_mismatch`.

No placeholder restoration occurs on legacy, cached, or fan-out candidates because those candidates are expected to contain restored raw math.

## 6. Data model and schema

### 6.1 Existing entities

- `documents`: PDF provenance and lifecycle.
- `chunks`: source position, approval, attempts, source hash, provider batch linkage, Persian result, and lifecycle.
- `api_batches`: OpenAI batch identity, account, file IDs, and lifecycle.
- `dataset_metrics`: durable export counts.

### 6.2 New entity: `translation_requests`

One row represents one actual provider request attempt. It makes the request-time protection mode and manifest durable and distinguishes new plain requests from manifest-less legacy batches.

```sql
CREATE TABLE translation_requests (
    id BIGSERIAL PRIMARY KEY,
    chunk_id INTEGER NOT NULL
        REFERENCES chunks(id) ON DELETE RESTRICT,
    batch_id INTEGER NULL
        REFERENCES api_batches(id) ON DELETE RESTRICT,
    custom_id VARCHAR(128) NOT NULL,
    request_no INTEGER NOT NULL CHECK (request_no >= 1),
    contract_version SMALLINT NOT NULL CHECK (contract_version = 1),
    protection_mode VARCHAR(16) NOT NULL
        CHECK (protection_mode IN ('plain', 'protected')),
    source_sha256 CHAR(64) NOT NULL
        CHECK (source_sha256 ~ '^[0-9a-f]{64}$'),
    masked_sha256 CHAR(64) NOT NULL
        CHECK (masked_sha256 ~ '^[0-9a-f]{64}$'),
    manifest_json TEXT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'prepared'
        CHECK (
            status IN (
                'prepared',
                'submitted',
                'accepted',
                'rejected',
                'provider_error',
                'abandoned'
            )
        ),
    validation_reason VARCHAR(64) NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    submitted_at TIMESTAMPTZ NULL,
    resolved_at TIMESTAMPTZ NULL,
    CONSTRAINT uq_translation_request_sequence
        UNIQUE (chunk_id, request_no),
    CONSTRAINT ck_translation_request_manifest
        CHECK (
            (protection_mode = 'protected' AND manifest_json IS NOT NULL)
            OR
            (protection_mode = 'plain' AND manifest_json IS NULL)
        ),
    CONSTRAINT ck_translation_request_batch_state
        CHECK (
            status IN ('prepared', 'abandoned')
            OR batch_id IS NOT NULL
        ),
    CONSTRAINT ck_translation_request_resolution
        CHECK (
            (status IN ('accepted', 'rejected', 'provider_error')
                AND resolved_at IS NOT NULL)
            OR
            (status NOT IN ('accepted', 'rejected', 'provider_error'))
        )
);

CREATE UNIQUE INDEX uq_translation_request_batch_custom
    ON translation_requests(batch_id, custom_id)
    WHERE batch_id IS NOT NULL;

CREATE INDEX ix_translation_requests_batch_status
    ON translation_requests(batch_id, status);

CREATE INDEX ix_translation_requests_chunk_created
    ON translation_requests(chunk_id, created_at DESC);

CREATE INDEX ix_chunks_reuse_lookup
    ON chunks(source_hash, status, approved)
    WHERE source_hash IS NOT NULL;
```

### 6.3 Database-enforced manifest immutability

```sql
CREATE FUNCTION reject_translation_request_contract_update()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.chunk_id IS DISTINCT FROM OLD.chunk_id
       OR NEW.custom_id IS DISTINCT FROM OLD.custom_id
       OR NEW.request_no IS DISTINCT FROM OLD.request_no
       OR NEW.contract_version IS DISTINCT FROM OLD.contract_version
       OR NEW.protection_mode IS DISTINCT FROM OLD.protection_mode
       OR NEW.source_sha256 IS DISTINCT FROM OLD.source_sha256
       OR NEW.masked_sha256 IS DISTINCT FROM OLD.masked_sha256
       OR NEW.manifest_json IS DISTINCT FROM OLD.manifest_json THEN
        RAISE EXCEPTION 'translation request contract fields are immutable';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_translation_request_contract_immutable
BEFORE UPDATE ON translation_requests
FOR EACH ROW
EXECUTE FUNCTION reject_translation_request_contract_update();
```

SQLite integration tests enforce the same invariant through the mapped model/service boundary; PostgreSQL supplies the production backstop.

### 6.4 State transitions

```text
prepared
  ├── provider batch linked ──> submitted
  └── local preparation/submission abandoned ──> abandoned

submitted
  ├── candidate accepted/restored ──> accepted
  ├── math validation rejected ─────> rejected
  └── provider output/error failure ─> provider_error
```

Chunk state and request state change in the same database transaction during synchronization:

- request `accepted` + chunk `DONE` + restored `fa_text`;
- request `rejected`/`provider_error` + chunk `PENDING` and `batch_id=NULL`, or chunk `FAILED` when attempts are exhausted.

Prepared rows are committed before upload. If submission fails before a provider batch is created, the row becomes `abandoned` and the chunk returns to `PENDING`. Once a provider batch ID is returned, the existing transaction creates `APIBatch`, links request rows, and moves canonical chunks to `SUBMITTED`.

`request_no` is the next per-chunk request sequence selected under the existing chunk row lock. It is independent of `chunks.attempts`, which continues to count bounded result failures. Abandoning local preparation therefore consumes a request sequence number but does not consume a result retry.

## 7. Internal application contract surface

There are no local HTTP endpoints and no local API authentication layer.

| Contract/event | Input | Success result | Failure result |
|---|---|---|---|
| `math.mask.v1` | Raw source string | Plain result or masked text + Manifest v1 | Deterministic invalid-source/manifest exception before submission |
| `math.validate-protected.v1` | Candidate Persian string + persisted manifest | Accepted validation result | Stable reason from section 5.3 |
| `math.restore.v1` | Accepted candidate + persisted manifest | Restored Persian string | `restoration_mismatch` |
| `math.validate-restored.v1` | Raw source + legacy/cached Persian candidate | Accepted validation result | `legacy_raw_math_mismatch` or `reuse_raw_math_mismatch` |
| `translation.request.prepared` | Chunk, request sequence, mode, hashes, canonical manifest JSON | Durable `translation_requests.id` | Transaction rollback; no provider submission |
| `translation.request.submitted` | Local request IDs + returned provider batch | Linked request and chunk rows | Existing submission rollback/recovery handling |
| `translation.result.accepted` | Correlated request + restored Persian | Request accepted and chunk `DONE` | Transaction rollback; retry on next poll without partial `DONE` |
| `translation.result.rejected` | Correlated request + stable reason | Request rejected and bounded retry/terminal state | Transaction rollback; no result persistence |
| `translation.reuse.accepted` | Duplicate chunk + candidate Persian | Duplicate `DONE` | Conditional update loses race and becomes no-op |
| `translation.reuse.rejected` | Duplicate chunk + stable reason | Duplicate remains `PENDING` | No candidate fan-out |
| `dryrun.self-test.v1` | Built-in fixtures | Counts + exit 0 | Counts/reasons + nonzero exit |
| `dryrun.cache-audit.v1` | Readable directory + positive limit | Counts + exit 0 | Counts/reasons + nonzero exit |

## 8. Component hierarchy mapped to UX views

```text
S1 Daemon operations view
└── main.py
    ├── effective feature-state startup record
    ├── ApproverWorker
    │   └── math_protection.discover / formula-only classification
    ├── ExtractorWorker
    │   ├── reuse validator
    │   ├── request preparer + TranslationRequest repository
    │   └── OpenAI batch adapter
    └── SyncerWorker
        ├── OpenAI poll/download adapter
        ├── request correlator
        ├── protected/legacy validator + restorer
        ├── retry/terminal disposition
        └── per-duplicate reuse validator

S2 Built-in self-test report
└── math_protection_dryrun.py
    ├── built-in fixture source
    ├── math_protection pure core
    ├── aggregate reporter
    └── exit-status adapter

S3 Chunk-cache audit report
└── math_protection_dryrun.py
    ├── read-only bounded JSONL iterator
    ├── math_protection pure core
    ├── aggregate/bounded-failure reporter
    └── exit-status adapter
```

## 9. External wire contract: OpenAI Message Batch v1

This versioned contract is the fake/provider boundary for the kernel journey. It follows the official OpenAI Batch flow: JSONL requests with unique `custom_id` values, file upload with purpose `batch`, batch creation with a `24h` completion window, polling, and output/error-file download. See the [official Batch guide](https://developers.openai.com/api/docs/guides/batch) and [Batch API reference](https://developers.openai.com/api/reference/resources/batches/methods/create).

### 9.1 Transport and authentication

- Base URL: configured `translate.llm.base_url`, default `https://api.openai.com/v1`.
- Authentication: `Authorization: Bearer <key selected from configured environment-variable names>`.
- Content type:
  - multipart form for file upload;
  - JSON for batch creation and embedded request bodies;
  - UTF-8 JSONL for batch input and output/error content.
- API keys are never placed in JSONL, manifests, database rows, logs, or exception reason strings.

### 9.2 Request input file

Each file:

- is UTF-8 JSONL;
- is at most the provider’s documented 200 MB Batch limit;
- contains only `/v1/chat/completions` requests using one configured model;
- contains a `custom_id` unique within that file;
- retains the existing `custom_id = "<document_id>:<chunk_idx>"` contract.

Protected request line:

```json
{
  "custom_id": "42:7",
  "method": "POST",
  "url": "/v1/chat/completions",
  "body": {
    "model": "gpt-4o-mini",
    "temperature": 0,
    "response_format": {
      "type": "json_schema",
      "json_schema": {
        "name": "translation",
        "strict": true,
        "schema": {
          "type": "object",
          "properties": {"fa": {"type": "string"}},
          "required": ["fa"],
          "additionalProperties": false
        }
      }
    },
    "messages": [
      {
        "role": "system",
        "content": "<versioned translation prompt requiring exact placeholder preservation>"
      },
      {
        "role": "user",
        "content": "{\"target\":\"The result is __QP_MATH_0123456789abcdef_0000__.\",\"math_contract_version\":1}"
      }
    ]
  }
}
```

The provider receives neither the manifest nor raw protected span values. A plain/disabled request retains the established user payload shape and raw target text.

### 9.3 Upload input file

```text
POST /v1/files
Authorization: Bearer <key>
Content-Type: multipart/form-data

purpose = "batch"
file = <retained JSONL bytes>
```

Required success fields:

```json
{
  "id": "file_...",
  "object": "file",
  "bytes": 12345,
  "filename": "db_batch_....jsonl",
  "purpose": "batch"
}
```

### 9.4 Create batch

```text
POST /v1/batches
Authorization: Bearer <key>
Content-Type: application/json
```

```json
{
  "input_file_id": "file_...",
  "endpoint": "/v1/chat/completions",
  "completion_window": "24h"
}
```

Required success fields:

```json
{
  "id": "batch_...",
  "object": "batch",
  "endpoint": "/v1/chat/completions",
  "input_file_id": "file_...",
  "completion_window": "24h",
  "status": "validating",
  "output_file_id": null,
  "error_file_id": null
}
```

### 9.5 Poll batch

```text
GET /v1/batches/{batch_id}
Authorization: Bearer <same account key used for submission>
```

Recognized nonterminal statuses: `validating`, `in_progress`, `finalizing`.

Recognized terminal statuses:

- `completed`: download any `output_file_id` and `error_file_id`;
- `failed`, `expired`, `cancelled`: apply existing batch failure and bounded retry behavior.

Unknown provider status is not treated as completion; it remains nonterminal and is logged as an adapter error.

### 9.6 Download output or error content

```text
GET /v1/files/{file_id}/content
Authorization: Bearer <same account key used for submission>
```

Successful output line:

```json
{
  "id": "batch_req_...",
  "custom_id": "42:7",
  "response": {
    "status_code": 200,
    "request_id": "req_...",
    "body": {
      "choices": [
        {
          "message": {
            "role": "assistant",
            "content": "{\"fa\":\"نتیجه __QP_MATH_0123456789abcdef_0000__ است.\"}"
          }
        }
      ]
    }
  },
  "error": null
}
```

Error line:

```json
{
  "id": "batch_req_...",
  "custom_id": "42:7",
  "response": null,
  "error": {
    "code": "provider_error_code",
    "message": "provider error message"
  }
}
```

Output order is unspecified. Correlation uses `(batch_id, custom_id)`. Missing, duplicate, malformed, or unknown `custom_id` lines are isolated; they cannot update another request.

### 9.7 Provider error semantics

| Condition | Adapter behavior |
|---|---|
| Connection error, timeout, or HTTP 5xx | Existing bounded exponential API-call retry; keep durable request/chunk state unchanged if exhausted for this poll. |
| HTTP 400 ordinary invalid request | Fail the affected submission operation; return locally locked chunks to `PENDING`. |
| HTTP 400 account queue/token/billing hard limit | Mark that configured account exhausted for the UTC day; rotate accounts. |
| HTTP 401 or 403 | Treat the account as unusable; for an already-linked batch, use existing fatal-batch disposition to unblock chunks. |
| HTTP 404 for an already-linked batch/file | Treat as fatal for that durable batch; bounded chunk retries apply. |
| HTTP 429 | Mark the account exhausted for the UTC day; in-flight batches remain pollable when credentials permit. |
| Per-line non-200 or `error` object | Mark only the correlated request `provider_error`; bounded chunk retry applies. |
| Malformed output line | Isolate the line; the correlated submitted chunk is later caught as an orphan and retried. |

`FakeOpenAIMessageBatch` must reject any request that differs from sections 9.2–9.4 and must be able to emit every status and output/error condition above.

## 10. UX flow traceability

### F1 — Kernel journey

| UX step | Serving contract, event, or external call |
|---|---|
| S1 starts and states enabled/version | Config load plus `math.contract.loaded` operator event. |
| Approved math prose reaches submission | `math.mask.v1`, then durable `translation.request.prepared`. |
| Provider batch accepted | Wire calls `POST /v1/files` and `POST /v1/batches`, then `translation.request.submitted`. |
| Process restarts and resumes | Existing `APIBatch` lookup plus `GET /v1/batches/{batch_id}`; request row and manifest are loaded by `(batch_id, custom_id)`. |
| Candidate is validated/restored | `math.validate-protected.v1` then `math.restore.v1`. |
| Valid result becomes durable | `translation.result.accepted` transaction, then existing postprocess event. |
| Identical source is reused | `math.validate-restored.v1` and `translation.reuse.accepted` for each duplicate. |
| Invalid response retries and never becomes `DONE` | `translation.result.rejected` with fixed reason, existing bounded attempt transition. |

### F2 — Disable protection

| UX step | Serving contract, event, or external call |
|---|---|
| Operator disables feature | `translate.math_protection.enabled: false`. |
| S1 states disabled | `math.contract.loaded` with `enabled=false`. |
| New chunks follow prior provider shape | Request row records `protection_mode=plain`; Batch wire line retains raw `target` and established result path. |
| Existing protected batches remain readable | Request-row mode, not current flag, selects protected validation during `GET /v1/batches` synchronization. |
| Ordinary status continues | Existing status snapshot and poll/backoff events. |

### F3 — Built-in self-test

| UX step | Serving contract or event |
|---|---|
| Operator starts S2 | `dryrun.self-test.v1`; parser validates mutually exclusive mode. |
| Fixtures exercise contract | Direct `math.mask.v1`, `math.validate-protected.v1`, `math.restore.v1`, and `math.validate-restored.v1`. |
| Grouped result and exit zero | Aggregate reporter emits non-empty totals; exit adapter returns zero only on complete success. |
| Mismatch stops rollout without cleanup | Nonzero exit; module graph contains no database/provider/write adapter. |

### F4 — Bounded cache audit

| UX step | Serving contract or event |
|---|---|
| Operator supplies directory and limit | `dryrun.cache-audit.v1` validates readable path and positive integer. |
| System reads and round-trips bounded records | Read-only JSONL iterator calls `math.mask.v1` and `math.restore.v1` for at most the limit. |
| Grouped counts and failure samples | Aggregate reporter emits count-only successes and bounded identifiers/reasons. |
| Exit reflects exactness | Exit zero only for at least one examined record and zero mismatches/malformed required records. |

## 11. Dependency graph

```text
main
├── worker_approver ───────────────> source_gate ──> math_protection
├── worker_extractor
│   ├── db_manager/models
│   ├── chunk_cache
│   ├── math_protection
│   ├── translate_batch
│   └── translate_accounts/OpenAI SDK
└── worker_syncer
    ├── db_manager/models
    ├── chunk_cache
    ├── math_protection
    ├── translate_batch
    ├── translate_accounts/OpenAI SDK
    └── translation_postprocess

math_protection_dryrun
├── math_protection
└── chunk-cache read-only iterator

math_protection
└── pylatexenc + Python standard library
```

Forbidden dependencies:

- `math_protection` must not import workers, persistence, configuration, logging, files, or network clients.
- `math_protection_dryrun` must not import database, provider, HTTP, dotenv, postprocess, or writable artifact modules.
- Provider adapter code must not decide math acceptance.
- Postprocessing must not be the first math-safety gate.

## 12. Concurrency and ordering

- The supported production topology remains exactly one daemon per database.
- Pending canonical selection continues to use `SELECT ... FOR UPDATE SKIP LOCKED`.
- A `TranslationRequest` is inserted while the chunk is locally locked and uses unique `(chunk_id, request_no)`, preventing two request envelopes for one prepared provider request.
- Provider output lines may arrive in any order and correlate only by `(batch_id, custom_id)`.
- Syncer threads operate on distinct durable batches. A request outcome update is conditional on `status='submitted'`, making repeated polls idempotent.
- Canonical acceptance and its own chunk `DONE` transition are atomic.
- Duplicate fan-out validates each duplicate first, then uses a conditional update from `PENDING` and `approved=true` to `DONE`. A row whose state changed concurrently is skipped.
- A rejected canonical result is committed before its chunk can be selected for retry.
- Request contract fields are immutable; only batch linkage, lifecycle, reason, and timestamps change.

## 13. Error handling strategy

### 13.1 Domain errors

Expected unsafe data returns `ValidationResult`, not an exception. Stable reason precedence prevents input-dependent reason drift.

Programming errors and structurally impossible internal values raise typed exceptions at the module boundary. Workers catch them per request, record `manifest_corrupt` or an internal adapter reason, and fail closed for that protected request.

### 13.2 Persistence errors

- Prepared request insert and chunk preparation occur in one transaction.
- Provider upload is not attempted unless prepared rows commit.
- Sync acceptance/rejection updates request and chunk together.
- A failed DB commit leaves the request `submitted` and chunk `SUBMITTED`; the next poll repeats correlation and validation idempotently.
- Manifest data is never repaired in place. Corruption produces rejection/retry.

### 13.3 Provider and batch errors

Use section 9.7 and existing bounded provider-call retries. One malformed output line does not roll back valid lines. After processing output and error files, still-`SUBMITTED` chunks are orphaned and return to bounded retry.

### 13.4 Reuse errors

Completed source-hash results are candidates, not trusted cache hits. Each current raw source is validated independently. A failed candidate stays out of the duplicate row and the duplicate remains eligible for one protected canonical request.

### 13.5 Dry-run errors

Invalid arguments, empty fixture/corpus input, unreadable/malformed cache records, any round-trip mismatch, or internal exception yield a nonzero exit. Reports are computed in memory and printed to stdout/stderr only; no cleanup path is needed because no writes occur.

## 14. Configuration strategy

Add one section under `translate`:

```yaml
translate:
  math_protection:
    enabled: true
    contract_version: 1
    dryrun_failure_sample_limit: 20
```

Rules:

- `enabled` defaults to `false` when absent, preserving compatibility for an upgraded checkout until the operator opts in.
- `contract_version` must equal `1`; unknown versions fail startup when enabled.
- `dryrun_failure_sample_limit` defaults to `20`, must be from 1 through 100, and affects reporting only.
- Per-request synchronization selects behavior from the durable `translation_requests` row, never from the current feature flag.
- Parser behavior and placeholder format are contract-version constants, not configuration knobs.
- Existing `max_chunk_retries`, provider, batch, path, approval, and postprocess settings retain their meanings.
- API keys and `POSTGRES_URL` remain environment variables loaded through the existing mechanism. No secret enters YAML or the manifest.

## 15. Test architecture

### 15.1 Domain unit harness

`pytest` covers named examples for every delimiter, reason key, manifest invariant, and restoration rule. Hypothesis generates Unicode prose, raw span bytes, repeated spans, collision-like tokens, and response mutations. Required properties:

- mask→restore byte identity;
- text outside spans unchanged;
- unique placeholders absent from source;
- deterministic manifest for the same raw source;
- every single mutation class rejects;
- validation and restoration are linear and memory-bounded on generated sizes.

### 15.2 Persistence/service integration harness

The existing `FakeDB` is extended with `TranslationRequest`. Tests run real extractor/syncer methods, temporary chunk caches, and retained JSONL. They cover:

- prepared row before provider call;
- request/chunk atomic outcomes;
- restart through a newly constructed worker/session;
- immutable contract fields at the service boundary;
- legacy row absence;
- disabled/plain request selection;
- retry exhaustion and per-line isolation.

### 15.3 Provider adapter harness

`FakeOpenAIMessageBatch` implements upload, batch create, retrieve, and file content. It parses every input JSONL line and enforces External Wire Contract v1. It emits:

- valid protected and plain output;
- output lines in reverse order;
- missing/duplicate/malformed/unknown IDs;
- output plus error files;
- all provider terminal states;
- transient, daily-limit, auth, and not-found errors.

### 15.4 End-to-end journey harness

A single pytest journey executes F1 end to end:

1. create equation-bearing raw chunk;
2. approve and prepare;
3. assert raw TeX is absent from provider target and manifest is durable;
4. submit to fake;
5. discard workers and create a fresh syncer;
6. retrieve a valid output, restore, and persist;
7. add an identical source and accept validated reuse;
8. retrieve an invalid second output and prove retry without `DONE`.

Separate journey tests execute F2, F3, and F4. No test invokes a live provider, manual walkthrough, or demo gate.

## 16. Threat model

### 16.1 Assets

- OpenAI API keys and database credentials.
- Raw extracted document text and literal formulas.
- Protected manifests, which contain raw formula bytes.
- Provider batch input/output artifacts.
- Durable Persian translations and dataset exports.
- Chunk/request status integrity.

### 16.2 Trust boundaries

| Boundary | Sender and data | Receiver | Required control |
|---|---|---|---|
| Filesystem source boundary | Operator-controlled or external PDFs/chunk-cache JSONL | Ingester, extractor, dry run | Length/bounds checks, conservative parsing, read-only dry-run opens, no content interpreted as commands. |
| CLI boundary | Local operator arguments | `main.py` / dry-run CLI | Fixed argparse modes, positive bounded limits, readable-path validation. |
| Configuration boundary | Local YAML and environment | daemon | Schema/range checks; secrets only from named environment variables. |
| Database boundary | Application workers | PostgreSQL | Parameterized SQL/ORM, constraints, transactions, immutable manifest trigger, least-privilege DB role. |
| Provider egress boundary | Masked prose and request metadata | OpenAI Batch API | TLS through configured client, bearer auth, no raw protected spans in protected request, bounded retry. |
| Provider ingress boundary | Untrusted status/output/error JSONL | syncer | Size/shape checks, strict `custom_id` correlation, JSON schema parsing, placeholder and target-TeX validation before persistence. |
| Log/export boundary | Application results | operator files/console | No secrets or raw protected spans in routine logs; exports only restored accepted output. |

### 16.3 Authentication and authorization

- CLI and local files have no application login. Operating-system account and filesystem permissions are the authorization boundary.
- PostgreSQL authenticates with `POSTGRES_URL`; the application role has only required schema/data privileges and no superuser or role-management privilege.
- OpenAI authenticates with bearer keys loaded from configured environment-variable names.
- Each in-flight batch is polled with its recorded `env_key`; a different account is not silently substituted for authorization failures.
- There is no remote inbound application surface and no per-document tenant authorization model.

### 16.4 Input validation

- PDF/chunk text is data only and is never interpolated into shell, SQL, YAML, or log format control.
- Placeholder namespaces and indices are generated internally; provider placeholder-like text is untrusted and validated against the exact manifest.
- Manifest JSON is parsed into a closed versioned schema with no extra fields before use.
- Provider response content must satisfy the existing JSON response schema before math validation.
- Custom IDs must match the existing two-integer-part contract and an actual request in the same local batch.
- Dry-run limits and failure-sample limits are bounded integers; paths must resolve to readable directories under the operator-selected target.

### 16.5 Secrets and privacy

- API keys and database credentials live only in environment variables and client objects.
- Secrets, complete provider bodies, full source/target text, and raw manifest spans are never logged.
- Manifests are plaintext in PostgreSQL because exact restoration requires them and the database already stores source-derived/user data; access is restricted by the database and host boundary.
- Retained batch input for protected requests contains masked prose, not raw protected spans.
- Error messages use stable reason keys and identifiers, not content excerpts.

### 16.6 Abuse and failure limits

- Source and target processing is linear and bounded by the existing chunk-size budget.
- Batch files obey the configured request limit and provider file-size limit.
- Dry-run scans require an explicit positive record bound.
- Unknown manifest versions and corrupt manifests fail closed.
- This release does not claim safety for multiple daemons; the documented single-daemon constraint is part of the trust model.

## 17. Delivery and verification boundary

The architecture serves the expedited delivery policy:

- one new pure domain module;
- one audit table;
- focused edits to existing request, extractor, syncer, gate, prompt, config, docs, and tests;
- no UI, service split, parser evaluation, provider change, live canary, manual walkthrough, or demo gate.

Release evidence is limited to:

```bash
uv run pytest -q
uv run python math_protection_dryrun.py --self-test
uv run python math_protection_dryrun.py --chunks-dir translate_chunks --limit 1000
git diff --check
```

The first command is the one final automated regression invocation. The next two are read-only local contract checks. No command contacts the provider.

## 18. Decision log

Append-only. Add future entries as `YYYY-MM-DD — decision — why`; never delete an earlier entry’s reason.

2026-07-18 — Permit `prepared` and `abandoned` translation requests without a
provider batch — local preparation or submission can fail before the provider
creates a batch, and that failure must remain durably auditable without
fabricating batch linkage.

2026-07-27 — Add standards/manuals support (§19) as gate rules + a pluggable
extractor, not a separate pipeline — the reject/keep decision stays single-source
in `source_gate.py`, so the same acceptance boundary serves articles, theses, and
standards. Default extractor stays `plain`; markdown backends are opt-in until a
prod docling validation justifies changing the default.

2026-07-27 — Fix glyph explosion with a per-document extraction fallback rather
than by changing the default backend — every standards PDF measures 0.910–0.993
single-char-line ratio under `plain` while articles/theses measure 0.00–0.19, and
a global swap to `pymupdf4llm` regressed prose documents (rpp2024 lost 60% of its
approved text). Keying the expensive backend to a measured per-document defect
fixes the broken class without touching the healthy one. (§19.5)

2026-07-27 — Evaluate docling on prod and do NOT adopt it — it resolves glyph
explosion as effectively as `pymupdf4llm` but retains equal or less approved text
across all four measured documents at 2.5x the runtime, plus torch and ~1–2 GB of
weights. Kept as a selectable backend for future table-fidelity work. (§19.7)

2026-07-27 — Quarantine duplicate PDFs by sha256 instead of skipping them
silently — `rel_path` uniqueness let 20.9% of the standards corpus in twice, and a
quarantine row keeps a durable record of which file was skipped and what it
duplicated, where a log line would not. (§19.6)

2026-07-29 — Score `reference_like` on bibliography ENTRIES and their density,
not on a count of citation mentions — the count-based test asked "does this text
cite things?", which scientific review prose always does. On the PDG Electroweak
review it rejected 45 of 64 chunks where 13 were the bibliography. Entry shape
plus dominance separates the populations with no measured overlap, and the rule
moved to its own config block alongside `boilerplate_filter` / `toc_index_filter`.
(§19.8)

## 19. Standards/manuals PDF support

### 19.1 The new document class

Science standards and manuals (IEC/ISO 80000, IUPAC Goldbook, PDG element tables,
ICRP/ANIB) are structurally unlike the articles/theses the pipeline was built for.
Four properties defeat a gate tuned for running prose:

- **Linearized unit/quantity tables.** `plain` extraction (`PyMuPDF get_text("text")`)
  shreds multi-column tables into interleaved lines; the article `table_like` regex
  never matches, so table junk passes.
- **Bilingual text.** ISO/IEC publish en-fr / en-de side by side. The
  `language_validation` rule is a Latin-alphabet ratio, so French/German pass it.
- **Publisher/legal boilerplate.** Copyright stamps, "all rights reserved", iTeh
  standard-preview watermarks.
- **Table of contents / back-of-book index.** Dotted-leader and "term, page" lines.

Full measured analysis lives in `analysis/REPORT.md`; this section is the durable
contract for what shipped.

### 19.2 What shipped

All acceptance logic is a `source_gate.py` rule (single source of truth, enforced by
the approver) and is **config-driven** — an `enabled` flag plus thresholds under
`filters.<rule>` in `preprocess_translations.yaml`, read via `pp.is_enabled` /
`pp.cfg_get`, tunable without code change. New `GATE_REASONS` (append-only):
`non_english_language`, `boilerplate`, `toc_index`.

- **`foreign_language_filter`** — classifies the dominant language with
  lingua-language-detector and rejects a chunk confidently not English. Optional
  import: if lingua is absent the rule silently self-disables. Guarded by
  `min_words` (skip headings/symbol strings) and `min_confidence`; candidate
  `languages` must include English.
- **`boilerplate_filter`** — dominance-based. Rejects only when marker lines are a
  majority (`min_marker_lines`, `min_boilerplate_line_ratio`), so a Foreword
  paragraph carrying one stray "© ISO 2009" line is kept, not naively dropped.
  Markers are casefolded substrings.
- **`toc_index_filter`** — dominance-based. Rejects when index-like lines
  (dotted leaders, "term, page") dominate (`min_lines`, `min_index_line_ratio`),
  so prose with a single page reference is kept.

### 19.3 Pluggable extraction backend

`extractors.py` — `extract(path, backend, options)`. Backends:

- **`plain`** (DEFAULT) — unchanged `get_text` path; byte-for-byte identical to
  pre-standards behavior. Zero forced change for existing article/thesis runs.
- **`pymupdf4llm`** — layout-aware Markdown, light and offline. Runs with
  `use_layout(False)` to stay on the classic table-aware path and avoid Tesseract
  OCR.
- **`docling`** — TableFormer, heavy (torch + ~1-2 GB weights), **PROD-ONLY**,
  offline via a prefetched `artifacts_path`. Never validated on the dev box.

Selected by `source.extractor` in `config.yaml` (+ optional `extractor_options`).
`pdf_ingester` dispatches on it. `<sup>/<sub>/<u>` sci tags are unwrapped so they
don't trip `markup_like`.

### 19.4 Gate-aware packing and table-cell recovery (ingest-time, boundary hint only)

Per §11 stage separation, the ingester **never drops** — chunk identity (cache +
`chunk_idx`) is frozen at ingest, and reject/keep belongs to the approver. When a
markdown backend is active, `translate_text.split_markdown_into_chunks(md, max_chars,
block_gate)` consults `source_gate` **only as a packing-boundary hint**:

- isolate a junk block into its own chunk instead of merging it into clean prose;
- merge blocks only while the merged text still passes the gate;
- decompose tables into cells (`_markdown_table_cells`) and gate-pack them, keeping
  Name/Definition/Remarks prose cells and isolating numeric/symbol/foreign cells.

Isolate-not-drop keeps the approved set identical to prior behavior; isolated junk
becomes PENDING chunks the approver then rejects with the reasons above.

### 19.5 Glyph explosion: the extraction-integrity defect

Measured on production standards (`analysis/REPORT.md` §13): `plain` extraction of
a typeset standard emits **one character per line** — `"S\nt\na\nte"` — because
the PDF text layer places glyphs as individual spans. The single-char-line ratio
is **0.910–0.993 on every standards PDF measured**, against 0.00–0.19 for
documents that extract correctly. There is no overlap between the populations.

Why it defeated every existing defence:

- the shredded text is **valid Latin script**, so `low_english_latin_signal` passes it;
- it tokenizes into word-ish pieces, so length/short-text rules pass it;
- **lingua cannot classify it**, so `foreign_language_filter` goes inert — a
  trilingual IEV vocabulary yields 30 `non_english_language` rejects under `plain`
  against 542 under a layout-aware backend on the same document;
- consequently **100% of the 100,187 untranslated rows in the standards export
  passed the source gate**, and the translator echoed the source back verbatim
  (64% of exported rows had `fa` byte-identical to `en`).

Two config-driven defences, in the phase each belongs to:

**Ingest — `source.extraction_fallback` (`config.yaml`).** After the primary
extraction the ingester measures the document's explosion ratio; at or above
`max_doc_explosion` it re-extracts with `backend` and keeps whichever output is
less exploded. `plain` stays the default for everyone, so article/thesis behavior
is untouched and the layout-aware backend's cost is paid only where the primary
output is provably broken. A fallback backend that is missing or raises is logged
and the primary result is kept — a missing optional dependency must never abort
ingestion. If the fallback **ran** and the text is still exploded, the document is
quarantined (`extraction_exploded (ratio=X)`, `quarantine_when_unresolved`): no
recoverable text layer exists. The optional OCR fallback (§19.9) is only tried
for the `no_text_layer` check, not for shredded text. Quarantine is keyed on
the fallback having actually run, so an unavailable dependency cannot silently
quarantine a corpus.

**Approval — `filters.extraction_integrity_filter` (`preprocess_translations.yaml`).**
Gate rule `extraction_exploded`, evaluated **first** in `source_gate_reason`
because shredded text is an extraction failure rather than content, and it
otherwise masks every other rule. Dominance-based (`min_lines`,
`max_single_char_line_ratio`) so an equation laid out one symbol per line beside
prose is kept. This is the per-chunk backstop for anything the ingest fallback
did not resolve.

### 19.6 Content-level duplicate detection

`documents.rel_path` is unique but `sha256`, though computed and stored since the
first version, was never consulted — so the same PDF under two names ingested
twice. Measured: 20.9% of the standards export was redundant (corpus pairs at
jaccard 1.0), and 18 duplicate-sha256 rows existed in production. Translation cost
was not doubled (`worker_extractor` dedupes by `Chunk.source_hash`), but the
export was polluted and copies filed under two domain directories produced
identical text under conflicting domain labels.

`source.duplicate_detection.enabled` (default true): a PDF whose sha256 matches an
**ACTIVE** document is recorded as a QUARANTINED document with reason
`duplicate_sha256: already ingested as document <id> (<rel_path>)` and produces no
chunks. Comparison is against ACTIVE rows only — a quarantine record must never
shadow a later distinct file, and two quarantined copies are not each other's
duplicate.

### 19.7 Status

Default extractor stays `plain`; the markdown backend is reached only through the
per-document fallback above. Open:

1. **Article/thesis regression re-measure — DEFERRED.** The gate is global, so the
   new rules apply to every document class. Samples exist at `thesis/physics/`;
   run `scripts/smoke_extractor_compare.py --pdf-dir thesis`. Deferred by decision
   on 2026-07-27: prod runs two independent instances (theses, standards), and the
   standards restart was not blocked on the thesis measurement. The
   extraction-integrity gate rule is the one change that touches both instances —
   it is dominance-based and inert on documents whose explosion ratio is ~0, which
   is every thesis document measured so far, but this has not been measured
   across the thesis corpus.
2. **docling** — evaluated on prod (§13) and **not adopted**: it fixes explosion as
   well as `pymupdf4llm` but retains equal-or-less text at 2.5x the runtime plus
   torch and ~1–2 GB of weights. It remains a selectable backend.

### 19.8 `reference_like`: entries, not citations

The rule inherited from the articles pipeline rejected a chunk that started with
`references`/`bibliography` or matched at least 3 citation patterns
(`[11,12]`, `(Smith, 2004)`). Both halves misfire on scientific source text:

- **Citation mentions are not a bibliography.** Review prose cites in every
  paragraph. On `stds/physics/rpp2024-rev-standard-model.pdf` (PDG "Electroweak
  Model and Constraints on New Physics") the rule rejected **45 of 64** chunks
  under `plain` at `max_chars: 4000`, leaving 14 approved. Only **13** were the
  reference section; the other 32 were body prose and result tables.
- **`startswith` was an unanchored prose match.** ISO 80000-10's "References are
  dated or undated. For dated references, only the edition cited applies…" is a
  scope paragraph, not a heading.

An absolute count cannot separate the two populations — the false positives run
to 24 citation hits while the real bibliography starts at 33. What separates them
is *entry shape*: a bibliography line is `[253] A. Czarnecki, …` or
`Wakeford, R. and Little, M. P. (2003). …`, a shape inline citations never take.
Measured on that document, body prose scores 0–1 entries per chunk against 33–38
for the reference section (0.4 vs 11–13 entries per 1000 characters).

So the rule is now dominance-based like its neighbours, under its own
`filters.reference_filter` block (`enabled`, `min_reference_entries`,
`min_entry_density_per_1k`, `heading_only_max_words`); the old
`artifact_filter.reject_reference_like` key is gone. The heading branch is
anchored and capped at 3 words, so only a bare heading matches.

Measured effect across `stds/` at `max_chars: 4000`, both backends: 51 → 13
`reference_like` rejects, every survivor a genuine reference section. The PDG
review goes 45 → 12 rejects, 14 → 47 approved chunks; the ANIB/ICRP report 4 → 0;
IUPAC 1 → 0; the ISO 80000-10 bibliography is still rejected.

Measured on prod (2026-07-29, `reapprove_rejected_chunks.py` dry run over 78,767
rejected `PENDING` chunks): **3,293** now pass the gate and are recoverable
without re-ingestion, and **390** remain `reference_like` — genuine
bibliographies. Because the rule also moved after `affiliation_like` /
`table_like` / `markup_like` in the evaluation order, part of the old
`reference_like` population is now attributed to those reasons instead. The
remaining 69,958 rejects (89%) are the glyph-explosion and foreign-language
population of §19.5, unrelated to this rule.

The rule lives in `preprocess_translations.reject_references` and is called by
both `source_gate` (pre-translation) and the post-translation `FILTERS` chain.
It has to be one implementation: the two stages share the reason name and the
config block, and a chunk the gate approves but postprocess discards is a
translation already paid for.

### 19.9 Optional OCR for scanned PDFs (`source.ocr`)

Documents with a thin text layer (fewer than `min_chars_per_page` characters
per page) are quarantined as `no_text_layer (N chars over M pages)` by
default — the correct policy for born-digital corpora, and the unchanged
behavior when OCR is off.

With `source.ocr.enabled: true`, the ingester tries one thing before
quarantining: it streams the whole PDF to a **dots.ocr** HTTP service
(`source.ocr.base_url`, e.g. `http://127.0.0.1:50005` on the prod host;
client in `ocr_client.py`) via `POST /ocr/stream` with
`include_images=false` and reads the NDJSON page lines back. The rules:

- **OCR is attempted only when the text-layer check fails.** The
  `extraction_exploded` path and every healthy document are untouched.
- The OCR text is used **only if it also passes the same per-page
  threshold**; otherwise the document is quarantined as
  `no_text_layer (...; ocr_low_text N chars)`.
- A service failure (unreachable, HTTP error, mid-stream `error` line,
  truncated stream) quarantines with `no_text_layer (...) [ocr_failed: ...]`
  — an OCR outage must never crash an ingest cycle, and the row stays
  retryable via `scripts/reingest_no_text_layer.py`.
- OCR text is plain text: it always takes the plain (pysbd) split path even
  when the configured backend is a markdown one (books runs
  `pymupdf4llm`). Everything downstream — the Cyrillic gate, approval, chunk
  shape, export — is unchanged.
- **Image blocks are not text.** The service's structured output contains
  inline `Picture` layout blocks whose `text` is a `data:image/...;base64,`
  payload — even with `include_images=false`, which only suppresses the
  page-level rendered image (`image_base64`). `_page_text` drops every
  `Picture` block and, defensively, any block whose text is a data URL
  regardless of its category. Kept as text, one figure adds ~100 KB of
  base64; the base64 alphabet is ~80% "Latin", which dilutes the
  document-level Cyrillic ratio enough that image-heavy Russian scans failed
  the gate as `foreign_language_document` (Nov 25 2026 incident, 20 false
  quarantines on the books instance).
- `timeout_seconds` is a per-stream-line gap bound, not a whole-document
  bound: a 500-page scan takes ~40–60 minutes and holds that one document's
  ingestion slot; the other workers keep running.
- `ocr.enabled` without a `base_url` fails startup (loud, like
  `source.book_catalog`).

**OCR text cache.** The OCR result is stored as
`<chunks_dir>/ocr_cache/<sha256>.ocr.json` (override with
`source.ocr.cache_dir`) the first time a PDF is OCR'd. A re-ingest of the
same file then skips the OCR pass entirely — this is what makes retrying a
quality-gate quarantine cheap, and it also protects against re-OCR after
partial failures. Delete a cache file to force a fresh OCR run (e.g. after
upgrading the OCR service or model). Caches written before the Picture-block
fix (Nov 25 2026) still contain the base64 blobs:
`scripts/strip_ocr_cache_images.py` removes them in place (dry run by
default, `--apply` to rewrite, atomic per file, files without matches left
byte-identical) so a re-ingest is served from the cleaned cache without
re-OCRing.

**OCR quality gate (`source.ocr.quality_gate`).** OCR text can carry
recognition errors no deterministic check sees: confused look-alikes
(I/l/1, O/0, B/8, Cyrillic/Latin homoglyphs), words cut off mid-word, glued
or duplicated fragments, garbage spans. The gate is **on by default when
`source.ocr` is enabled** — the default shape is the minimal safe one:
`local_gemma` (Gemma4) in `reject` mode, no second judge, no repair. Set
`quality_gate.enabled: false` to run OCR without the gate. When on, every
candidate chunk of an OCR'd document is sent to a judge LLM (a named LLM
section from config.yaml via `quality_gate.config`, default `local_gemma` —
Gemma4 on the local vLLM endpoint) with a strict-JSON-schema contract
(`clean` / `issues` / `summary`; client in `ocr_quality_gate.py`):

- **Clean chunks** are kept and flow through the normal pipeline.
- **Dirty chunks** are dropped from the document and recorded one-per-line
  in `quality_gate.reject_log` (default `ocr_gate_rejects.jsonl`:
  rel_path, chunk index, chunk head, issues, summary) for audit.
- **Judge unavailable** (transport error after retries, or the model
  refuses the JSON contract) quarantines the *whole* document as
  `ocr_quality_gate_unavailable: ...` — fail-closed: unvetted OCR text never
  enters the corpus. A circuit breaker (5 min) skips the retry ladder for
  subsequent documents while the judge is down.
- **`min_clean_ratio`** (default 0.0 = per-chunk dropping only) optionally
  quarantines the whole document as `ocr_quality_gate (clean ratio ...)`
  when the fraction of clean chunks falls below it — for scans that are bad
  enough that the surviving text is not worth translating.
- `quality_gate.enabled` defaults to following `ocr.enabled` (no block at
  all: gate ON when OCR is ON — Gemma4, reject mode; OFF when OCR is OFF).
  An explicit value always wins; explicit `enabled: true` with
  `ocr.enabled: false` fails startup.
- The gate runs **only for OCR'd documents** (born-digital text has no OCR
  errors to judge), **only at ingest** (after the split, before the DB
  write), and never replaces the approver's source gate, which still runs on
  every chunk downstream. LaTeX math spans are expected in this corpus and
  the prompt instructs the judge to ignore math presence (broken formula
  transcriptions are still reportable issues).
- Judge calls are parallel (`quality_gate.workers`, default 8) via a thread
  pool; at ~2–3 s/chunk on a single vLLM GPU, gating a 500-page book adds
  roughly 5–15 minutes to its ingestion slot.

**Repair mode (`quality_gate.mode: repair`, opt-in).** Dirty chunks get one
repair attempt before being dropped. The model split below is measured, not
tasteful: on the 51-page e2e scan (52 chunks, 48 dirty / 4 clean ground
truth) each model was graded on all three roles.

| role | model | measured |
|---|---|---|
| primary judge | Gemma4 @40002 | ~2.7 s/chunk; best recall (garbled formulas + homoglyphs), misses some proper-name garbles |
| second judge (`judge2_config`) | DeepSeek-V4-Flash @40004 | ~2.8 s/chunk; miss sets disjoint from Gemma's on the sample (Gemma∪DS = 48/48); alone too weak (misses 9/48 incl. blatant ones) |
| repairer (`repair_config`) | Qwen @40000 | ~40 s/chunk; 8/8 clean manual grade vs 1/8 for Gemma's own repairs; leaves unresolvable garbles untouched, never edits math |
| verifier (`verify_config`) | Qwen @40000 | the only model that catches fabricated proper names in another model's repair (6/7 on Gemma's); DeepSeek passes 15/21 defective repairs, Gemma 7/7 — neither verifies |

Per dirty chunk: repair (one attempt) → **deterministic math-span
invariance check** (any change to a `$$…$$`, `\(...\)` or `$…$` span rejects
with `repair_touched_math` — 33% of dirty chunks carry garbled formulas, and
a "fixed" formula is a corrupted one) → verifier re-judge (dirty →
`repair_verify_dirty`). Repair/verifier outages reject the affected chunk
only (`repair_unavailable` / `verify_unavailable` / `repair_empty` /
`repair_touched_math`), never the whole document — the primary judge has
already vetted the clean chunks. A second judge that is down degrades to the
primary verdict per chunk (recorded as `"unavailable"` in the store).
Survival on the measurement book was 4–6/8 of a hand-picked dirty sample
(self-verification over-rejects some good repairs; that is the price of the
fail-closed default).

**Per-document OCR chunk store (`store_dir`, default
`<chunks_dir>/ocr_store`).** Every gated chunk — kept and rejected alike —
is upserted by chunk index into `store_dir/<sha256>.jsonl` with its **full
original OCR text**, final (possibly repaired) text, status
(`kept` / `kept_repaired` / `rejected`), reject reason, every judge verdict
and the repair attempt + verifier verdict. Combined with the OCR text cache
(`<chunks_dir>/ocr_cache/<sha256>.ocr.json`), this means rejected OCR
extraction is never lost and never needs re-OCRing:
`scripts/complete_rejected_chunks.py` (dry run by default, `--apply` to run
the LLM repair stage) re-runs only the repair stage of the *current* gate
config over stored rejects and appends the chunks that now pass to their
documents (chunk cache + `chunks` row at the next index, PENDING). Chunks
that still fail get their new attempt written back, so each run iterates
forward. Documents that were fully rejected (no ACTIVE row) are skipped —
those go through `scripts/reingest_no_text_layer.py` instead. Appended
chunks land at the end of the document's chunk list (their original split
position is not reconstructable once siblings were dropped); translation is
per-chunk, so order is not load-bearing.

Already-quarantined scans are not retried automatically — `discover_pdfs`
skips every `rel_path` already in `documents`. To OCR the pre-existing
quarantine population: `scripts/reingest_no_text_layer.py` (dry run by
default; skips rows that somehow carry chunks), then let the daemon's next
ingest cycle re-run them. Gate quarantines are retryable the same way with
`--reason-prefix ocr_quality_gate` (the OCR text comes from the cache, so
only the judge pass is re-paid).

### 19.10 Repeated-glyph running headers (Chinese books)

A second extraction defect, independent of glyph explosion: some PDFs map a
running header/footer glyph to one arbitrary character repeated dozens of times
(`櫁櫁櫁…`, or a long run of a PUA/mis-mapped Han character). The body text is
otherwise clean, but `filters.repetition_filter` (`repeated_character_run`, any
non-whitespace character repeated `max_repeated_char_run` times, default 8)
rejects **every chunk that carries the header**. On the first
`zh_books_pipeline` corpus this cost one 192-page book 183 of its 192 chunks
(5% approved); seven of the 15 text-layer books were affected.

**Fix — `source.repeated_glyph_cleanup` (opt-in, default off).** After the
primary extraction / OCR and before splitting, `strip_repeated_glyph_runs`
removes runs of a single non-whitespace character at or above `min_run`
(default 8). Runs of whitespace, punctuation, table rules and bullets
(`-—_=_.·…、,，。;；:：!！?？'"“”‘’()（）[]【】{}<>《》|/\*#•●○◇◆★☆~`^&%$@+`)
are left untouched, because those are legitimate formatting (dotted TOC
leaders, ellipses, table rules). Matching is per line (`.` does not cross
newlines), and the cleanup runs before chunking so the chunk cache and hashes
reflect the cleaned text.

Why opt-in: cleaning rewrites chunk text, so without a flag every existing
instance's chunk hashes and exports would change for sources that already work.
`zh_books_pipeline` is the first instance with `enabled: true`. With it, the
worst book moved from 9 to 180 approved chunks (5% → 94%) and the corpus total
rose by 245 approved chunks; the seven affected books lost 283–9,189 junk
characters each. Tests:
`tests/test_chinese_ingestion.py::test_strip_repeated_glyph_runs_removes_header_junk`,
`…_keeps_punctuation_and_short_runs`, `…_is_opt_in`.

### 19.11 Stale `SUBMITTING` locks in the per-chunk backends

`SUBMITTING` is a transient lock and `DBManager.lock_pending_chunks` only ever
selects `PENDING`, so a row left behind is stranded by construction: never
translated, never failed, and its document never reaches `COMPLETED`. Startup
recovery (`reset_submitting_chunks`) covers a killed process, but not a leak
inside a long-lived daemon.

Observed on `zh_books_pipeline` (2026-12-14): a `normal`-backend cycle logged
`Normal translation cycle finished: 500 chunks completed/reused` and its `STATS`
line still showed `submitting=500`; every following cycle settled only its own
lock, so 500 approved chunks stayed stuck for the rest of the run. The exact
trigger was not reproducible from the log (that run also lost a cycle to an
external kill), and the refill rounds in `_collect_translation_chunks` can lock
more rows than the request file carries — but the real defect is that nothing
asserted the invariant "a per-chunk cycle ends with `submitting == 0`".

**Fix.** `ExtractorWorker._release_abandoned_locks` runs at the start of every
`normal` and `codex` cycle and returns any remaining `SUBMITTING` row to
`PENDING` (clearing `batch_id`), logging a warning with the count. It is sound
for these backends because they translate and commit inside the cycle call, so
at cycle start nothing of theirs can be in flight. The batch backend keeps its
lock across provider polls and must not be swept. Tests:
`tests/test_normal_translator.py::test_normal_cycle_releases_chunks_stranded_in_submitting`,
`…::test_release_abandoned_locks_is_idempotent`.

## 20. Ingestion robustness, SBD shadow-string segmentation, and quarantine invariants

### 20.1 The C0 numbered-list parser crash

Real-world academic PDFs (e.g., CyberLeninka and older scanned/OCR'd born-digital literature) frequently contain font-encoding artifacts: unprintable ASCII C0 control characters (`\x1c` File Separator, `\x1d` Group Separator, `\x1e` Record Separator, `\x1f` Unit Separator) directly preceding numbers in lists or section headers (e.g., `\x1d78.`, `\x1c8.`).

During sentence boundary disambiguation in `translate_text.split_into_chunks()`, `pysbd` uses regular expressions to match numbered lists. Because ASCII control characters are non-word characters, `lists_item_replacer.py` captured `\x1d78` as the list item number and executed `map(int, list_array)`. This threw an unhandled `ValueError: invalid literal for int() with base 10: '\x1d78'`.

### 20.2 Ingestion loop prevention invariant

In the original ingester, when `_ingest_one()` raised an unhandled exception during splitting, `ingest_new_pdfs()` logged `Failed to ingest {rel_path}: {e}` but did not insert a database row. On the next 30-second cycle, `discover_pdfs()` discovered the same un-ingested files again and re-attempted ingestion, resulting in an infinite failure loop.

The durable invariant: **Every discovered PDF that fails ingestion must either be resolved or permanently recorded as `DocumentStatus.QUARANTINED`.**
- If an unhandled document-level error occurs, `_quarantine()` writes a row with `quarantine_reason="unexpected_ingest_error: {e}"`.
- Subsequent cycles see the relative path in `Document.rel_path` and never re-attempt it.

### 20.3 Shadow-string span segmentation (preserving raw text fidelity)

Per `CONVENTIONS.md:61–65`, cleaning and filtering belong strictly to the approver's source gate, not the ingester. Persisting pre-sanitized text would strip corruption evidence, causing severely corrupted chunks (>50 control bytes) to evade `corrupt_c0_control_chars` gating.

To prevent third-party parser crashes while preserving exact source text:
1. `_split_paragraph()` creates a same-length shadow string where single C0 control characters (`[\x00-\x08\x0b\x0c\x0e-\x1f]`) are replaced with single space characters (` `).
2. The PySBD span segmenter computes sentence boundaries `(span.start, span.end)` on the sanitized shadow string without throwing parser exceptions.
3. Chunks are extracted by slicing the **original raw paragraph** (`paragraph[span.start:span.end]`).
4. All raw bytes, soft hyphens (`\x16`, `\x1a`), and control characters remain intact for evaluation by `source_gate.py`.

### 20.4 Infrastructure vs document fault isolation

Infrastructure failures (such as `BrokenProcessPool` or `RuntimeError: cannot schedule new futures after shutdown` from the process pool executor) must never quarantine innocent documents. Infrastructure exceptions are propagated to abort and restart the execution pool cleanly, isolating true document data corruptions from worker system faults.

## 21. Source-language support matrix

`translate.source_language` parameterizes every language decision; there is no
per-language code path that can be reached accidentally. The invariant is that a
pipeline's language appears in exactly four places: the sentence segmenter, the
script gate, the language-identity gate (chunk + document), and the prompt
naming.

| Source | Segmenter | Script gate | Identity gate | Document quarantine |
|---|---|---|---|---|
| `en` | per-paragraph en/ru legacy | Latin ratio | lingua: English/Russian allowed | lingua chunk gate only |
| `ru` | per-paragraph en/ru legacy | Cyrillic ratio ≥ 0.30 (0.20 short) | lingua: English/Russian allowed | Cyrillic ratio < 0.15 |
| `zh` | `pysbd` `zh` | Han ratio ≥ 0.30 (0.20 short) | kana share + lingua Chinese/Japanese | Han ratio < 0.15 or kana share > 0.20 |
| `fr` | `pysbd` `fr` | Latin ratio ≥ 0.30 (0.20 short) | lingua: French only | Latin ratio < 0.15, or no French window and ≥ 2 confident non-French windows |

### 21.1 French (`fr`)

French shares the Latin alphabet, so no character range separates it from
English/German/Spanish/Italian. The `fr` pipeline therefore:

- fixes the segmenter to `fr` (`translate_text._DEDICATED_SEGMENTERS`), so a
  Cyrillic or Han quotation inside a French paragraph cannot move chunk
  boundaries, and French abbreviations (`M.`, `Dr`, `par ex.`, `« … »`) are
  respected;
- gates the source on the Latin floor and decides language identity with lingua;
- forces the allowed chunk set to `["French"]`
  (`foreign_language_allowed`), so an English abstract inside a French paper is
  rejected at chunk level even though the shared YAML `allowed` list contains
  English;
- injects the pipeline language into the ingest-time Markdown packing gate
  (`PdfIngesterWorker._build_chunk_gates`), so French prose packs up to
  `max_chars` while an English abstract block is isolated. Section-break
  detection stays Chinese-only; `en`/`ru` packing is unchanged;
- quarantines non-Latin documents with a `source.min_doc_latin_ratio` floor
  (0.15) before lingua runs, because the Western-European candidate set returns
  no verdict for Russian, Chinese or Arabic text;
- quarantines a document only when up to three lingua-classified windows
  (4,000 chars at start/middle/end; shrunk to a third of a 4,001–7,999-char
  paper) contain **no** French window and at least two windows are confidently
  another language — HAL papers that open with an English title/abstract page
  stay ACTIVE, while an English or German paper is quarantined
  `foreign_language_document (lingua=… conf=…)`;
- recognizes French bibliography headings (`Références`, `Bibliographie`),
  accented reference entries (`É. Galois`, `Lefèvre, J.`) and affiliation terms
  (`université`, `laboratoire`, `CNRS`, …) so those chunks are rejected before
  paid translation.

Without `lingua-language-detector` the identity gates go inert for every
language, exactly as the en/ru rule already did. The zh kana check is the only
identity rule that works without the package.
