# quick_pipeline

Translate domain-categorized English and Russian academic PDF documents into Persian with the
OpenAI Batch API. A port of the s2orc v1 translation pipeline with PDF
directories replacing parquet shards as the input source, featuring configurable
multi-language pairs (`en->fa`, `ru->fa`), script-aware pre-translation gating, and
math-safe fidelity preservation.

PostgreSQL is the durable source of truth: every chunk's state, translation,
and batch linkage lives in the database, so the daemon can be killed and
restarted at any point without losing data. Batch input files are kept on
disk, and every completed batch is appended incrementally to the output CSVs.

## Pipeline overview

```
input_root/<domain_dir>/**/*.pdf
        │  pdf_ingester: PyMuPDF extract → quarantine scanned (or OCR) → pysbd chunking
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
- **CSV columns**: `id,en,fa,domain,source_sha256`.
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
| | `min_chars_per_page` | Below this average, a PDF is quarantined as scanned — or recovered via the optional `source.ocr` service. |
| | `domain_dirs` | Explicit `dir_name: Taxonomy Domain` map. |
| | `extractor` | PDF text backend: `plain` (default), `pymupdf4llm`, or `docling` (prod-only). See ARCHITECTURE §19. |
| | `extractor_options` | Per-backend options (e.g. docling `artifacts_path`, `do_ocr`). |
| | `extraction_fallback.enabled` | Re-extract a document whose text came out glyph-exploded (default true). ARCHITECTURE §19.5. |
| | `extraction_fallback.max_doc_explosion` | Single-char-line ratio that triggers the fallback (default 0.5; broken docs measure 0.910–0.993, healthy ones 0.00–0.19). |
| | `extraction_fallback.backend` | Backend used for the retry (default `pymupdf4llm`). |
| | `extraction_fallback.backend_options` | Options passed to that backend. |
| | `extraction_fallback.quarantine_when_unresolved` | Quarantine when the fallback ran and the text is still exploded (default true) — the OCR fallback only covers the `no_text_layer` check. |
| | `repeated_glyph_cleanup.enabled` / `min_run` | Opt-in ingest cleanup for running-header glyph junk (`櫁櫁櫁…`): drop runs of one content character at or above `min_run` (default 8) before splitting. Punctuation/rule runs are preserved. Default off; enabled on `zh_books_pipeline`. ARCHITECTURE §19.10. |
| | `ocr.enabled` / `ocr.base_url` / `ocr.timeout_seconds` | Optional dots.ocr service (e.g. `http://127.0.0.1:50005`) for scanned PDFs at the no-text-layer check (default disabled). ARCHITECTURE §19.9. |
| | `ocr.quality_gate.enabled` / `ocr.quality_gate.config` | LLM judge over the OCR'd chunks. **On by default when `ocr.enabled` is true** — the default shape is the minimal safe one: Gemma4 alone (`config` names the judge LLM section, default `local_gemma`), `mode: reject`, no second judge; `enabled: false` runs OCR ungated. Dirty chunks are dropped + logged to `reject_log`; judge outage quarantines the document (fail-closed, so the judge endpoint must be reachable). Opt-in extensions (measured split): `mode: repair` adds one LLM repair attempt per dirty chunk (repairer → math-span invariance → verifier re-judge; `repair_config`/`verify_config`, default `local_qwen`); `judge2_config` (e.g. `local_deepseek`) OR-rejects with a second judge that catches proper-name garbles the primary misses. Every gated chunk (kept or rejected) is persisted with its full original text to `store_dir` (default `<chunks_dir>/ocr_store`), so rejected OCR text can be completed later without re-OCR (`scripts/complete_rejected_chunks.py`). ARCHITECTURE §19.9. |
| | `duplicate_detection.enabled` | Skip a PDF whose sha256 matches an ACTIVE document, recording a QUARANTINED row (default true). ARCHITECTURE §19.6. |
| `translate` | `backend` | Translation execution backend: `batch` (default, OpenAI Batch API), `codex` (per-chunk via OpenAI Codex CLI), or `normal` (one synchronous chat completion per chunk). |
| | `source_language` | Source language code/name (`en`, `ru`, `zh`, or `fr`, default `en`). Parameterizes system prompts for the translation and approver workers, the script gate, and the document-level language quarantine. |
| | `target_language` | Target language code/name (`fa`, default `fa`). |
| `translate.codex` | `model` | OpenAI model for Codex CLI (default `gpt-6-luna`). |
| | `reasoning_effort` | Reasoning effort: `off`/`none` (disabled) or `low` (light reasoning). |
| | `proxy` | HTTP/HTTPS proxy URL for Codex requests (default `http://127.0.0.1:10808`). |
| | `bin_path` | Codex CLI executable path or name (default `codex`). |
| | `workers`, `batch_size` | Concurrency and locked chunk batch size for the extraction cycle. |
| `translate.normal` | `workers` | Concurrent synchronous chat-completion requests (default 8). |
| | `batch_size` | Chunks locked per extraction cycle (default 500). |
| | `extra_body` | Extra JSON fields merged into every chat-completions request through the SDK's `extra_body` (e.g. `reasoning_effort: none` to silence a reasoning model on a vLLM-style gateway). Default `{}`. |
| `translate.llm` | `model`, `base_url`, `timeout`, `max_retries` | OpenAI client settings (used when `backend: batch` or `normal`). |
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
| `translate.approval` | `source_gate.enabled` | Deterministic script-aware junk filter (thresholds from `preprocess_translations.yaml`). |
| | `llm.enabled`, `llm.config` | Optional semantic approval LLM (section name, e.g. `llm_a`). |
| | `batch_size`, `workers`, `max_per_cycle` | Approval throughput knobs. |
| `translate.postprocess` | `export_path` | Raw incremental CSV (every successful translation). |
| | `preprocessed_path` | Cleaned incremental CSV (rows that pass the preprocess filters). |
| | `preprocess_config` | Shared thresholds file, also used by the source gate. |
| `local_gemma` / `local_qwen` | `base_url`, `model` | Optional local LLM profiles (e.g. Gemma 4 / Qwen served via local vLLM) for offline review and evaluation. |

