# Books PDFs vs the pipeline — ingest + source gate measurement

Measured 2026-08-02 on `feat/books`, one sample PDF per domain directory under
`books/`. Analysis only: no database, no chunk cache, no translation, no batch
submission, and no change to any pipeline rule. Scripts:

- `scripts/books_readiness_report.py` — the production-side script (see below).
- `analysis/analyze_books.py` — dev deep dive (chunk-length distribution,
  advisory quality flags on approved chunks, plain-vs-pymupdf4llm comparison,
  verbatim samples).

Both replay the real code paths — `extractors.extract` with the configured
`source.extraction_fallback`, the ingester's quarantine checks,
`translate_text.split_into_chunks` / `split_markdown_into_chunks`, and
`source_gate.source_gate_reason` with the config the approver loads.

## Headline result

| metric | value |
|---|---|
| documents analysed | 10 (2 more skipped, see below) |
| ingested (no quarantine) | 9/9 attempted |
| pages | 4,867 |
| chunks | 7,830 |
| gate-approved | 7,237 (92.4%) |
| approved dense chars | 7.55 M (rejected 0.36 M) |
| max doc glyph explosion | 0.161 (threshold 0.5 — fallback never fired) |
| approved but < 100 chars | 879 (12.1% of approved) |
| approved with no advisory quality flag | 5,677 (78.4% of approved) |

Books behave like the article/thesis class the pipeline was built for, **not**
like the standards class. Every document has a healthy text layer, the
glyph-explosion defect that broke the standards corpus does not appear (max
0.161 against a 0.5 trigger), and no document was quarantined.

Per-domain approval rate: 82.9% (Computer Science) – 100% (Energy Engineering).

## Gate rejections (7,830 chunks)

| reason | chunks | share |
|---|---|---|
| approved | 7,237 | 92.4% |
| low_english_latin_signal | 153 | 2.0% |
| extraction_exploded | 146 | 1.9% |
| digit_dominated | 93 | 1.2% |
| repeated_character_run | 79 | 1.0% |
| toc_index | 35 | 0.4% |
| reference_like | 27 | 0.3% |
| too_many_urls | 23 | 0.3% |
| too_many_dois | 17 | 0.2% |
| non_english_language | 9 | 0.1% |
| ngram_repetition, table_like, markup_like, boilerplate, too_many_emails | 11 | 0.1% |

Spot-checking the samples, the rejects are overwhelmingly correct: display
equations laid out one symbol per line (`extraction_exploded`), symbol-only
lines, TOC leaders, bibliographies.

## Four findings

### 1. `chemistry/` and `ocean/` are silently skipped (configuration, not code)

`source.domain_dirs` in `config.yaml` maps ten directories; `books/` contains
twelve. `chemistry` and `ocean` have no mapping and no entry in `domains.json`,
so `pdf_ingester.discover_pdfs` skips them with a single log warning. On the
full corpus that is two entire domains that never enter the pipeline. Nothing
fails loudly — it is one `logger.warning` per directory per process.

### 2. The same book under two domains → one copy is quarantined

`books/physics/` and `books/interdisciplinary/` hold a byte-identical copy of
Landau's *Computational Physics*. `source.duplicate_detection` (correctly)
quarantines the second one, so that book is translated under exactly one domain
label — whichever directory the walk reaches first (alphabetical:
`interdisciplinary` wins, `physics` loses). In this sample it means the Physics
domain would receive **zero** chunks. Worth deciding deliberately on the full
set, since domain labels drive `domain_clean_limits` and the export.

### 3. Fragmentation on equation-heavy books — the real cost problem

The `plain` path splits on blank lines and never re-packs (`split_into_chunks`
emits one chunk per paragraph); only the markdown path has the gate-aware
packer. A book whose text layer breaks around display equations therefore
yields hundreds of fragments:

| book | pages | chunks | approved | median approved chunk | approved < 100 chars |
|---|---|---|---|---|---|
| Engineering Vibration (Mech) | 721 | 3,044 | 2,770 | **233 chars** | 601 (22%) |
| Probability Models (Math) | 857 | 1,425 | 1,299 | 1,117 chars | 232 (18%) |
| Engineering Electromagnetics (EE) | 1,095 | 1,122 | 1,098 | 1,842 chars | 9 (0.8%) |
| Database Internals (CS) | 371 | 363 | 301 | 2,162 chars | 1 (0.3%) |

