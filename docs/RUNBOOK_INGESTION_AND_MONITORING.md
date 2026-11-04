# Runbook: Ingestion Robustness, C0 Control SBD Resiliency, and Pipeline Monitoring

Document status: **OPERATIONAL RUNBOOK & POST-MORTEM**<br/>
Applies to: `quick_pipeline` daemon, `hrms-wsl` production host, local development<br/>
Reference commits: `7087f76`, `38a6386`, `0f8a071`

---

## 1. Executive Incident Summary

During daemon execution on the production host (`hrms-wsl`), the pipeline encountered an unhandled exception loop:

```text
2026-11-02 16:56:54 | INFO  | pdf_ingester | Found 28 new PDF(s) to ingest
2026-11-02 16:56:54 | ERROR | pdf_ingester | Failed to ingest chemical-sciences/004147.pdf: invalid literal for int() with base 10: '\x1d78'
2026-11-02 16:56:55 | ERROR | pdf_ingester | Failed to ingest earth-and-related-environmental-sciences/003214.pdf: invalid literal for int() with base 10: '\x1c8'
...
```

Every 30 seconds, `pdf_ingester` re-scanned the input directory, re-discovered the same 28 un-ingested PDFs, crashed on splitting, and retried them indefinitely.

### Incident Impact
- **Database integrity**: No corrupted rows were inserted; zero API spend occurred.
- **Pipeline progress**: Approver and syncer workers continued running, but ingestion was stalled on these 28 PDFs and the logs were polluted with repeated traceback errors.
- **Affected documents**: Exactly 28 PDFs across `physics`, `chemical-sciences`, `earth-and-related-environmental-sciences`, `electrical-electronic-information-engineering`, and `mathematics`.

---

## 2. Technical Root Cause Analysis

### 2.1 The ASCII C0 Numbered-List Crash
CyberLeninka and older digitized academic PDFs frequently contain unprintable ASCII C0 control characters:
- `\x1c`: File Separator (FS, ASCII 28)
- `\x1d`: Group Separator (GS, ASCII 29)
- `\x1e`: Record Separator (RS, ASCII 30)
- `\x1f`: Unit Separator (US, ASCII 31)

When PyMuPDF extracted text from these PDFs, these control bytes appeared directly before numbers in list markers and section headings (e.g. `\x1d78.`, `\x1c8.`, `\x1e3.`).

During sentence chunking (`translate_text.split_into_chunks`), PySBD's `lists_item_replacer.py` executed:
```python
# pysbd/lists_item_replacer.py line 114:
list_array = list(map(int, list_array))
```
Because `\x1d` is a non-word separator, PySBD matched `\x1d78` as the list item integer. Calling `int('\x1d78')` threw `ValueError: invalid literal for int() with base 10: '\x1d78'`.

### 2.2 Unquarantined Failure Loop
When `_split_paragraph()` raised an uncaught `ValueError`:
1. `_ingest_one()` terminated without writing a row to `documents`.
2. `ingest_new_pdfs()` logged `Failed to ingest {rel_path}: {e}`.
3. On the next cycle 30 seconds later, `discover_pdfs()` found the PDF was not in `Document.rel_path`, and re-attempted ingestion.

---

## 3. Engineering Resolution

### 3.1 Shadow-String Span Segmentation ([`translate_text.py`](file:///home/dev/projects/quick_pipeline/translate_text.py))
Per `CONVENTIONS.md:61–65`, cleaning and filtering belong strictly to the approver's source gate, not the ingester. Pre-sanitizing text would destroy corruption evidence, allowing severely degraded text (>50 control bytes) to evade `source_gate` filtering.

To prevent third-party parser crashes while preserving exact source text:
```python
# translate_text.py
sanitized = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", paragraph)
span_seg = _get_span_segmenter_for(paragraph)
try:
    spans = span_seg.segment(sanitized)
    sentences = [
        paragraph[span.start:span.end].strip()
        for span in spans
        if paragraph[span.start:span.end].strip()
    ]
except Exception:
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", paragraph) if s.strip()] or [paragraph]
```
- **Same-length shadow string**: Single C0 characters are replaced by single spaces ` `, keeping character offsets identical.
- **Offset slicing**: Sentence boundaries are sliced from the **original raw paragraph** (`paragraph[span.start:span.end]`), retaining all original bytes, soft hyphens (`\x16`, `\x1a`), and control characters for downstream gating.