`preprocess_translations.yaml` holds all normalization/filter/dedup thresholds
used both by the pre-translation source gate and the post-translation cleaning
pass. Keep the two pipelines agreeing by editing only this file.

Standards-specific gate rules live there too, each with an `enabled` flag and
thresholds (ARCHITECTURE §19): `foreign_language_filter` (lingua / script-aware
source check), `boilerplate_filter` and `toc_index_filter` (dominance-based), and
`extraction_integrity_filter` — the backstop for glyph-exploded text, whose
primary defence is `source.extraction_fallback` in `config.yaml`.

### Multi-Language & Russian (`ru→fa`) Academic Ingestion

The pipeline supports English, Russian, Chinese, and French scientific literature, configured via `config.yaml` (`translate.source_language: ru` / `zh` / `fr`, `translate.target_language: fa`) and `preprocess_translations.yaml`. Chinese specifics are described in the section below; French has its own section after it.

Key features for Russian academic ingestion (e.g., CyberLeninka papers):
- **Dynamic Sentence Boundary Disambiguation (SBD)**: Sentence chunking automatically selects the `pysbd` Russian segmenter (`ru`) when Cyrillic prose is detected, keeping multi-token academic abbreviations intact (`т.е.`, `и т.д.`, `рис. 1`, `табл. 2`, `см.`, `с. 88–94`).
- **Resilient Sentence Splitting & C0 Control Character Protection**: Academic PDFs often contain unprintable ASCII C0 control characters (`\x1c`, `\x1d`, `\x1e`, `\x1f`) embedded directly before numbers in list markers or headings (e.g. `\x1d78.`). `_split_paragraph()` uses shadow-string span segmentation: C0 control bytes are replaced with spaces in a shadow string of identical length for `pysbd` boundary calculation, avoiding `ValueError: invalid literal for int() with base 10` crashes in `lists_item_replacer`, while slicing from the original raw text to preserve all corruption evidence intact for the source gate (`CONVENTIONS.md`).
- **Unhandled Ingestion Quarantine & Loop Guard**: Unexpected exceptions during extraction or splitting are caught and persisted as `DocumentStatus.QUARANTINED` (`unexpected_ingest_error: ...`), completely preventing infinite retry loops where un-ingested files are re-processed every 30 seconds.
- **PDF Control Character De-Hyphenation**: Cyrillic PDF soft-hyphen breaks (extracted as `\x1a\n` or `\x16\n`) are re-joined into clean words (`облуче\x1a\nния` → `облучения`), without inserting hyphens or altering column breaks (`\x0c`).
- **Script-Aware Source Gating**: The deterministic pre-translation gate verifies that source text carries sufficient Latin or Cyrillic content (`min_source_cyrillic_ratio: 0.30` in `preprocess_translations.yaml`).
- **Russian Academic Bibliography & Affiliations**:
  - `REFERENCE_ENTRY_RE` recognizes GOST numbered citations (`1. Иванов И. И.`) in addition to bracketed styles (`[1] Author`), supporting Cyrillic letters including `Ё` and `ё`.
  - `affiliation_keywords` includes Russian inflected forms (`института`, `кафедры`, `университета`, `факультета`, `лаборатории`, `академии`).
  - Publisher boilerplate detection filters CyberLeninka, Open Access, and Russian copyright stamps (`все права защищены`, `киберленинка`).
- **Aligned Artifact Thresholds**: `max_email_count: 2` permits a single author contact footnote without triggering false post-translation rejections due to source/target duplication.

### Chinese (`zh→fa`) Academic Ingestion

Set `translate.source_language: zh` in `config.yaml`. The CJK settings in
`preprocess_translations.yaml` control the Chinese-specific filters.

- **Chinese-only corpus gate (document level)**: `source.min_doc_han_ratio`
  (default 0.15) quarantines a PDF that is not Han-dominant, and
  `source.max_doc_kana_share` (default 0.20) quarantines a kana-heavy document as
  **Japanese**. This is a *document* decision: a Chinese paper quoting Japanese
  paragraphs measures well under the kana share, while a Japanese paper sits at
  ~0.35+. It applies to every Chinese PDF that passes the ingester's
  `min_chars_per_page` check, including short ones (the 100-character guard is
  Russian-only). Reason recorded: `foreign_language_document (...)`.
