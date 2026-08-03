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

`pymupdf4llm` fixes this. See the full corpus comparison in the next section.
Note that `source.extractor` is `plain` and the fallback only triggers at
explosion ≥ 0.5, which these books never reach — so as configured today the
pipeline takes the worse path on exactly the books that need the better one.
(Reported, not changed: switching the default is the article/thesis regression
question that `analysis/REPORT.md` leaves open.)

### 4. `repeated_character_run` false-positives on ligature-rendered radicals

79 chunks (1.0%) are rejected for a repeated-character run. Sampling shows real
prose being lost: PyMuPDF renders a square-root overbar as a run of `ﬃ`
ligatures (`H ¼ C1 ni L ﬃﬃﬃﬃﬃﬃﬃﬃﬃﬃﬃﬃﬃﬃﬃﬃ D2 þ L2`), which trips
`filters.repetition_filter.max_repeated_char_run`. Low volume, and it is a
threshold/config matter rather than a code one, but it is a *quality* loss, not
a junk rejection.

## `plain` vs `pymupdf4llm`, whole sample corpus

Both backends run over the same 9 documents
(`--out-dir scripts/out/books` and `scripts/out/books-md`). Per-document,
plain/markdown:

| domain | chunks | approved chunks | approved dense chars | median approved chunk | approved <100 chars | flagged approved | seconds |
|---|---|---|---|---|---|---|---|
| aerospace | 388 / 1,382 | 364 / 200 | 568,510 / 565,568 | 2,064 / 3,815 | 22 / 14 | 41 / 16 | 3 / 60 |
| computer science | 363 / 531 | 301 / 319 | 530,489 / 612,230 | 2,162 / 3,395 | 1 / 25 | 2 / 24 | 3 / 46 |
| earth & environmental | 273 / 817 | 244 / 293 | 531,089 / 501,727 | 2,711 / 2,800 | 2 / 10 | 7 / 15 | 3 / 41 |
| electrical | 1,122 / 13,457 | 1,098 / 794 | 1,765,337 / 1,727,793 | 1,842 / 3,661 | 9 / 162 | 247 / 163 | 10 / 445 |
| energy | 11 / 12 | 11 / 7 | 24,216 / 20,840 | 3,554 / 3,807 | 1 / 0 | 0 / 0 | 1 / 4 |
| interdisciplinary | 634 / 7,560 | 607 / 448 | 980,106 / 903,758 | 2,028 / 3,600 | 4 / 79 | 77 / 87 | 8 / 140 |
| materials science | 570 / 1,045 | 543 / 325 | 950,137 / 974,376 | 2,135 / 3,792 | 7 / 3 | 22 / 8 | 4 / 87 |
| mathematics | 1,425 / 9,697 | 1,299 / 550 | 1,170,441 / 1,205,416 | 1,117 / 3,741 | 232 / 106 | 397 / 120 | 4 / 152 |
| mechanical | 3,044 / 7,360 | 2,770 / **382** | 1,025,290 / 1,011,719 | **233 / 3,857** | 601 / 30 | 767 / 36 | 5 / 145 |

Corpus totals:

| metric | plain | pymupdf4llm |
|---|---|---|
| total chunks | 7,830 | 41,861 |
| approved chunks (= translation requests) | 7,237 | **3,318** |
| approved dense chars | 7,545,615 | 7,523,427 (99.7%) |
| approved with no advisory flag | 5,677 (78.4%) | 2,849 (**85.9%**) |
| approved < 100 chars | 879 (12.1%) | 429 (12.9%) |
| gate approval rate | 92.4% | 7.9% |
| extraction+gate wall time | 41 s | 1,119 s (28x) |

Read this the way `analysis/REPORT.md` §6 says to: **judge a backend by approved
dense chars, never by approval rate.** The markdown backend's 7.9% approval rate
is not a loss — the gate-aware packer isolates every junk unit into its own chunk
(bare page numbers, symbols, `<mark>`-wrapped code listings), so the denominator
explodes while the retained text stays put. The result is:

- **the same text** (99.7% of plain's approved characters),
- in **2.2x fewer translation requests** (7,237 → 3,318),
- packed near `max_chars` (median approved chunk 3,600–3,860 vs 233–2,700), and
- **3.3x less junk** reaching the translator (1,560 → 469 flagged approved).

Where it costs: interdisciplinary (Landau) retains 7.8% fewer characters, almost
all of it Python code listings rejected as `markup_like` — pymupdf4llm wraps
syntax-highlighted code in `<mark>` tags. Code listings arguably should not be
translated. Electrical gains 153 tiny approved chunks and is newly flagged as
`fragmented` (162/794 = 20.4% tiny, just over the heuristic's threshold) —
cosmetic, its median approved chunk doubled to 3,661.

Extraction cost is 28x (≈0.23 s/page vs 0.008 s/page) but it is a one-off at
ingest and trivially parallel with `--jobs`; the translation-request saving
dwarfs it.

## Production corpus results (542 books, 2026-08-03)

Both backends run over the full production tree; compared with
`scripts/compare_books_backends.py`. This supersedes the 10-book sample above
wherever they disagree.

### Ingest outcomes

| outcome | documents |
|---|---|
| ingested under both backends | 485 |
| **quarantined under both** (`no_text_layer`, mostly "0 chars over N pages") | **43** |
| ingested by plain, quarantined by pymupdf4llm | 10 |
| timeout under both (5,400 s) | 1 |
| error on one side | 2 |

The 43 double-quarantines are **scanned books with no text layer** — 8% of the
corpus. No backend can help; the pipeline has no OCR, and it correctly refuses
them. That is a content decision, not a tuning one.

### Backend comparison (the 485 comparable books)

| metric | plain | pymupdf4llm |
|---|---|---|
| approved dense chars | 524,947,552 | **530,998,494** (+1.2%) |
| translation requests | 427,450 | **305,486** (−28.5%) |
| chars per request | 1,228 | **1,738** (+42%) |
| flagged approved junk | 82,442 | **67,310** |
| median per-doc median approved chunk | 1,838 chars | **3,548 chars** |
| documents won | 148 | **394** |

Every domain gains: request savings run −8.4% (Computer Science) to −41.5%
(Materials Science), and per-domain retention stays in 0.977–1.049. No domain
systematically loses text.

### The tail that matters

Retention is not uniform. 65 books (15% of corpus text) lose more than 5%, and
**9 lose more than half**:

| retention | plain chars → md chars | book |
|---|---|---|
| 0.01 | 1,043,135 → 12,810 | Analysis and Design of Analog Integrated Circuits |
| 0.01 | 297,282 → 1,627 | Thermodynamics in Materials Science |
| 0.04 | 1,404,283 → 54,452 | Atmospheric Science: An Introductory Survey |
| 0.04 | 508,356 → 20,313 | Numerical Linear Algebra (Trefethen) |
| 0.06 | 97,339 → 5,614 | geokniga-es2e-ch14 |
| 0.07 | 45,192 → 2,986 | Industrial-chemistry (1) |
| 0.36–0.59 | — | Avionics Systems, Distributed Systems Notes, Space Mission Analysis |

3.5 M characters sit in the sub-0.5 group.

### Diagnosed (per-document JSON, both runs)

The regressions are four different problems, not one:

**1. Genuine markdown extraction failure — 5 books.** `pymupdf4llm` returns 2–42%
of the text `plain` gets. Of these, three carry real prose worth keeping
(Atmospheric Science 1.71M→72k chars, geokniga-es2e-ch14, Industrial-chemistry;
≈1.55 M chars total). These are the only books where plain is straightforwardly
the right backend.

**2. Broken source, not a backend problem — 2 books.** *Medical Instrumentation*
extracts as mojibake under **both** backends (`ÓÛÜ×ÝßÔ ×ÒÍÌÎËÓÛÒÌßÌ×ÑÒ` =
"MEDICAL INSTRUMENTATION" mis-decoded); zero chunks approved either way.
*Analysis and Design of Analog Integrated Circuits* is a scan whose OCR text
layer is corrupt — plain's "1,043,135 approved characters" read
`"solid slate devices"`, `"a veiy siguificant factor svas"`. Plain's volume here
is junk the gate cannot see, so counting it as a markdown regression is wrong.

**3. Markdown markup trips the gate — 1 book. FIXED 2026-08-03.** *Numerical Linear Algebra*
(Trefethen): markdown extracts **1.69x more text** than plain, then 3,472 chunks
are rejected `markup_like` because pymupdf4llm wraps highlighted/struck text in
`<mark>` and `~~`. `extractors.unwrap_sci_tags` only unwraps `<sup>/<sub>/<u>`.
The text is present and fine; a rule meant for markup artifacts is eating it.

Re-measured with `gate_reason_chars` over all 65 regressing books: `markup_like`
is the second-largest reject population by CHARACTERS (1,539,636 across 6,466
chunks, 238 chars each — real paragraphs), behind only
`low_english_latin_signal`, which is 4.6 M chars across 184,865 chunks averaging
25 characters, i.e. the isolated junk the packer is meant to isolate.
`extractors.unwrap_sci_tags` now unwraps `<mark>` and strips `~~`
(ARCHITECTURE.md §20.5): on Landau, `markup_like` 1,070 → 0 rejects and approved
characters 903,758 → 1,013,244 (+12.1%) for 21 extra requests.

**4. The moderate tail — 56 books** (retention 0.5–0.95). Markdown keeps 76–100%
of plain's raw text and the outcome is close to a wash: 75.1M→66.4M approved
chars (−11.6%) for 59,429→50,882 requests (−14.4%). No clear winner either way.

A caution on reading reject counts: on markdown runs the most *frequent* reason
is `low_english_latin_signal`, which fired on 55 of the 65 regressions — but its
samples are isolated one-token units (`5`, `# **1**`, `**~~•~~**`) that cost
almost no characters. Counting reasons attributes text loss to the wrong rule.
The report now records rejected characters per reason (`gate_reason_chars`);
these production runs predate that field, so per-rule character attribution for
the moderate tail is still unmeasured. `--only` re-measures a subset without
repeating the corpus.

### Hybrid, measured

Using pymupdf4llm everywhere except those 65 regressing books:

| strategy | approved chars | translation requests |
|---|---|---|
| plain everywhere | 524,947,552 | 427,450 |
| pymupdf4llm everywhere | 530,998,494 (+1.2%) | 305,486 (−28.5%) |
| **hybrid** | **543,054,891 (+3.4%)** | 315,719 (−26.1%) |

The hybrid keeps 12 M more characters than pure markdown for 10 k more requests.
With the diagnosis above, the honest hybrid is much smaller than 65 books: the
three genuine extraction failures with real prose, plus Trefethen until the
`<mark>` unwrap is fixed. The other 61 are broken sources, or a wash.
Note the pipeline has **no per-document extractor setting** today —
`source.extractor` is per instance, and the fallback only fires on glyph
explosion. A hybrid means two ingest passes over disjoint directories, or a code
change. Neither was made here.

### Two things that got worse under markdown

Contrary to the sample: `fragmented` documents rise 106 → 186 and tiny approved
chunks rise 65,156 → 69,907, even though the median approved chunk doubles and
chars-per-request improves 42%. Markdown packs the bulk of the text far better
while leaving a larger tail of small approved chunks. Secondary to the request
saving, but it is not the uniform improvement the 10-book sample suggested.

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

(Under `pymupdf4llm` the same flags total 469 instead of 1,560: math_debris 373,
low_prose_density 328, column_salad 59, running_header 56, index_fragment 42 —
85.9% of approved chunks flag-free.)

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

**DECIDED 2026-08-03:** `chemistry` and `ocean` added to `source.domain_dirs`;
`source.extractor: pymupdf4llm` set on the books instance. The durable contract
is ARCHITECTURE.md §20; this file stays the measured narrative. The rest of this
section is the reasoning that led there.

Two things should be settled before a full run, in this order:

1. **Add `chemistry` and `ocean`** to `source.domain_dirs` (and `domains.json` +
   `domain_clean_limits`), or accept losing them.
2. **Set `source.extractor: pymupdf4llm` for the books instance.** The measured
   comparison above settles it: same retained text (99.7%), 2.2x fewer
   translation requests, 3.3x less junk reaching the translator, at a one-off
   28x extraction cost that is parallelisable. Plain is not broken here — it
   ships usable text for six of nine books — but it fragments the
   equation-heavy ones badly and there is no configuration that catches that
   (the explosion fallback triggers at 0.5; these books peak at 0.16).
   This is a per-instance config change, not a default change: the
   article/thesis regression question in `analysis/REPORT.md` stays open and
   untouched, and prod already runs separate instances per corpus.

Residual risk if you change nothing: ~12% of approved chunks are sub-100-char
fragments that will be paid for and then dropped in postprocess, concentrated in
a minority of books, plus roughly double the translation spend. That is waste,
not corruption — the translated output stays sound either way.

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