### 3.2 Ingestion Quarantine & Pool Fault Isolation ([`pdf_ingester.py`](file:///home/dev/projects/quick_pipeline/pdf_ingester.py))
1. **Document Quarantine**: Any unhandled document extraction or chunking error is caught and committed as `DocumentStatus.QUARANTINED` (`quarantine_reason="unexpected_ingest_error: {e}"`). The PDF will not be retried on subsequent cycles.
2. **Infrastructure Fault Isolation**: Process pool failures (`BrokenProcessPool`, `ProcessPoolShutdown`) are explicitly re-raised rather than quarantined, ensuring that transient system faults do not permanently quarantine healthy PDFs.

---

## 4. Production Verification (`hrms-wsl`)

The fix was shipped to `hrms-wsl` via `./deploy.sh`. A one-off ingestion pass was executed against the 28 PDFs:

```text
Starting one-off ingest of remaining PDFs with new code...
Done! Successfully ingested 28 new PDFs.
```

### Verification Results:
- **Total PDFs**: 66,114 → **66,142** (+28 PDFs).
- **Active Documents**: 53,960 → **53,988** (+28 active documents).
- **Total Chunks**: 4,871,681 → **4,873,145** (+1,464 chunks extracted and queued).
- **Log Health**: 0 `Failed to ingest` errors in `logs/quick_pipeline.log`.

---

## 5. Operator Runbook: Pipeline Monitoring

### 5.1 Real-Time Interactive Dashboard (`watch_pipeline.py`)

Run the terminal UI dashboard to inspect pipeline progress in real time:

```bash
# Interactive live mode (refreshes every 3 seconds, exit with Ctrl+C):
uv run python scripts/watch_pipeline.py

# Single-shot snapshot (for scripting, cron, or logging):
uv run python scripts/watch_pipeline.py --once

# Custom refresh interval:
uv run python scripts/watch_pipeline.py --interval 5.0
```

#### Key Dashboard Metrics:
| Panel | Metric | Description |
|---|---|---|
| **1. Chunk Gate & Approval** | Total Chunks | Total extracted chunks in the database. |
| | Evaluated | Chunks reviewed by the gate (`approved IS NOT NULL`). |
| | Approved (✓) | Chunks accepted for translation. |
| | Rejected (✗) | Chunks filtered out by the deterministic source gate. |
| | Pending Eval (⏳) | Chunks waiting for approver evaluation. |
| **2. Execution Lifecycle** | Queue (Pending) | Approved chunks waiting for batch submission. |
| | Submitting | Chunks currently being packaged into batch JSONL. |
| | Submitted | Chunks actively in-flight with OpenAI Batch API. |
| | Done (Translated) | Chunks with completed Persian translation (`fa_text`). |
| **3. OpenAI Batches & Files** | Active Batches | Batches in `validating`, `in_progress`, or `finalizing`. |
| | Completed Batches | Batches processed and synchronized. |
| | In-Flight Requests | Number of individual requests open at provider. |
| | `final_translations.csv` | Raw output CSV row count and disk size. |
| | `preprocessed_translations.csv`| Cleaned, publication-ready dataset size. |
| **Domain Progress** | Per-Domain Table | Volume, approval %, pending, and done rows by domain. |
| **Throughput & Velocity** | Eval Velocity | Chunks evaluated per second and per minute. |
| | Completion ETA | Estimated time until all pending chunks are evaluated. |
| **Daemon Health** | Process Status | Monitored daemon PID, memory (RSS MB), and uptime. |

### 5.2 Deep Ingestion Health Audit (`check_ingestion_health.py`)

Run this tool to audit process deduplication and disk-vs-DB alignment:

```bash
# Run one-off audit:
uv run python scripts/check_ingestion_health.py

# Continuous monitoring:
uv run python scripts/check_ingestion_health.py --watch
```

### 5.3 Offline Zero-Spend Approver (`drain_approver.py`)

To evaluate and filter chunks through the deterministic source gate without running the full daemon:

```bash
uv run python scripts/drain_approver.py --max-chunks 50000 --workers 8
```
This evaluates pending chunks in parallel with zero LLM API calls and zero financial spend.