- **Chunk-level script gate**: `source_script_ok` requires
  `filters.language_validation.min_source_han_ratio` (0.30, 0.20 for short text).
  The ingester uses layout boundaries to isolate labeled English and Japanese
  abstracts before chunking, even on the same page as Chinese prose. Approval
  and CSV cleaning reject Japanese prose at 10 kana and 20% of Han + kana by
  default. Bounded inline Japanese quotations in Chinese prose remain eligible.
- **Persian target script**: The shared CSV cleaner applies
  `filters.language_validation.max_target_han_span` (default 12) to both single
  Han spans and the total copied Han across prose fragments separated by
  measurements or acronyms. Exact source links and TeX, and short source names
  in quotes or parentheses, remain eligible.
- **Word counting**: `preprocess_translations.word_count` and
  `math_protection.meaningful_prose_word_count` count each Han character as a
  word, so Chinese prose is not mistaken for a short/formula-only fragment.
- **Sentence splitting**: the configured `translate.source_language` selects the
  splitter: a zh pipeline uses the `pysbd` `zh` segmenter and slices the original
  paragraph at sentence boundaries (no re-join), so spaces and line breaks around
  Latin spans survive and the chunks re-join byte for byte. en/ru pipelines keep
  the legacy per-paragraph English/Russian choice even when a paragraph quotes
  Han, so their chunk boundaries are unchanged.
- **Length caps**: zh→fa expands far more than en/ru→fa (one Han character ≈ one
  Persian word), so `filters.pair_consistency.max_fa_cjk_en_char_ratio` (8.0) and
  `max_fa_cjk_chars` (16000) give CJK pairs the extra room.
- **TOC / bibliography**: the TOC index rule recognizes `……` leaders; a
  standalone Chinese heading (`参考文献`, `引用文献`, `参考资料`, or Markdown
  `# 参考文献`) is rejected regardless of the word-count limit. Plain and Markdown
  ingestion isolate recognized reference runs before chunking, including across
  page breaks in `plain` and `pymupdf4llm`. A running header with volume/page
  labels can connect consecutively numbered entries at a page break. Appendix
  headings such as `附录A原始数据说明` close the reference run. If a section exceeds
  `max_chars`, approval checks it after rejoining its cached fragments. A Chinese
  entry counts toward the density thresholds only when a line-start `[n]` marker
  is followed by Han **and** the whole entry (continuation lines joined) carries
  bibliographic evidence: a
  GB/T 7714 type suffix in citation context (a plausible author field, then
  `[J].` / `[M]。` / `[EB/OL]`, then a full bibliographic field: a complete
  place:publisher pair, a name followed by a comma and a publication year or
  newspaper `YYYY-MM-DD` date, an access date, or a URL), or a year with
  volume/page fields. Prose that wraps before a citation marker, has a decimal
  point before the title, names a matrix `[XYZ]`, ends a sentence with a matrix
  `[C]。`, follows one with a colon label such as `需要注意：…`, or carries an
  experiment date or organisation word such as `大学生` stays eligible. Publisher
  names must be complete (`出版社`, `大学出版社`, `書店`, `書局`, `公司`,
  `研究院`, …); `出版` alone counts only with a publication year, since it is
  also a verb (`尚未正式出版。`). A publication year must end its field
  (`2023,`, `2020.`, `2021年。`), so a measurement date such as `2021年3月15日`
  is not evidence. Newspaper name/date fields accept a comma or a full stop
  separator and an optional edition after the date (`(08)`, `(A08)`,
  `（第08版）`), with both `.` and `。` delimiters and wrapped dates. The
  masthead+date field must close the entry: a prose label that keeps running
  past the date (`校准日期，2021-03-15。第一组试验…`) is not evidence, while
  structured trailing metadata still counts: an attached URL
  (`www.bjnews.com.cn/detail/archive(新闻).html`, `https://…`), a language note
  (`(In Chinese).`, `（繁體中文）。`, `（中文，附英文摘要）。`), in either order
  with whitespace between them, or both. URLs can include internal commas,
  semicolons and balanced parentheses. Adjacent Chinese punctuation still
  separates the link from prose. Other parenthesised notes (a lab observation)
  are prose. An online-first journal field (name + full date after `[J]`) needs
  the DOI or URL to start directly after the date's close (period or comma).
  Latin journal titles keep title punctuation (a colon, an internal comma, a
  standalone `&`: `Transportation Research Part C: Emerging Technologies`,
  `Earth, Planets and Space`, `Materials & Design`), and a period is an
  abbreviation marker only on a capitalized token followed by a capitalized
  word (`J. Bridge Eng.`, `J. Comput. Phys.`, `J. Geophys. Res.`). A lone
  period token can end a sentence (`constant.`, `FEM.`, `May.`), so it needs
  journal-name evidence. A title may contain a single abbreviation (`Opt. Express`)
  or an interior initial (`Eur. Phys. J. C`). Entry-end, identifier, and trailer
  checks use match offsets, and a trailer URL stops at a bracketed type marker to
  avoid rescanning overlapping entry tails.
- **Book running headers**: some Chinese book PDFs map a running header/footer
  glyph to one arbitrary character repeated dozens of times (`櫁櫁櫁…`). The
  paragraph is otherwise clean, but `repeated_character_run` rejects every
  chunk carrying the header, so one 192-page book approved only 5% of its
  chunks. `source.repeated_glyph_cleanup` (opt-in, `enabled: true`,
  `min_run: 8`) strips such runs at ingest before splitting; punctuation and
  rule runs are preserved. Enabled on `zh_books_pipeline` (7 books cleaned,
  the worst going 5% → 94% approved). Default off so existing sources stay
  byte-identical.
