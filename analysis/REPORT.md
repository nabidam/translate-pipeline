# Standards/Manuals PDF — Pipeline & source_gate Analysis

**Scope:** 5 std PDFs under `stds/physics/`. Analysis-only: reuses the real
pipeline code (`pdf_ingester.extract_pdf_text`, `translate_text.split_into_chunks`,
`source_gate.source_gate_reason`) but writes to **no** DB / chunk cache / pipeline
state. LLM approval is **off** in prod config, so the deterministic `source_gate`
is the *only* live approval — this analysis measures it, and separately flags the
junk it lets through (advisory "LLM-gap" heuristics).

Reproduce:

```
.venv/bin/python analysis/analyze_ingest.py   # extract + chunk, dumps out/*.chunks.json
.venv/bin/python analysis/analyze_gate.py      # source_gate + LLM-gap flags
```

## 1. Ingestion

All 5 are **born-digital** — none quarantined (all >100 chars/page). Chunking
works mechanically. Per-doc:

| Doc | Pages | Chars/pg | Chunks | Notes |
|---|---|---|---|---|
| rpp2024 elements (PDG) | 2 | 3204 | 2 | data table linearized into 1 chunk |
| IEC 80000-6 | 15 | 2297 | 81 | bilingual **en-fr**, preview stamps |
| BS ISO 80000-10 | 80 | 1315 | 441 | bilingual, per-page license stamps |
| ANIB / ICRP 103 | 339 | 2720 | 346 | mostly clean prose + TOC |
| IUPAC Goldbook | 1670 | 1802 | 1691 | definitions prose + huge index |

**Extraction defect:** `extract_pdf_text` uses PyMuPDF `get_text("text")`, which
linearizes multi-column & table layout into **one token per line, no alignment
whitespace**. The 80000-series are unit/quantity *tables* — their core content
comes out as ragged salad, not rows.

## 2. source_gate results

| Metric | Value |
|---|---|
| total chunks | 2561 |
| gate-rejected | **66 (2.6%)** |
| gate-pass | 2495 |
| passed-but-junk (reaches translation today) | **235 (9.2%)** |
| clean useful overall | 2292 / 2561 (**89.5%**) |

Gate reject reasons that fired: `ngram_repetition` 29, `digit_dominated` 19,
`low_english_latin_signal` 6, `reference_like` 6, `too_many_urls` 3,
`repeated_character_run` 3.

Reasons that **NEVER** fired: `too_many_dois`, `too_many_emails`,
`affiliation_like`, **`table_like`**, **`markup_like`**, `short_boilerplate_only`,
**`math_only`**.

### Clean-useful % varies wildly per doc — these 5 are NOT one class

| Doc | Clean useful |
|---|---|
| rpp2024 elements | 2/2 (100%) * |
| IUPAC Goldbook | 1627/1691 (**96.2%**) |
| ANIB / ICRP 103 | 324/346 (**93.6%**) |
| BS ISO 80000-10 | 309/441 (**70.1%**) |
| IEC 80000-6 | 30/81 (**37.0%**) |

\* misleading: rpp's 1 data-table chunk is itself junk the heuristics under-count.

**Prose-heavy standards (Goldbook, ICRP) behave like articles → gate is fine.
Table/bilingual standards (IEC/ISO 80000) collapse to 37–70%.**

## 3. What the gate misses (235 junk chunks passing)

| Flag | Count | Why gate misses it |
|---|---|---|
| `boilerplate` | 96 | Legal/preview stamps ("iTeh STANDARD PREVIEW", "NO COPYING WITHOUT BSI PERMISSION", copyright). `short_boilerplate_only` only exact-matches a fixed term list. |
| `column_salad` | 90 | Linearized tables/columns = short ragged lines. `table_like` needs `\|`, `\t\t`, or aligned `\s{3,}` — PyMuPDF emits none, so it never matches. `digit_ratio` 0.34 < 0.45 cutoff too. |
| `index_like` | 31 | TOC / back-of-book index (dotted leaders + page numbers). No detector exists. |
| `non_english_latin` | 18 | French/German is **Latin script** → `low_english_latin_signal` (Latin-char ratio) is blind to it. Bilingual standards slip through. |