Six of the ten books sit in the healthy band (median approved chunk ~2,000
chars, <1% tiny chunks). Two are badly fragmented. A 233-char median means ~9x
more translation requests per page than a well-packed book, and the sub-100-char
chunks (`"x0 = x(0) = A sin(ωn0 + ϕ)"`, `"n=1\nEn"`, `"ANTENNA THEORY"`) are
precisely the population that comes back as untranslated echoes and is dropped
in postprocess — the standards corpus's 87% reject mode, in miniature.

`pymupdf4llm` fixes this for those books, measured with `--compare-extractors`:

| book | backend | chunks | approved chunks | approved dense chars | flagged approved |
|---|---|---|---|---|---|
| Eng. Vibration | plain | 3,044 | 2,770 | 1,025,290 | 767 |
| Eng. Vibration | pymupdf4llm | 7,360 | **382** | 1,011,860 | **36** |
| Probability Models | plain | 1,425 | 1,299 | 1,170,441 | 397 |
| Probability Models | pymupdf4llm | 9,697 | **550** | **1,205,416** | **120** |
| Database Internals | plain | 363 | 301 | 530,489 | 2 |
| Database Internals | pymupdf4llm | 531 | 319 | **612,230** | 24 |

Same text volume retained, ~7x fewer translation units, far less junk. But
`source.extractor` is `plain` and the fallback only triggers at explosion ≥ 0.5,
which these books never reach — so as configured today the pipeline takes the
worse path on exactly the books that need the better one. (Reported, not
changed: switching the default is the article/thesis regression question that
`analysis/REPORT.md` leaves open.)

### 4. `repeated_character_run` false-positives on ligature-rendered radicals

79 chunks (1.0%) are rejected for a repeated-character run. Sampling shows real
prose being lost: PyMuPDF renders a square-root overbar as a run of `ﬃ`
ligatures (`H ¼ C1 ni L ﬃﬃﬃﬃﬃﬃﬃﬃﬃﬃﬃﬃﬃﬃﬃﬃ D2 þ L2`), which trips
`filters.repetition_filter.max_repeated_char_run`. Low volume, and it is a
threshold/config matter rather than a code one, but it is a *quality* loss, not
a junk rejection.

## Advisory quality flags on APPROVED chunks

These are **not** gate rules and are not proposed as any; they size the
population the deterministic EN-only gate cannot see (valid English characters,
semantically shredded).

| flag | chunks | share of approved |
|---|---|---|
| low_prose_density | 925 | 12.8% |
| column_salad | 713 | 9.9% |
| math_debris | 615 | 8.5% |
| running_header | 189 | 2.6% |
| index_fragment | 19 | 0.3% |

78.4% of approved chunks carry no flag at all. Most of the flagged mass is
concentrated in the two fragmented books and in front matter: the biggest single
leak is **table-of-contents pages** whose page numbers sit on their own line, so
`toc_index` (which needs dotted leaders or a trailing `, 41`) does not match them
and they are approved.

## Verdict

**The pipeline can run the books class as-is.** Ingest is clean, no quarantines,
92.4% gate approval, and the failure mode that wrecked the standards corpus does
not occur. This is not a repeat of `stds/` — no new gate rules are needed to make
books safe.

Two things should be settled before a full run, in this order:

1. **Add `chemistry` and `ocean`** to `source.domain_dirs` (and `domains.json` +
   `domain_clean_limits`), or accept losing them.
2. **Decide the extractor per corpus.** For equation-heavy books, `plain`
   fragmentation is a real cost multiplier (~7x requests for the same text) and
   the quality of what gets translated is measurably worse. The cheapest honest
   option is to run the full-set script with `--extractor pymupdf4llm` and
   compare, rather than assuming either default.

Residual risk if you change nothing: ~12% of approved chunks are sub-100-char
fragments that will be paid for and then dropped in postprocess, concentrated in
a minority of books. That is waste, not corruption — the translated output stays
sound.

## Running the full set on production

```bash
# full corpus, 8 documents in parallel, resumable
uv run python scripts/books_readiness_report.py --root /path/to/books --jobs 8

# same corpus measured under the layout-aware backend, separate output dir
uv run python scripts/books_readiness_report.py --root /path/to/books --jobs 8 \
    --extractor pymupdf4llm --out-dir scripts/out/books-md
```

Read-only: it touches no database, no chunk cache, and no source file. Per-document
JSON is cached under `--out-dir/docs/`, so an interrupted run resumes (`--force`
recomputes). Outputs `summary.json`, `documents.csv` (one row per PDF with gate
reason and advisory flag columns), and per-document JSON with samples.

What to look at first in the summary: `quarantined`, `unmapped_directories`,
`duplicates_would_quarantine`, `fragmented_documents`, then `approved_pct` and
`approved_tiny_chunks`.