- **Prompts**: `translate_batch.build_system_prompt` and
  `worker_approver.build_approval_prompt` name `Chinese` as the source language.

**Existing Chinese caches:** While submissions are paused, run
`uv run python regate_approved_chunks.py` from the instance directory. Review
the counts, then rerun with `--apply` to block pending approvals for bibliography
fragments that the current gate finds in adjacent cached chunks, including when
ingestion recorded no section breaks. If a cached chunk mixes body prose with
references or a foreign abstract, re-ingest its PDF to separate them. Ingestion
skips paths already in the database. Use a fresh instance for those PDFs if
you need to retain existing translations, or see the domain-scoped
[reset instructions](#restarting-a-corpus-from-scratch).

### French (`fr→fa`) Academic Ingestion

Set `translate.source_language: fr` in `config.yaml`. French shares the Latin
alphabet with English/German/Spanish/Italian, so its identity checks are
lingua-based; a Latin-script floor is used only to reject non-Latin documents.

- **Sentence splitting**: a `fr` pipeline always uses the `pysbd` French
  segmenter, so French abbreviations and quotation marks (`M.`, `Dr`, `par ex.`,
  `« … »`) do not split sentences. French never switches per paragraph from
  script detection; en/ru pipelines keep their legacy per-paragraph choice. See
  [translate_text.py](translate_text.py) `_split_language`.
- **Script gate**: `source_script_ok` applies the Latin floor
  (`filters.language_validation.min_en_latin_ratio`, 0.30 / 0.20 short). French
  identity is decided by the lingua rules below.
- **Chunk language gate**: `foreign_language_allowed` returns `["French"]` for
  an `fr` pipeline, independent of the shared `allowed` list in
  `preprocess_translations.yaml`. English abstracts and quoted English passages
  inside a French paper are rejected `non_english_language`; only French prose is
  translated.
- **Document-level quarantine**: `source_document_language_reason` first applies
  `source.min_doc_latin_ratio` (0.15), so a Russian/Chinese/Arabic PDF is
  quarantined `foreign_language_document (latin_ratio=…)` before lingua (its
  candidate set cannot classify those scripts). It then samples up to three
  windows (start, middle, end) with lingua and quarantines only when **no window
  is French** and at least two windows are confidently another language (one
  window is enough for a short document). Windows shrink to a third of a
  4,001–7,999 character paper so an English title/abstract page cannot occupy
  every sample. Reason: `foreign_language_document (lingua=english conf=1.000)`.
  This is deliberate: HAL-style French papers often open with an English
  title/abstract page and must stay ACTIVE. Without `lingua-language-detector`
  the check is inert, like the en/ru lingua rule.
- **Markdown packing**: a `fr` pipeline injects its source language into the
  ingest-time block gate, so French prose packs up to `max_chars` while English
  abstract blocks are isolated. The section-break gate stays Chinese-only.
- **Bibliography and affiliations**: `REFERENCE_HEADING_RE` matches
  `Références`/`Bibliographie`, `REFERENCE_ENTRY_RE` covers accented French
  initials and surnames, and `affiliation_keywords`/`boilerplate_terms` include
  French institutional terms and standalone headings.
- **Prompts**: the translation system prompt names `French academic and
  scientific text`, and the approval prompt names `from French to Persian`.
- **Corpus mapping**: the HAL corpus is copied as
  `pdfs/<Pipeline Domain>/<English Subfield>/`; a `source.domain_dirs` entry per
  top-level domain is enough because the ingester walks one level deeper.
  [docs/fr_domain_mapping.json](docs/fr_domain_mapping.json) records the
  dir → domain/subfield mapping, and `domains.json` carries the new
  `Life Sciences` domain used by the HAL `sdv` tree.

### Mathematics and LaTex training pairs

Equation-bearing prose is retained for translation fine-tuning. `pylatexenc`'s
LaTeX parser identifies structured TeX spans (`$...$`, `\(...\)`, `\[...\]`,
and common display environments); the target must contain the exact same raw
spans in the same order. Each cleaned row records `math_parse_status`,
`math_span_count`, and `math_match_status` for auditing.
Both CSV paths compare raw TeX and normalize only the surrounding prose, so
compatibility characters such as `（cm³）` survive cleaning. With exact math
matching enabled, rows are rejected if normalization changes which TeX spans
are recognized, for example by folding full-width dollar signs into delimiters.
Formula-only samples are rejected before translation, saving an API request;
they do not teach prose translation. The pipeline deliberately does **not**
infer or repair broken PDF/OCR notation. Parser failures are marked
`untrusted`, retained only when the surrounding prose passes ordinary quality
filters, and should be sampled during audit.

The cleaned CSV schema includes the three math-audit columns. After upgrading,
rebuild `preprocessed_translations.csv` from the database export before starting
the daemon; the incremental writer refuses to append metadata rows to the old
four-column file.

When generating synthetic translations with math protection enabled, protect
each recognized literal TeX span with a deterministic placeholder, translate
only the remaining prose, validate the exact placeholder sequence, then restore
the original bytes before writing the final training pair. Store restored
TeX—not placeholders—in the fine-tuning dataset. Protected provider payloads
contain the masked `target` and `math_contract_version: 1`; they never contain
raw spans or the durable manifest. With protection disabled, the established
`protected_math` request shape remains in use for compatibility.

Only recognized literal TeX is protected. Compiled-PDF rendered equations that
are not present as literal TeX cannot be reconstructed or guaranteed by this
feature.

### Per-Chunk Translation with OpenAI Codex CLI (`codex`)

As an alternative to the asynchronous OpenAI Batch API (`backend: batch`), `quick_pipeline` can translate texts synchronously on a per-chunk basis using OpenAI's **Codex CLI** (`backend: codex`).

Key capabilities:
- **Model**: Uses OpenAI's `gpt-6-luna` (or other configured models).
- **Reasoning Effort Control**: Supports `off`/`none` (disables reasoning tokens, `reasoning_output_tokens: 0`) and `low` (light reasoning).
- **Outbound Proxy Routing**: Routes requests through the configured proxy (default: `http://127.0.0.1:10808`) via standard proxy environment variables.
- **Account Auth**: Inherits active login credentials directly from `~/.codex/auth.json` on the host, without requiring standalone `OPENAI_API_KEY_*` environment secrets.
- **Math Protection Compatibility**: Fully preserves literal TeX and mathematical formulas by masking spans (`__QP_MATH_*__`), verifying candidate output against the durable manifest, and byte-for-byte restoring equations into formal Persian.
- **In-Flight Canonical Deduplication**: Chunks sharing identical source text within an extraction cycle only query Codex once, immediately fanning out the restored result to waiting duplicate chunks.

To activate, set `translate.backend: codex` in `config.yaml`:

```yaml
translate:
  backend: codex
  codex:
    model: gpt-6-luna
    reasoning_effort: low  # 'off' / 'none' or 'low'
    proxy: "http://127.0.0.1:10808"
    workers: 2
    batch_size: 50
```

To run the live canary evaluation:

```bash
uv run python scripts/codex_translation_canary.py --model gpt-6-luna --effort low --workers 2
```

See [OpenAI Codex CLI Translation Option](docs/CODEX_TRANSLATION_OPTION.md) for complete details.

### Non-Batch OpenAI-Compatible Backend (`normal`)

Use `backend: normal` when the configured endpoint supports
`/v1/chat/completions` but not the OpenAI Batch API (`/v1/files`,
`/v1/batches`) — for example a local vLLM server. Each locked chunk produces
the exact same request body that the batch path would have written into its
JSONL input file (model, temperature, JSON schema, system/user messages, and
the math-protection payload), sent one call at a time through the OpenAI SDK.
Requests run concurrently up to `normal.workers`; the audit JSONL of the
prepared lines is kept under `translate_batches/`.

```yaml
translate:
  backend: normal
  normal:
    workers: 8
    batch_size: 500
    extra_body: {}   # provider-specific JSON fields, see below
```

The normal backend uses `translate.llm` for `base_url`, `model`, keys and
retries. It applies the same math masking/validation/restoration contract and
the same canonical-deduplication and chunk-retry rules as `codex`.

`normal.extra_body` is merged into the JSON payload of every request (it never
touches the batch-line body, the system prompt, or the math contract). Use it
for knobs the OpenAI request schema does not model. The common case is a
reasoning model served by vLLM/SGLang: without a hint it spends hundreds to
thousands of hidden reasoning tokens per chunk — minutes per request — and can
hold a connection open until the client timeout, which looks like a hung
daemon (`0` translations per cycle, sockets open, no `200` in the log).

```yaml
translate:
  normal:
    extra_body:
      reasoning_effort: none   # 0 reasoning tokens on deepseek-4.1-flash
```

Measured on `fr_papers_pipeline` (Dec 17 2026): a 3–4k-character chunk took
15–170 s with 600–13,600 reasoning tokens by default, and 14–17 s with
`reasoning_effort: none` at 8-way concurrency, producing full-length output
(3.2k Persian characters). Gateways that do not accept the field may reject or
ignore it — leave `extra_body` empty unless the endpoint documents it.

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

Note: this re-gates the **cached** chunk text. It cannot help when the cached
text itself is damaged (glyph explosion) — that needs re-ingestion, below.

Note: `approved=false` has two possible authors — the source gate and the
approval LLM — and no reason is stored on the row, so a query cannot tell them
apart. If the approval LLM was enabled when the corpus was approved, resetting
reinstates its *semantic* rejections as well; with `approval.llm.enabled: false`
they then reach translation ungated. Confirm which authored them before
`--apply`. `approved=false → NULL` is not reconstructible afterwards, so snapshot
the ids first:

```sql
CREATE TABLE reapprove_backup AS
SELECT id FROM chunks WHERE status = 'PENDING' AND approved = false;
```

### Analysis and investigation scripts (`scripts/`)

Standalone, read-only, no DB or pipeline state. Run from the repo root against
exported CSVs and PDFs — safe on a workstation with prod exports copied over.

| Script | Purpose |
|---|---|
| `analyze_translation_rejections.py` | Replays the real postprocess filters over a final-translations CSV: reason counts (first-match / any-match / sole-cause), per-domain and per-corpus breakdown, samples. |
| `analyze_reject_causes.py` | Upstream cause buckets (untranslated passthrough, no-Persian, glyph-exploded source) plus `--gate-replay` to re-run `source_gate` on the English side. |
| `analyze_corpus_duplication.py` | Separates whole documents ingested twice from repeats inside one document. |
| `audit_translation_quality.py` | Scores an exported translation CSV against the 13 known data defects (OCR soup, chunk-cut sentences, hard wraps, running headers, metadata blocks, author bios, reference lists, collapsed tables, caption-only rows, fragments, multi-section chunks, wrong source language, Persian hamza seats). Deterministic by default; `--llm-mode candidates` adds an opt-in LLM judge on flagged rows. Read-only, writes below `--out-dir` only. |
| `repair_persian_hamza.py` | Dry-run planner for the hamza-seat repair: reports which rows and words the word list would rewrite, writes `repair_report.md` + `repair_plan.json`, and verifies the input's SHA-256 is unchanged. No `--apply` yet. |
| `smoke_extractor_compare.py` | Compares extraction backends end-to-end (`--backends plain,pymupdf4llm,docling`). Read `dense_chars` and `expl+appr`, never `clean%` — see ARCHITECTURE §19.5 and REPORT §13.4. |
| `dump_gate_samples.py` | Prints and writes the actual chunk text per gate verdict, so "why did the gate drop 4,308 chunks" is answerable by reading them. |
| `reset_pipeline.py` | Clears DB rows and on-disk artifacts together for a clean re-ingest (below). |
| `review_non_approved_sources.py` | Reviews chunks the gate did not approve. |
| `export_gate_bundle.py` | Packages one or more documents' gate evidence for another machine: chunk cache, DB rows, a gate replay done on that box, both YAML snapshots, git revision, PDF hashes. Needs the DB; SELECTs only. |
| `compare_gate_bundle.py` | Diffs a bundle against the local checkout and attributes any divergence to data, config, or code. No DB. |
| `analyze_russian_probe.py` | Zero-credit funnel probe for Russian/Cyrillic PDFs (extraction, SBD chunking, source-gate, and postprocess simulation with synthetic perfect/echo pairs). |
| `russian_translation_canary.py` | Micro-canary translating 4 representative chunks via OpenAI API with math protection to verify live Russian translation and postprocessing. |
| `run_russian_5pdf_canary.py` | Full end-to-end 5-PDF canary: extraction, de-hyphenation, gating, live translation, postprocess filtering, and local Gemma 4 audit. |
| `diagnose_production_approval.py` | Fast read-only diagnostic analyzing approval drop rates, rejection reasons, and script metrics across the database. |
| `repair_cp1251_mojibake.py` | Detects and repairs CP1251 mojibake characters in extracted chunk cache files, requeuing recovered chunks for approval. |
| `watch_pipeline.py` | Live, interactive Rich terminal UI monitoring chunk approvals, execution queue, active batches, CSV row counts, and velocity/ETA. |
| `check_ingestion_health.py` | Read-only diagnostic tool for process deduplication, disk vs DB ingestion accounting, and batch spend verification. |
| `drain_approver.py` | Zero-spend offline approval runner utilizing the deterministic source gate without running the full daemon. |
| `fix_domain_case.py` | One-off transactional utility unifying domain casing and backing up affected rows. |

### Visual PDF investigation casebook

Generate a read-only visual dossier for a random sample of whole documents:

```bash
uv run python scripts/investigate_pdf_flow.py 5
```

The command reads the configured PostgreSQL database, chunk cache, PDF input
tree, raw export, and cleaned export. It never updates any of them. Its only
writes are a new timestamped directory under `scripts/out/`, containing:

| Output | Purpose |
|---|---|
| `index.html` | Searchable casebook: source/Persian text, pipeline state, reason, and mapping confidence for every chunk in the sampled PDFs. |
| `annotated-pdfs/*.pdf` | Source PDFs with highlighted chunks. Source-gate rejections receive a reason-specific colour; final clean chunks are green; postprocess rejections have a purple underline marker. |
| `chunks.csv` | Flat, spreadsheet-friendly chunk audit with stage outcomes, reasons, page range, and map confidence. |
| `report.json` | Full machine-readable report, including per-line PDF rectangles used to annotate the source pages. |

Use `--seed 17` for a repeatable sample, `--output /path/to/new-directory`
to choose the report location, and `--source-root`, `--chunks-dir`,
`--raw-csv`, or `--clean-csv` only when analysing copied or relocated prod
artifacts. `--db-url` overrides `POSTGRES_URL` without changing `.env`.

Sampling considers ACTIVE and COMPLETED documents that have both a matching PDF
under the current `source.input_root` and `translate_chunks/doc_<id>.chunks.jsonl`.
Therefore a request for `N` produces `N` annotated PDFs when `N` eligible
documents exist; otherwise it prints an explicit shortfall warning. This avoids
sampling historical database rows whose input tree is no longer configured.
The shortfall output separately reports `missing_pdf`, `missing_cache`, and
`missing_both`, with representative expected paths, so a source-root mismatch
can be distinguished from absent `doc_<id>.chunks.jsonl` files immediately.

```bash
uv run python scripts/investigate_pdf_flow.py 10 --seed 17
uv run python scripts/investigate_pdf_flow.py 3 \
  --source-root /srv/pipeline/thesis \
  --raw-csv /srv/pipeline/final_translations.csv \
  --clean-csv /srv/pipeline/preprocessed_translations.csv
```

The chunk cache stores text, not page coordinates. The casebook therefore
re-aligns each cached chunk against words extracted from the source PDF and
draws a highlight only when at least 70% of normalized words align in source
order. The HTML and CSV expose that confidence; an unmatched chunk is never
painted as if it were known to occur at a particular location. PDFs extracted
with a different backend or changed after ingestion can therefore have lower
coverage. A missing PDF is reported in the dossier without preventing review
of its chunk states and translations.

Source-gate reason attribution is replayed from the current deterministic gate
configuration. That is exact for the current default (LLM approval disabled).
If an earlier semantic approval LLM rejected a chunk, its reason was not stored
by the pipeline and cannot be recovered by this tool. Postprocess reasons are
replayed from the raw CSV in its original order, preserving stateful duplicate
rules; final-set membership comes from the cleaned CSV.

### Restarting a corpus from scratch

Needed after an extraction fix: the chunk cache holds the damaged text, so
re-gating cannot repair it. `reset_pipeline.py` is a dry run unless `--apply`,
and refuses to run while any provider batch is in flight (truncating then would
orphan work already paid for).

```bash
uv run python scripts/reset_pipeline.py                     # dry run, everything
uv run python scripts/reset_pipeline.py --domain "Physics"  # dry run, one domain
uv run python scripts/reset_pipeline.py --apply
```

It clears `documents`, `chunks`, `api_batches`, `translation_requests`,
`dataset_metrics` **and** `translate_chunks/doc_*.chunks.jsonl` +
`translate_batches/*` in one operation. Doing only half is unsafe: cache files
are keyed by document id, so truncating with `RESTART IDENTITY` while leaving the
files behind lets a stale file be read as a new document's text. Exported CSVs
are never touched — copy out anything you want to keep first.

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

### Russian & multi-language validation runs

Validate extraction, gating, and end-to-end translation quality for Russian academic corpora without risking credit waste:

```bash
# 1. Zero-credit funnel simulation across PDFs (probes extraction, gating, and postprocess filters)
uv run python scripts/analyze_russian_probe.py --pdf-dir /home/dev/projects/scraper/data/pdfs/physics --limit 12

# 2. Targeted micro-canary (< $0.01) verifying live prompt, math protection, and filters on 4 real chunks
uv run python scripts/russian_translation_canary.py --pdf-dir /home/dev/projects/scraper/data/pdfs/physics --key-env OPENAI_API_KEY_1

# 3. Full 5-PDF end-to-end canary evaluation with local Gemma 4 audit
uv run python scripts/run_russian_5pdf_canary.py
```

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

Re-run that migration once on a database that predates the
one-open-request-per-chunk index. **Stop the daemon first**: it settles every
unlinked `prepared` request before creating the index, which is only correct
when no extractor is mid-batch. Requests left `prepared` by a killed extractor
would otherwise block their chunk from ever being prepared again ("chunk
already has a prepared translation request"); startup recovery clears that
debris on every boot, and the index keeps it from recurring.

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
  PENDING automatically. The per-chunk backends (`normal`, `codex`) also
  release any row still in SUBMITTING at the start of every cycle, so a leak
  inside a long-lived daemon cannot strand approved chunks permanently.


Logs: console + rotating `logs/quick_pipeline.log` (10 MB × 10).

Run exactly **one** daemon per database. Nothing enforces single-daemon
operation; two submitters would double-submit the same chunks.

### Real-Time Monitoring & Operations Dashboard

To monitor pipeline operations in real time without querying PostgreSQL manually or tailing log files, use `scripts/watch_pipeline.py`. It renders a live terminal dashboard using Rich:

```bash
# Live interactive dashboard (auto-refreshes every 3 seconds):
uv run python scripts/watch_pipeline.py

# Single snapshot report (prints once and exits):
uv run python scripts/watch_pipeline.py --once

# Custom refresh interval:
uv run python scripts/watch_pipeline.py --interval 5.0
```

The dashboard displays:
1. **Chunk Approval Progress**: Evaluated vs total chunks, approved vs rejected counts and percentages, and pending unevaluated chunks.
2. **Execution Lifecycle**: Live queue counts for PENDING, SUBMITTING, SUBMITTED (in flight), DONE (translated), and FAILED.
3. **OpenAI Batch API & Output Artifacts**: Active in-flight batch count, completed batches, in-flight translation requests, and disk size/row counts for `final_translations.csv` and `preprocessed_translations.csv`.
4. **Domain Breakdown**: Tabular summary of chunk volume, approvals, rejections, and translated progress per scientific domain.
5. **Document Ingestion & Quarantine Health**: Active, completed, and quarantined PDF counts, top quarantine causes, and live evaluation velocity (chunks/sec, chunks/min) with estimated time to completion (ETA).
6. **Daemon Health**: Monitored daemon process PID, memory footprint (RSS MB), and uptime.

To run a deep offline diagnostic of ingestion deduplication, disk vs database inventory, and process trees, use `scripts/check_ingestion_health.py`:

```bash
uv run python scripts/check_ingestion_health.py
uv run python scripts/check_ingestion_health.py --watch
```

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

### Repairing stale dataset metrics

`dataset_metrics` is updated only after a completed batch has been safely
committed and handed off to both CSV exports. If that local handoff fails, the
translations remain durable but the aggregate counts can become stale. Stop the
daemon, rebuild the two CSVs if necessary, then preview the exact replacement
counts:

```bash
uv run python rebuild_dataset_metrics.py
```

After reviewing the per-domain report, atomically replace the `exported` and
`clean` metric rows:

```bash
uv run python rebuild_dataset_metrics.py --apply
```

The command uses the configured raw and cleaned CSV paths, is dry-run by
default, and never increments existing metrics. Use `--exported-path` and
`--clean-path` to reconcile rebuilt files before moving them into their normal
locations.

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

-- Send approved-but-untranslated pending chunks through approval again on the
-- next daemon tick. This deliberately excludes SUBMITTING/SUBMITTED work.
UPDATE chunks
SET approved = NULL
WHERE status = 'PENDING'
  AND approved IS TRUE
  AND fa_text IS NULL;
```

## Data safety model

- **No deletion**: done chunks keep `fa_text` in the database forever; batch
  input files and chunk caches are never removed.
- **Submission atomicity**: chunks are locked PENDING→SUBMITTING
  (`FOR UPDATE SKIP LOCKED`), moved to SUBMITTED only after the OpenAI batch
  is created, and rolled back to PENDING if any step fails.
- **Crash recovery**: startup resets stranded SUBMITTING chunks; the
  per-chunk backends additionally release leftover SUBMITTING rows at the
  start of each cycle (they commit inside the cycle, so a leftover row is
  abandoned by definition — a batch-backend row may still be in flight);
  batches already created on OpenAI keep being polled by id.
- **Silently dropped results**: chunks a completed batch never answered are
  reverted to PENDING (attempt counted).
- **Postprocess isolation**: a CSV/postprocess failure never rolls back the
  database commit of downloaded translations — they are re-exportable via
  `export_translations.py`.

## Operational notes

- **Scanned PDFs** are quarantined unless `source.ocr` is enabled, in which
  case the dots.ocr service is tried first and its output is vetted by the
  LLM quality gate (on by default: Gemma4 alone, reject mode — ARCHITECTURE
  §19.9). To retry
  already-quarantined scans (e.g. after enabling OCR):
  `python scripts/reingest_no_text_layer.py` (dry run by default, `--apply`
  to delete) — it removes the `no_text_layer` QUARANTINED rows and the
  ingester re-ingests them on the next cycle. Documents quarantined by the
  OCR quality gate retry the same way with
  `--reason-prefix ocr_quality_gate` (the OCR text is cached by sha256, so
  only the judge pass is re-paid). Chunks the gate rejected are kept in the
  per-document store (`<chunks_dir>/ocr_store/<sha256>.jsonl`, full original
  OCR text + all verdicts + the repair attempt): after upgrading the gate's
  repairer/verifier config, `python scripts/complete_rejected_chunks.py
  --apply` (dry run by default) re-runs only the repair stage over the stored
  rejects and appends the ones that now pass to their documents — no re-OCR.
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

### Math-protection acceptance coverage

The focused suite maps the product acceptance criteria to these named checks:

| Criteria | Named coverage |
|---|---|
| AC-K1–K3 | `test_mask_contract_has_closed_plain_and_protected_shapes`, `test_repeated_spans_get_unique_placeholders_and_preserve_surroundings`, `test_collision_advances_to_lowest_safe_namespace` |
| AC-K4–K6 | `test_every_protected_violation_persists_reason_and_retries_only_chunk`, `test_rejected_retry_becomes_terminal_after_fresh_syncer_restart`, `test_fresh_syncer_restores_exact_persisted_manifest_and_accepts_atomically` |
| AC-K7–K8 | `test_manifestless_legacy_math_is_accepted_only_on_exact_raw_match`, `test_protected_fanout_validates_each_duplicate_current_source` |
| AC-V1–V3 | `test_startup_record_has_documented_safe_enabled_version_shape`, `test_absent_or_disabled_protection_preserves_legacy_submission`, `test_enabled_non_math_submission_is_plain_and_durable` |
| AC-V4–V7 | `test_protected_line_masks_raw_tex_and_never_sends_manifest`, `test_enabled_gate_uses_protection_classifier_for_malformed_tex`, `test_manifestless_legacy_math_is_accepted_only_on_exact_raw_match` |
| AC-V8–V10 | `test_self_test_parser_boundary_has_deterministic_report_and_exit`, `test_cache_audit_bounds_chunks_and_reports_only_safe_identifiers`, `test_plain_operator_record_has_stable_order_and_meaning` |
| AC-V11 | The literal-TeX/compiled-PDF limitation documented in this README. |
| AC-V12 | The documented development verification sequence (`pytest`, both read-only dry runs, and `git diff --check`). |

## Dataset catalog

Aggregates fine-tuning data from multiple pipeline instances with stable
train/test splits that never move as the corpus grows. See
[docs/DATASET_CATALOG.md](docs/DATASET_CATALOG.md).

```bash
uv run python -m catalog.ingest --catalog /srv/catalog --instance physics=/srv/qp-physics
uv run python -m catalog.export --catalog /srv/catalog --out ./ft-004 --split train --run-id ft-004
```