## 4. Conclusion

**source_gate is NOT sufficient for standards/manuals.** It's tuned for
article/thesis *prose* and only removes 2.6% here — obvious junk. For
prose-dominant standards that's fine (>93% clean). But the defining traits of
this doc class — **multi-column unit/quantity tables, bilingual (en-fr/en-de)
text, publisher boilerplate, and long indexes** — are exactly its four blind
spots, dropping the two 80000-series docs to 37–70% useful.

## 5. Recommendations (ranked)

1. **Fix extraction first (biggest lever).** Layout-aware PyMuPDF —
   `get_text("blocks")` / column detection / `page.find_tables()` — so tables
   don't linearize into salad. No gate tuning helps the 80000-series until this
   is done; and it also stops the salad from ever becoming chunks.
2. **Add non-English-Latin filter** to source_gate (FR/DE stopword + diacritic
   density). Cheap, deterministic, catches bilingual standards. Prototype in
   `analysis/lib_analysis.py:non_english_latin_flag`.
3. **Expand boilerplate filter** to substring/regex markers for standards legal
   & preview stamps, or detect page-repeated headers/footers.
4. **Add TOC/index filter** (dotted-leader + trailing page-number lines).
   Prototype: `index_like_flag`.
5. **Add linearized-table/data detector** (many ultra-short lines + low sentence
   density + high digit share). Prototype: `column_salad_flag`.
6. **Consider enabling LLM approval for the standards domain** — gibberish/salad
   is exactly what `APPROVAL_SYSTEM_PROMPT` catches. But do (1) first: otherwise
   the LLM pays to reject huge salad volume that should never have been a chunk.

---

# 6. Prototype: recommended stack (pymupdf4llm + lingua)

Run: `.venv/bin/python analysis/analyze_stack.py` (needs `pymupdf4llm`,
`lingua-language-detector` in the venv). Extraction via
`pymupdf4llm.to_markdown` with `use_layout(False)` (classic table-aware path; the
1.28 default `use_layout(True)` invokes Tesseract OCR we don't need); same
`split_into_chunks`; same `source_gate`; plus lingua language rejection
(>=5-word chunks, EN vs FR/DE/ES/IT).

## Outcome — NOT a clean drop-in swap

`table_like` now fires (markdown pipe tables: 65 on ISO, 7 on IEC) and
column-salad is gone — the extraction goal is met. But two regressions appear,
because the pipeline's splitter and gate were built for plain-text prose:

| Problem | Evidence | Cause |
|---|---|---|
| **Chunk explosion** | ANIB 346 -> 4121 chunks; IUPAC 1691 -> 23916; median chunk **1700 -> 118 chars**, min 1. Total 2561 -> 28803 (~11x). | Markdown is blank-line-heavy (headings, table rows, list items each in own block). `split_into_chunks` splits on `\n\s*\n` -> shreds it. ~11x translation cost. |
| **`markup_like` false-positive** | 145 rejects on ANIB, 123 on IUPAC. e.g. rejects *"1 Bq = 1 s `<sup>`-1`</sup>`"* — legit prose. | pymupdf4llm emits `<sup>`/`<sub>`/`<u>` for scientific super/subscripts; `MARKUP_RE` (>=3 tags) treats them as markup noise. |

The headline "93.5% vs 89.5% clean" is **not comparable** — it's measured over a
different, 11x-larger chunk population.

## What clearly works — lingua language filter

Independent of extraction, lingua removed **361 genuine non-English chunks**
(IEC 10, ISO 45, IUPAC 227, ANIB 77, PDG 2) that the Latin-ratio gate is blind
to. Verified samples are real French/German ("A propos de l'IEC", "La Commission
Electrotechnique Internationale ..."). Only non-prose junk (bare URLs) is
occasionally misclassified — harmless, since that's junk regardless.

## Verdict & path

- **Adopt lingua now.** Small, isolated, low false-positive (guard >=5 words).
  Add as a source_gate language rule (or a pre-gate step). This is the single
  highest-value, lowest-risk fix and it needs no extraction change.
- **pymupdf4llm: adapt, don't swap.** The table win is real but requires two
  companion changes before it helps rather than hurts:
  1. **Markdown-aware chunking** — merge small markdown blocks up to `max_chars`
     instead of splitting on every blank line (or use `page_chunks=True` and
     re-pack). Otherwise chunk count / cost explodes.
  2. **Strip `<sup>/<sub>/<u>` to inner text** before the gate & translation, so
     `markup_like` stops rejecting scientific prose and the superscripts still
     translate.
  Alternative: use pymupdf4llm only to **detect & segregate tables** (route them
  out of the prose stream) while keeping the current text extraction for prose.
- **Sequence:** ship lingua first (isolated), then tackle extraction with the two
  companion fixes and re-measure on BOTH a standards sample and an article/thesis
  sample (the gate is global — guard against prose regressions).

---

# 7. Implemented: lingua wired into source_gate (step 1)

The isolated, low-risk win from §6 is now live in the pipeline (extraction
unchanged; that is still the separate follow-up).

**Code — `source_gate.py`:**
- New gate reason `non_english_language` added to `GATE_REASONS`.
- Optional `lingua` import — if the package is absent the rule silently disables
  itself and the rest of the gate runs unchanged (no hard dependency at runtime).
- `_get_detector()` builds a lingua detector **once** per configured language set
  and caches it (thread-safe; the approver runs the gate across a thread pool).
  Returns None — disabling the rule — on missing dep / unknown language / a set
  without English.
- Rule runs right after the Latin-ratio `language_validation` block: for chunks
  with `>= min_words` words it rejects when lingua's top language is not English
  with confidence `>= min_confidence`.

**Config — `preprocess_translations.yaml` -> `filters.foreign_language_filter`:**

```yaml
foreign_language_filter:
  enabled: true
  min_words: 5          # skip short headings / symbol strings
  min_confidence: 0.65  # lingua relative confidence for the top language
  languages: [English, French, German, Spanish, Italian]  # MUST include English
```

Same config file the approver already loads (`worker_approver.py` ->
`source_gate_reason`), so this activates with no approver change.

**Dependency:** `lingua-language-detector` added to `pyproject.toml` + `uv.lock`.

**Tests:** `tests/test_source_language_gate.py` — EN passes; FR/DE rejected;
short foreign left to other rules; disabled filter passes foreign text; reason
registered. `importorskip("lingua")` so the suite is green without the dep. Full
suite: **143 passed**.

**Measured impact (real get_text extraction path, `analyze_gate.py`):**

| | Before lingua | After lingua |
|---|---|---|
| gate-rejected total | 66 | **96** (+30 foreign: ISO 18, IEC 11, ANIB 1) |
| residual `non_english_latin` (advisory) | 18 | **8** |

The remaining 8 are English-dominant **bilingual table rows** (e.g. "ATOMIC AND
NUCLEAR PHYSICS ... fr masse atomique ...") — lingua correctly keeps them; only
the cruder Latin+stopword heuristic flagged them. Clean-useful overall is
unchanged at ~89% because the removed chunks were already junk; the value is
**precision** — genuinely foreign chunks no longer reach translation, which the
Latin-ratio rule could never catch.

**Still open (unchanged from §6, not yet implemented):** the pymupdf4llm
extraction swap with its two companion fixes (markdown-aware chunking + strip
`<sup>/<sub>/<u>`), and article/thesis regression re-measurement.

---

# 8. Implemented: pluggable extraction backend (step 2)

Extraction is now a swappable backend, so pymupdf4llm and docling can be adopted
(and docling validated on prod) without a rewrite, and with **zero forced change**
to the live pipeline.

**Code:**
- `extractors.py` — `extract(path, backend, options) -> ExtractResult(text,
  page_count, is_markdown)`. Backends: `plain` (PyMuPDF `get_text`, **default**),
  `pymupdf4llm` (layout Markdown, `use_layout(False)`, no OCR, light/offline),
  `docling` (TableFormer Markdown; **heavy — prod-only**, offline via prefetched
  `artifacts_path`). Missing optional deps raise an actionable error; they are
  never imported unless selected.
- Both Markdown backends' `<sup>/<sub>/<u>` tags are unwrapped to inner text
  (`unwrap_sci_tags`) so `markup_like` stops rejecting scientific prose (§6
  regression #2 — **fixed**; verified `sup_tags=0` after extraction).
- `pdf_ingester.py` dispatches to the configured backend and picks the chunker by
  output type; the `plain` path is byte-for-byte unchanged (no article/thesis
  regression).
- `translate_text.split_markdown_into_chunks` — type-aware: table/code blocks are
  isolated as their own chunk (so the gate judges them alone), consecutive prose
  blocks pack up to `max_chars`, oversized blocks sentence-split. Solves §6
  regression #1 (explosion): ANIB 4121 -> 251 chunks, IEC 204 -> 12.

**Config — `config.yaml` -> `source.extractor: plain`** (+ commented
`extractor_options` for docling `artifacts_path` / `do_ocr`).

**Tests:** `tests/test_extractors.py` — plain backend on a generated PDF, default
is plain, unknown backend raises, sci-tag unwrap, packer packs + respects
`max_chars` + isolates oversized. `pymupdf4llm`/`docling` import-gated. Suite:
**152 passed.**

## Honest result: markdown extraction is NOT yet a net win — keep `plain`

Both §6 regressions are fixed, but re-measuring the shipped path (`analyze_stack.py`)
exposes a deeper, unresolved tension between Markdown chunking and the gate, which
was tuned for **one-paragraph** chunks:

- **Naive (one chunk/block):** fine gate granularity (~93% clean) but ~11x
  translation units — real prose fragments into ~118-char pieces plus many
  cover-page/heading fragments ("Editor", "PUBLISHED FOR") that pass the gate and
  would be translated wastefully.
- **Packing prose to `max_chars`:** good chunk sizes, but merging blocks trips
  the gate's **per-chunk artifact thresholds** — e.g. IUPAC Goldbook collapses to
  0.2% clean because packed definition entries each carry a source URL, so
  `too_many_urls` (>2) fires on nearly every chunk; and merging foreign text with
  English hides it from the lingua rule (`lang_rej` -> 0).

Neither is acceptable as-is. The table/bilingual standards (IEC, ISO) do also
genuinely contain little translatable prose (the IEC file is 15 pp of
title/tables/legal), so their low clean-% is partly real — but the IUPAC collapse
is purely a packing artifact and proves packing regresses the docs that already
worked.

**Conclusion:** the backend infrastructure is shippable and safe (default
`plain`, nothing forced). Making a Markdown backend the *default* for any domain
is blocked on work that needs real prod-scale data, not 5 files:
1. Reconcile Markdown chunking with the gate — either retune the artifact
   thresholds for packed chunks, or run the gate per-block *before* packing so a
   URL/table/foreign block is dropped without tainting neighbours.
2. Drop cover-page/front-matter fragments.
3. Re-measure on BOTH standards and an article/thesis sample (the gate is global).

## Prod checklist — validating the docling backend

Do this on the production host; never on a dev box.

1. Install: `uv add docling` (pulls torch + deps; large).
2. Prefetch weights offline: `docling-tools models download` (or set
   `artifacts_path` to a mounted model dir).
3. Config: `source.extractor: docling`, `extractor_options: {artifacts_path: ...,
   do_ocr: false}`.
4. Measure on a representative sample: wall-time/page, RAM/VRAM, cold-start,
   table-cell fidelity vs pymupdf4llm.
5. Feed its Markdown through `analyze_stack.py` and resolve the §8 chunk/gate
   tension before enabling it on live traffic.

---

# 9. Implemented: gate-aware packing (resolves the §8 tension)

The §8 blocker — packing prose trips the gate's per-paragraph artifact thresholds
— is now solved. `split_markdown_into_chunks` takes an optional
`block_gate(text) -> reason_or_None`; when supplied it:

- gates each block individually and **drops** junk (URL lists, tables, foreign
  snippets) so it can never taint a packed neighbour, and
- only merges a block into the running chunk when the **merged** text still passes
  the gate — so every emitted chunk is guaranteed gate-clean and thresholds
  (`too_many_urls`, `non_english_language`, `table_like`, ...) hold on packed
  output. `max_chars` is still never exceeded.

**Wiring:** `pdf_ingester` builds the predicate from the same config the approver
loads (`_build_block_gate`) and runs markdown chunking in-thread (the gate closes
over the lingua detector, not picklable to the process pool); the plain path is
untouched. `config.yaml` needs no new keys.

**Measured (pymupdf4llm + gate-aware packing, `analyze_stack.py`):**

| Doc | baseline (plain) | naive md | packed md (§8) | **gate-aware (§9)** |
|---|---|---|---|---|
| ANIB / ICRP | 93.4% | ~84% | 91.6% | **98.0%** (247 ch) |
| IUPAC Goldbook | 96.2% | ~97% | **0.2%** | **98.6%** (3848 ch) |
| PDG elements | 100%* | 43% | 33% | **100%** (1 ch) |
| BS ISO 80000-10 | 68.3% | ~34% | 0.7% | 9.8% |
| IEC 80000-6 | 37.0% | ~55% | 5.0% | 11.1% |

The IUPAC packing collapse is fully cured (0.2% -> 98.6%) and every emitted chunk
is gate-clean by construction (`gate_rej=0` on the post-pass).

**What the remaining low ISO/IEC numbers are — NOT a packing problem:** the
residual junk is `boilerplate` (ISO 72, IEC 7 — per-page BSI/IEC license &
"COPYRIGHT PROTECTED" stamps) and `index_like` (IUPAC 49). These pass the gate
because it still has **no standards-boilerplate or TOC/index rule** (§5 items 3-4,
`table_like` never rejected them). They are independent, additive filters — the
packing/gate tension itself is resolved. ISO/IEC are also genuinely
boilerplate-and-table-dominated (the IEC file is 15 pp of title/tables/legal), so
part of their low prose yield is real.

**Net state:** the markdown extraction path is now internally consistent (extract
-> gate-aware pack -> gate-clean chunks). Still required before making a markdown
backend the *default*: (a) the standards-boilerplate + TOC/index gate rules, and
(b) the article/thesis regression re-measurement (the gate is global). Default
remains `plain`. Tests: **155 passed.**

---

# 10. Implemented: table-cell recovery (keep useful cells, not whole-table reject)

Problem: §9 isolated each table block and let the gate reject it as `table_like`,
which threw away the **useful cell content**. In the ISO/IEC 80000 standards the
core translatable material *is* in the table — the Name / Definition / Remarks
columns, e.g. "number of protons in an atomic nucleus" and multi-sentence Remarks
paragraphs — alongside junk columns (numeric Item-No, Symbol).

Fix: `split_markdown_into_chunks` now **decomposes** a table block into its cells
(`_markdown_table_cells`: strips `|` borders and separator rows, turns intra-cell
`<br>` into spaces, drops `Col2..ColN` placeholder headers) and feeds the cells
through the same gate-aware packer (`_pack_gated`, shared with the prose path).
The gate keeps the prose cells and drops the junk ones (numeric ->
`digit_dominated`, symbol -> `math_only`/short, `fr` cells ->
`non_english_language`). Nothing merges a junk cell into a kept one.

**Measured (pymupdf4llm + gate-aware packing + cell recovery):**

| Doc | §9 (whole-table reject) | **§10 (cell recovery)** |
|---|---|---|
| BS ISO 80000-10 | 9.8% | **47.3%** |
| IEC 80000-6 | 11.1% | **18.8%** |
| ANIB / ICRP | 98.0% | 98.0% |
| IUPAC Goldbook | 98.6% | 98.6% |
| PDG elements | 100% | 100% |

Verified the Definition/Remarks prose ("number of protons in an atomic nucleus",
"rest mass ... of a neutral atom or a nuclide") now lands in real chunks. The
prose-heavy docs are unchanged (no tables to change). Tests: **157 passed.**

**Answer to "do we keep useful table cells?"** — Yes, now we do. Cells are
recovered and gated individually, so meaningful cell prose is translated while the
numeric/symbol/foreign columns are dropped. Minor residual noise (repeated bold
header labels like "**Definition**" leak in as short cells; dedup handles
identical ones) — cosmetic, not content loss.

**ISO/IEC still < 50%** because the remaining rejects are per-page publisher
**boilerplate** (BSI/IEC license & "COPYRIGHT PROTECTED" stamps) that the gate has
no rule for — the §5 boilerplate filter, independent of tables.

---

# 11. Stage-separation fix: ingester isolates, approver rejects

§9-10 had the ingester **drop** gate-rejected units during chunking. That put an
approval decision in the wrong stage — dropped junk never became a chunk, so the
approver (the stage that owns keep/reject, before the syncer) never saw it.

Constraint that shaped the fix: a chunk's identity (cache + `chunk_idx`) is frozen
at ingest and the syncer translates `cache[chunk_idx]` for approved chunks, so
**chunking/packing must stay at ingest** — only the reject decision can move.

Fix (isolate-not-drop): `_pack_gated` now treats the gate as a packing-BOUNDARY
hint only. A junk unit is emitted as its **own isolated chunk** (never merged into
prose, and without breaking the surrounding clean pack) instead of being dropped;
the approver's `source_gate` — already run on every chunk — makes the actual
reject call before the syncer. `pdf_ingester` comment and `source_gate`/approver
ownership are documented in `CONVENTIONS.md` ("Pipeline stage responsibilities").

Result: the **approved set is byte-identical to §10** (ANIB 242/247, ISO 70/146,
IEC 3/15, IUPAC 3795/3845, PDG 1/1 clean-of-approved) — same translation output,
correct stage. The ingester now emits the junk as extra PENDING chunks that the
approver rejects (more rows, deterministic gate, negligible cost). Tests: **157
passed.**

**Principle (now in CONVENTIONS.md):** any future rejecting / dropping / cleaning
rule is a `source_gate` rule enforced by the **approver** — added to
`source_gate.py` as the single source of truth, never as an ad-hoc drop in the
ingester or syncer. The ingester may only consult the gate as a boundary hint.

---

# 12. Implemented: boilerplate + TOC/index gate rules (smart, not naive)

Two config-driven `source_gate` rules for the standards blind spots from §5,
built **dominance-based** so they don't naively drop chunks that mix junk with
useful prose (the lesson from table cells, §10).

- **`boilerplate`** (`filters.boilerplate_filter`) — publisher/legal stamps
  ("COPYRIGHT PROTECTED DOCUMENT", "All rights reserved", "iTeh STANDARD
  PREVIEW", `standards.iteh.ai`). Rejects only when marker lines are a *majority*
  of the chunk's lines (`min_boilerplate_line_ratio`, default 0.5). Config lists
  the markers. A Foreword/scope paragraph carrying a single "© ISO 2009" line is
  kept.
- **`toc_index`** (`filters.toc_index_filter`) — navigation, not prose: lines of
  "term/title ... `<page>`" (dotted leaders or trailing ", 41"). Rejects only
  when index-like lines dominate (`min_index_line_ratio`, default 0.6, and
  `min_lines`). A definition citing "(see item 10-5.1)" is kept.

Both append their reason to `GATE_REASONS`; thresholds/markers live in
`preprocess_translations.yaml` per the config-driven convention. Enforced by the
approver on every chunk (and used as the ingester's packing-boundary hint).

**Impact — quality of the APPROVED set (what actually gets translated):**

| Doc | before | **after** | rejected |
|---|---|---|---|
| BS ISO 80000-10 | 47.9% | **96.5%** | boilerplate 78 |
| IEC 80000-6 | 20.0% | **66.7%** | boilerplate 27, toc 1 |
| IUPAC Goldbook | 98.7% | **99.8%** | toc_index 190 |
| ANIB / ICRP | 98.0% | **99.6%** | toc_index 12, boilerplate 1 |
| PDG elements | 100% | 100% | — |

Verified the ISO Foreword prose ("ISO ... is a worldwide federation of national
standards bodies ...") is **kept**, not rejected — dominance did its job. Tests:
`tests/test_source_boilerplate_toc_gate.py`, suite **166 passed**.

**Remaining known noise (separate, not these rules):** the ISO file is a pirated
copy with an injected watermark (`标准分享网 www.bzfxw.com 免费下载`, `# www.bzfxw.com`)
sprinkled into real prose. That's an *extraction artifact*, not publisher
boilerplate — a candidate for a source-cleaning (line-strip) step later, distinct
from the gate.

---

# 13. Postprocess reject investigation → glyph explosion (2026-07-27)

Trigger: 87.3% of translated standards chunks were rejected by the postprocess
pass, *after* they had been approved by the source gate and the approver. This
section records the full path from that symptom to the fix, including the two
wrong turns, because both are easy to repeat.

Scripts (standalone, read-only, no DB/pipeline state — run from repo root):
`scripts/analyze_translation_rejections.py`, `scripts/analyze_reject_causes.py`,
`scripts/analyze_corpus_duplication.py`, `scripts/smoke_extractor_compare.py`,
`scripts/dump_gate_samples.py`.

## 13.1 What the export actually contained

`analyze_translation_rejections.py` replays the real `preprocess_translations`
FILTERS over `final_translations_stds.csv` (137,708 rows), so attribution is what
the pipeline decided, not a reimplementation.

| reason | first-match | sole-cause |
|---|---|---|
| `low_persian_script_signal` | 100,027 (72.6%) | 99,793 |
| `duplicate_exact_pair` | 18,483 (13.4%) | 18,483 |
| `duplicate_normalized_pair` | 1,220 | 1,220 |
| everything else | 464 | — |

Accepted 17,514 / 137,708 = **12.7%**.

`analyze_reject_causes.py` then bucketed the *upstream* condition:

- **64.0%** of rows: `fa` byte-identical to `en` — the translator returned the
  source untranslated.
- **8.3%**: `fa` contains zero Persian characters.
- **0.41%**: genuinely near the `min_fa_arabic_ratio` threshold — the only rows
  any threshold change could recover.

So this was never a gate-tuning problem. Per-domain: Electrical/Electronic 15.3%
translated (103,081 rows), Mathematics 24.5%, against Physics 93.8% and Materials
Science 95.8%.

## 13.2 Root cause

49.8% of rows had source text that was ≥50% single-character lines. Per corpus,
exploded-source share tracks reject rate 1:1 (corpora 1/2/45/46/43: 85–92%
exploded, 8–14% translated). `plain` extraction (`get_text("text")`) on a PDF
whose text layer places glyphs as individual spans emits one character per line.
The translator cannot translate `W i n d i n g   a r r a ng e m ent s` and either
echoes it or hallucinates (`توافقات برنده`, "winning agreements" — which *passes*
postprocess and silently poisons the dataset).

Replaying `source_gate` over all 100,187 untranslated rows: **100% returned
`gate_would_accept`**. No existing rule sees glyph explosion — the text is valid
Latin script with word-ish tokens. Worse, **explosion disables the lingua rule**:
the trilingual IEV vocabulary yields 30 `non_english_language` rejects under
`plain` against 542 under docling on the same file.

## 13.3 Wrong turn #1 — "just switch to pymupdf4llm"

The first recommendation was a global backend swap, on a single-document
measurement (0.19 → 0.00 explosion). §6 and §8 of this report had already
rejected that, and re-measuring on `stds/physics` confirmed it: chunks 2561 →
5895, clean% 91.9 → 71.5, and rpp2024 losing 60% of its approved prose. §8's
stated blocker (packing/gate tension) had in fact been resolved by 179f38d, but
its *conclusion* — keep `plain` as the global default — still held for documents
where `plain` works. Corrected to a per-document fallback.

## 13.4 Wrong turn #2 — measuring with the wrong metric

`clean%` and `approved_words` are both invalid for this comparison:

- **`clean%`** — markdown backends decompose tables into cells, so hundreds of
  junk cells ("12.4", "Bq") enter the denominator and are correctly rejected.
  §6 flagged this ("not comparable"); the trap was walked into again anyway.
- **`approved_words` / `approved_chars`** — glyph explosion inflates both:
  `S\nt\na\nte` counts as 4 words and 8 characters for one 5-letter word. `plain`
  appeared to "retain more text" purely because its output was shredded.

The only sound comparator is **approved non-whitespace characters**
(`dense_chars` in `smoke_extractor_compare.py`). Under it, `pymupdf4llm` retains
parity or better on documents with real prose.

## 13.5 Prod three-way measurement

11 standards PDFs, 24–256 pages, current shipped code path.

**Every document explodes under `plain`: doc_explosion 0.910–0.993.** Aggregate
over the 9 documents all backends processed:

| | plain | pymupdf4llm |
|---|---|---|
| chunks | 334,223 | 32,742 |
| approved chunks | 268,968 | **2,273** |
| exploded-and-approved | **177,176** (53% of all chunks) | 22 (0.07%) |
| approved dense chars | 1,855,548 | 1,443,759 |
| extraction time | 71.8s | 728.6s |

`plain`'s larger dense-char total is not a lead: two thirds of its approved chunks
are shredded, so most of those characters are unusable. ISO 690 retains *more*
under `pymupdf4llm` (401,233 vs 389,644).

docling (4-document subset) fixes explosion equally (0.000–0.009) but retains
**less** text than `pymupdf4llm` on all four documents (52,962/69,533/34,862/26,821
vs 54,581/70,523/37,907/28,137) at 2.5x the runtime plus torch and ~1–2 GB of
weights. Not adopted; still selectable.

**Low `clean%` under markdown is expected, not a regression.**
`dump_gate_samples.py` on IEC-80000-6 shows the rejects are bare symbols (`σ`),
running headers (`IEC 80000-6:2022`), electropedia URLs and copyright lines, while
approved chunks carry the prose mass — approved median 1,573 chars against 8–53
for rejected ones.

## 13.6 Duplicate documents

`analyze_corpus_duplication.py`: corpus pairs 45≡46, 1≡2, 6≡7, 18≡19, 35≡308 at
jaccard 1.0 with identical row counts — 28,797 rows, 20.9% of the export.
Confirmed on prod: 18 duplicate-sha256 rows. Cause is not a read-twice bug:
`ingest_new_pdfs` skips by `rel_path` only and never consults the `sha256` it
stores. Intra-corpus duplication is a further 70.2% (corpus 43: 24,954 rows →
2,968 distinct chunks), most of which is the shredding, and resolves with the
extraction fix.

## 13.7 What shipped

Durable contract in ARCHITECTURE.md §19.5–19.7. Everything is config-driven and
stays in its own phase:

- **Ingest** — `source.extraction_fallback` (`enabled`, `max_doc_explosion`,
  `backend`, `backend_options`, `quarantine_when_unresolved`). Threshold 0.5 sits
  in a ~0.7-wide empty band between the two populations.
- **Ingest** — `source.duplicate_detection.enabled`; duplicates become QUARANTINED
  rows with the id of the document they duplicate.
- **Approval** — `filters.extraction_integrity_filter` → gate reason
  `extraction_exploded`, evaluated first, dominance-based.

Nothing was added to the extractor/syncer submission or polling cycle.

## 13.8 Still open

- **Article/thesis regression re-measure — DEFERRED** (decision 2026-07-27). Prod
  runs two independent instances; the standards restart was not blocked on it.
  Run `scripts/smoke_extractor_compare.py --pdf-dir thesis`. The
  extraction-integrity gate rule is the only change touching both instances.
- Cover-page/front-matter fragment dropping (§8 item 2).
- Source-cleaning line-strip for the pirated-ISO watermark (§12).
