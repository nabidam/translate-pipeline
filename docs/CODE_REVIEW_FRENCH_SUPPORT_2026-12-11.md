# Code review: French (`fr→fa`) pipeline support — round 1

**Disposition: NOT READY FOR MERGE / UNATTENDED RUN at review time (1 High, 2 Medium, 3 Low findings).**

All six findings were accepted and fixed in `05fdee2`; see
[Resolution](#resolution-fixed-in-05fdee2). The review below preserves the
findings as submitted.

The core `fr` wiring (`pysbd` French segmenter, `foreign_language_allowed -> ["French"]`, three-window lingua document gate, translation/approval prompt naming, `Life Sciences` taxonomy addition, and HAL corpus mapping) is clean and passes all 14 tests in `tests/test_french_ingestion.py` without regressing the existing `zh`/`ru` suites (248 passed, 3 skipped across the language and gate suites).

However, one **High** bug in `pdf_ingester.py` breaks Markdown block-packing whenever a French PDF hits `extraction_fallback` (`pymupdf4llm`) or `extractor: pymupdf4llm`, and two **Medium** issues will cause avoidable chunk/DB churn and paid translation of French bibliographies and affiliations on the 7,327-PDF HAL corpus.

Reviewed `feat/french-support` at `f086e45` (commits `44bf7bd`, `eb5b9d5`, `f086e45` over `main` @ `899a28d`).

| File | Reviewed blob | File | Reviewed blob |
|---|---|---|---|
| `preprocess_translations.py` | `d01febd966` | `preprocess_translations.yaml` | `bc1cd9a227` |
| `translate_text.py` | `627110e128` | `translate_batch.py` | `199026197c` |
| `worker_approver.py` | `f8023aa510` | `pdf_ingester.py` | `7d5cf1c9c9` |
| `config.yaml` | `b99180d1c4` | `domains.json` | `b3173045e3` |
| `tests/test_french_ingestion.py` | `5891830eed` | `docs/FRENCH_SUPPORT.md` | `287d07b076` |
| `docs/PROD_INSTANCES.md` | `76f711dc5c` | `README.md` | `41592ab250` |
| `ARCHITECTURE.md` | `b6b2a4eb38` | | |

| Severity | Finding | Status |
|---|---|---|
| High | [`PdfIngesterWorker._build_chunk_gates` omits `source_language` for `fr`, inverting Markdown block packing](#1-pdfingesterworker_build_chunk_gates-omits-source_language-for-fr-inverting-markdown-block-packing) | Fixed |
| Medium | [French document gate misses non-Latin PDFs and can quarantine 4,001–7,999 char papers on overlapping/single windows](#2-french-document-gate-misses-non-latin-pdfs-and-can-quarantine-40017999-char-papers-on-overlappingsingle-windows) | Fixed |
| Medium | [French bibliography entries/headings and affiliation keywords are not recognized, leaking junk to paid translation](#3-french-bibliography-entriesheadings-and-affiliation-keywords-are-not-recognized-leaking-junk-to-paid-translation) | Fixed |
| Low | [`source_script_ok` auto-inference omits `"french"` exclusion and alias table is duplicated in 4 modules](#4-source_script_ok-auto-inference-omits-french-exclusion-and-alias-table-is-duplicated-in-4-modules) | Fixed |
| Low | [Documentation and config comment drift (`config.yaml`, `README.md`, `docs/FRENCH_SUPPORT.md`)](#5-documentation-and-config-comment-drift-configyaml-readmemd-docsfrench_supportmd) | Fixed |
| Low | [Minor lint issues in `tests/test_french_ingestion.py` and `preprocess_translations.py`](#6-minor-lint-issues-in-teststest_french_ingestionpy-and-preprocess_translationspy) | Fixed |

---

## 1. `PdfIngesterWorker._build_chunk_gates` omits `source_language` for `fr`, inverting Markdown block packing

**Severity: High**  
**Where:** [`pdf_ingester.py`](../pdf_ingester.py#L273-L307) (`_build_chunk_gates`), interacting with [`translate_text.py`](../translate_text.py#L146-L191) (`_pack_gated`).

When `extractor != "plain"` or `extraction_fallback.enabled` is `true` (which **is enabled by default** in [`config.yaml`](../config.yaml#L40-L46) and on `fr_papers_pipeline`, falling back to `pymupdf4llm`), `PdfIngesterWorker.__init__` builds `self._block_gate` via `_build_chunk_gates(cfg)`.

In `_build_chunk_gates`:

```python
src_lang = str(
    cfg.get("source_language")
    or (cfg.get("translate") or {}).get("source_language")
    or ""
).strip().lower()
section_gate_cfg = None
if src_lang in pp.ZH_SOURCE_ALIASES:
    gate_config["source_language"] = src_lang
    if approval_gate.get("enabled", True):
        section_gate_cfg = gate_config
```

`gate_config` is loaded from `preprocess_translations.yaml`, where `filters.foreign_language_filter.allowed` defaults to `["English", "Russian"]`. Because `gate_config["source_language"]` is injected **only** for `ZH_SOURCE_ALIASES`, a `fr` pipeline leaves `pp.source_language_of(gate_config) == ""`, so `foreign_language_allowed(gate_config, "")` returns `["English", "Russian"]`.

As a result, on any French PDF that triggers `pymupdf4llm` fallback (or uses `extractor: pymupdf4llm`):
1. `self._block_gate(fr_block)` returns `"non_english_language"` for **every** French prose block with `>= 5` words.
2. `self._block_gate(en_block)` returns `None` (accepted) for English blocks.
3. `_pack_gated()` isolates every `rejected(unit)` block as its own chunk (`out.append(unit); continue`), causing up to ~10× chunk explosion (one paragraph/heading/bullet per chunk, zero packing up to `max_chars`) while packing English blocks together.

**Reproduction (verified on `HEAD`):**

```text
block_gate(FR_PROSE): non_english_language
block_gate(EN_PROSE): None
split_markdown_into_chunks(10 short FR blocks, max_chars=4000, block_gate=block_gate): 10 chunks
```

**Recommended fix:**
1. Inject `gate_config["source_language"] = src_lang` for `fr` as well in [`pdf_ingester.py`](../pdf_ingester.py#L300), while keeping `section_gate_cfg` scoped to `ZH_SOURCE_ALIASES` (so `en`/`ru` packing remains untouched and French prose packs while English abstract blocks are isolated):
   ```python
   if src_lang in pp.ZH_SOURCE_ALIASES or src_lang in pp.FR_SOURCE_ALIASES:
       gate_config["source_language"] = src_lang
   if src_lang in pp.ZH_SOURCE_ALIASES and approval_gate.get("enabled", True):
       section_gate_cfg = gate_config
   ```
   (Note: `en` and `ru` remain un-injected per the existing comment so their Markdown packing chunk hashes do not shift.)
2. Add regression tests in [`tests/test_french_ingestion.py`](../tests/test_french_ingestion.py) verifying that:
   - `PdfIngesterWorker._build_chunk_gates` with `source_language="fr"` produces a `block_gate` that returns `None` on `FR_PROSE` and `"non_english_language"` on `EN_PROSE`;
   - `split_markdown_into_chunks(..., block_gate=block_gate, source_language="fr")` packs consecutive French blocks up to `max_chars` and isolates an interspersed English block into its own chunk.

---

## 2. French document gate misses non-Latin PDFs and can quarantine 4,001–7,999 char papers on overlapping/single windows

**Severity: Medium**  
**Where:** [`preprocess_translations.py`](../preprocess_translations.py#L1057-L1100) (`source_document_language_reason`, `fr` branch).

Two separate edge cases exist in the `fr` document-level quarantine logic:

### 2a. Non-Latin documents (Russian, Chinese, Arabic, etc.) pass the French document gate unquarantined

`source_document_language_reason` for `fr` does not check `LATIN_RE` share at document level (unlike `ru` which checks `cyrillic_ratio < 0.15` and `zh` which checks `han_ratio < 0.15`), and builds the detector with `["English", "French", "German", "Spanish", "Italian"]` (omitting `Russian` and all non-Latin languages). For non-Latin text, lingua returns `0.0` confidence for every candidate, producing zero `verdicts` and returning `None` (document stays `ACTIVE`, gets split, and every chunk is only rejected later by `ApproverWorker` with `low_english_latin_signal`).

**Reproduction (verified on `HEAD`):**

```text
source_document_language_reason(ru_9000_chars, "fr")               -> None
source_document_language_reason(en_abstract + ru_9000_chars, "fr") -> None
source_document_language_reason(zh_3500_chars, "fr")               -> None
```

### 2b. Mid-length French papers (4,001–7,999 chars) opening with an English frontmatter/abstract can be quarantined

```python
window = 4000
starts = sorted({0, max(0, len(stripped) // 2 - window // 2),
                 max(0, len(stripped) - window)})
...
# A long document needs two independent non-French windows; a short one
# has a single window and that verdict is enough.
if len(other) < 2 and not (len(other) == 1 and len(stripped) < 2 * window):
    return None
```

1. For `4000 < len(stripped) < 8000` (e.g., a 5,500-char 2–3 page HAL paper with a 3,200-char English title/abstract/keywords frontmatter and 2,300 chars of French body), `starts` is `[0, 751, 1502]` — all three 4,000-char windows overlap the English frontmatter (`100%`, `80%`, `42%` English), and all three classify as `ENGLISH 1.000`, wrongly quarantining the French paper.
2. In addition, the `len(stripped) < 2 * window` single-verdict rule conflicts with the comment (`"a short one has a single window"`): documents of length `4,001..7,999` actually produce **3** windows (`len(starts) == 3`), yet if two windows are inconclusive (`< 0.65`, e.g., equations/bibliography) and only one (the English abstract) exceeds `0.65`, `len(other) == 1 and len(stripped) < 2 * window` still quarantines the paper on a single window.

**Reproduction (verified on `HEAD`):**

```text
len=5502 (3200 chars EN frontmatter + 2302 chars FR prose):
  start=0:    ENGLISH 1.000
  start=751:  ENGLISH 1.000
  start=1502: ENGLISH 1.000
-> foreign_language_document (lingua=english conf=1.000)
```

**Recommended fix:**
1. Add a document-level Latin script floor at the top of the `fr` branch in `source_document_language_reason` (e.g., `latin = char_ratio(LATIN_RE, text); if latin < min_doc_latin_ratio: return f"foreign_language_document (latin_ratio={latin:.3f} < {min_doc_latin_ratio:.2f})"` with default `0.15`, matching `ru` and `zh` — or at minimum check `char_ratio(LATIN_RE, text) < 0.15` before the lingua check). Note: remember the 100-char guard already at line 1066.
2. Tighten the single-window check to `len(starts) == 1` (i.e. `len(stripped) <= window`) so a single non-French verdict only quarantines truly single-window documents, and scale the window width when `window < len(stripped) < 3 * window` (e.g., `eff_window = min(window, max(1000, len(stripped) // 3))` when `len(stripped) > window`, with disjoint/evenly spaced starts `0`, `len(stripped) // 2 - eff_window // 2`, `len(stripped) - eff_window`) so the tail window samples the actual end of a 4k–8k paper without overlapping the opening English page.
3. Add unit tests in [`tests/test_french_ingestion.py`](../tests/test_french_ingestion.py) for:
   - a Russian/Chinese PDF being quarantined under `source_language="fr"`;
   - a ~5,500-char French paper with a ~3,200-char English frontmatter staying `ACTIVE` (`None`).

---

## 3. French bibliography entries/headings and affiliation keywords are not recognized, leaking junk to paid translation

**Severity: Medium**  
**Where:** [`preprocess_translations.py`](../preprocess_translations.py#L78-L83) (`REFERENCE_ENTRY_RE`), [`preprocess_translations.py`](../preprocess_translations.py#L249-L252) (`REFERENCE_HEADING_RE`), and [`preprocess_translations.yaml`](../preprocess_translations.yaml#L51-L88) (`affiliation_keywords`, `boilerplate_terms`).

French academic papers (HAL) use French bibliography headings, French accented author names, and French affiliation/section terms that bypass the current English/Russian/Chinese patterns:

1. **`REFERENCE_HEADING_RE`** matches English, Russian, and Chinese headings (`references`, `bibliography`, `список литературы`, `参考文献`, etc.), but **not** `Références`, `Références bibliographiques`, or `Bibliographie`. Standalone French reference-section headings therefore pass both `source_gate` and postprocess.
2. **`REFERENCE_ENTRY_RE`** uses ASCII `[A-Z]` / `[a-z]` plus Cyrillic `[\u0410-\u044F\u0401\u0451]`. Any entry starting with an accented initial (`[1] É. Galois`, `[2] À. Cauchy`) or accented surname (`Lefèvre, J.`, `Benoît, A.`, `Côté, M.`) fails to match, so French bibliography chunks with 3+ accented entries pass `reject_references` (`None`) and are submitted for paid translation.
3. **`affiliation_keywords`** in `preprocess_translations.yaml` lists English and Russian institutional words (`university`, `department`, `institute`, `laboratory`, `faculty`, `институт`, `кафедра`, `лаборатория`, ...), but omits French equivalents (`université`, `département`, `institut`, `laboratoire`, `faculté`, `école`, `équipe`, `cnrs`, `inria`, `inserm`, `umr`). A French affiliation block such as `"Université Paris-Saclay, Laboratoire de Physique des Solides, CNRS, Orsay, France"` scores 0–1 matches (missing the `>= 2` threshold) and passes to translation.
4. **`boilerplate_terms`** (used by `short_boilerplate_only`) omits French standalone headings (`résumé`, `mots-clés`, `mots clés`, `bibliographie`, `références`, `remerciements`).

**Reproduction (verified on `HEAD`):**

```text
reject_references({"en": "Références"}, cfg)                  -> None
reject_references({"en": "Bibliographie"}, cfg)               -> None
reject_references({"en": "[1] E. Galois...\n[2] A. Cauchy...\n[3] E. Cartan..."}, cfg) -> reference_like
reject_references({"en": "[1] É. Galois...\n[2] À. Cauchy...\n[3] É. Cartan..."}, cfg) -> None
reject_references({"en": "Lefevre, J...\nBenoit, A...\nCote, M..."}, cfg)               -> reference_like
reject_references({"en": "Lefèvre, J...\nBenoît, A...\nCôté, M..."}, cfg)               -> None
source_gate_reason("Université Paris-Saclay, Laboratoire de Physique des Solides, CNRS, Orsay, France", cfg) -> None
source_gate_reason("University of Paris-Saclay, Laboratory of Solid State Physics, Department of Physics, France", cfg) -> affiliation_like
```

**Recommended fix:**
1. Extend `REFERENCE_HEADING_RE` in [`preprocess_translations.py`](../preprocess_translations.py#L249-L252) to include `bibliographie|références(?:\s+bibliographiques)?` (and ASCII `references\s+bibliographiques`).
2. Extend the uppercase and lowercase Latin character classes in `REFERENCE_ENTRY_RE` ([`preprocess_translations.py`](../preprocess_translations.py#L78-L83)) to include Western European / French diacritics (e.g., `\u00C0-\u00D6\u00D8-\u00DE\u0152\u0178` for uppercase and `\u00DF-\u00F6\u00F8-\u00FF\u0153\u017E` for lowercase).
3. Add French institutional tokens (`université`, `département`, `institut`, `laboratoire`, `faculté`, `école`, `équipe`, `cnrs`, `inria`, `inserm`, `umr`) to `filters.artifact_filter.affiliation_keywords` and French standalone headings (`résumé`, `mots-clés`, `mots clés`, `bibliographie`, `références`, `remerciements`) to `filters.artifact_filter.boilerplate_terms` in [`preprocess_translations.yaml`](../preprocess_translations.yaml#L51-L88). (Note: `boilerplate_terms` only triggers on exact normalized match when `word_count <= 3`, and `affiliation_keywords` requires `>= 2` matches with `word_count <= 30`, so prose false-positive risk is minimal; still avoid common French prose prepositions/articles.)
4. Add unit tests for French bibliography headings, accented reference entries, and French affiliation blocks in [`tests/test_french_ingestion.py`](../tests/test_french_ingestion.py).

---

## 4. `source_script_ok` auto-inference omits `"french"` exclusion and alias table is duplicated in 4 modules

**Severity: Low**  
**Where:** [`preprocess_translations.py`](../preprocess_translations.py#L1179) (`source_script_ok`), plus [`translate_text.py`](../translate_text.py#L22), [`translate_batch.py`](../translate_batch.py#L81), [`worker_approver.py`](../worker_approver.py#L42-L46).

1. In `source_script_ok`:
   ```python
   elif "english" in allowed and "russian" not in allowed and "chinese" not in allowed:
       src_lang = "en"
   ```
   When `source_language` is omitted and `allowed` contains `["English", "French"]`, it infers `"en"` instead of falling through. Currently harmless because `en` and `fr` share `char_ratio(LATIN_RE, text) >= min_en`, but adding `and "french" not in allowed` keeps the condition consistent with `russian` and `chinese`.
2. The French alias set `("fr", "french", "fra", "français", "francais")` is duplicated across `preprocess_translations.py`, `translate_text.py`, `translate_batch.py`, and `worker_approver.py`. (`translate_text.py` reasonably avoids importing `preprocess_translations.py` for lightweight `ProcessPoolExecutor` workers, while `translate_batch.py` / `worker_approver.py` could share a mapping or test parity.)

**Recommended fix:** Update the `elif` guard at [`preprocess_translations.py:1179`](../preprocess_translations.py#L1179) to add `and "french" not in allowed`, and optionally add a parity test in `tests/test_french_ingestion.py` asserting all `FR_SOURCE_ALIASES` produce `"fr"` segmenter, `"French academic and scientific text"`, and `"from French to Persian"`.

---

## 5. Documentation and config comment drift (`config.yaml`, `README.md`, `docs/FRENCH_SUPPORT.md`)

**Severity: Low**  
**Where:**
- [`config.yaml`](../config.yaml#L17): Comment still reads `"The document-level quarantine classifies a lead sample with lingua"`, which is stale after commit `eb5b9d5` changed the French document gate to sample up to three windows (`start`, `middle`, `end`).
- [`README.md`](../README.md#L270): Link `[translate_text.py](../translate_text.py)` points one directory above the repo root (broken link from root `README.md`).
- [`docs/FRENCH_SUPPORT.md`](../docs/FRENCH_SUPPORT.md#L131): Links to `[PROD_INSTANCES.md §4](PROD_INSTANCES.md#4-instance-4--fr_papers_pipeline-french-papers-frfa)`, whereas in [`docs/PROD_INSTANCES.md`](../docs/PROD_INSTANCES.md#L576) `fr_papers_pipeline` is **§5** (`## 5. Instance 4 — fr_papers_pipeline (French papers, fr→fa)`, `#5-instance-4--fr_papers_pipeline-french-papers-frfa`; `§4` is `zh_papers_pipeline`).

**Recommended fix:**
- Update `config.yaml:17` to match the three-window rule (`"samples up to three windows (start, middle, end) with lingua"`).
- Change `[translate_text.py](../translate_text.py)` to `[translate_text.py](translate_text.py)` in `README.md:270`.
- Change `[PROD_INSTANCES.md §4](PROD_INSTANCES.md#4-instance-4--fr_papers_pipeline-french-papers-frfa)` to `[PROD_INSTANCES.md §5](PROD_INSTANCES.md#5-instance-4--fr_papers_pipeline-french-papers-frfa)` in `docs/FRENCH_SUPPORT.md:131`.

---

## 6. Minor lint issues in `tests/test_french_ingestion.py` and `preprocess_translations.py`

**Severity: Low**  
**Where:** [`tests/test_french_ingestion.py`](../tests/test_french_ingestion.py#L15-L22), [`preprocess_translations.py`](../preprocess_translations.py#L1069,L1256).

`ruff check` flags 4 cleanups in the new test file (`F401` unused `import pytest` on line 15, and 3 `RUF100` unused `# noqa: E402` comments on lines 20–22) plus two minor `I001` / `SIM102` diagnostics in the new `fr` blocks of `preprocess_translations.py`.

**Recommended fix:** Run `ruff check --fix tests/test_french_ingestion.py` and tidy the two new blocks in `preprocess_translations.py` while addressing Findings #2 and #3.

---

## Verification performed

- `.venv-local/bin/pytest -q tests/test_french_ingestion.py tests/test_chinese_ingestion.py tests/test_russian_ingestion.py tests/test_source_language_gate.py tests/test_source_math_gate.py` → **248 passed, 3 skipped** (no regressions in existing `zh`/`ru` suites).
- Full suite `.venv-local/bin/pytest -q` → **785 passed, 8 skipped, 7 failed**. All 7 failures are pre-existing local environment issues unrelated to `feat/french-support`:
  - 2 in `tests/test_catalog_export.py` (`duckdb.Relation.fetchone` removed in installed `duckdb`);
  - 1 in `tests/test_codex_translator.py` (local `HTTPS_PROXY` env var overriding `DEFAULT_PROXY`);
  - 4 in `tests/test_round_2_regressions.py` (`tmp_path` outside `/tmp` triggering the `.env` read guard).
- Validated `docs/fr_domain_mapping.json` against `domains.json`: 175 directories, 7,327 PDFs across 11 mapped top-level domains, 0 missing domains in `domains.json`, and domain totals match `docs/PROD_INSTANCES.md` §5.
- Executed direct Python probes on `HEAD` (`f086e45`) confirming Findings #1, #2, and #3.

---

## Resolution (fixed in `05fdee2`)

### 1. Markdown block packing — fixed

`PdfIngesterWorker._build_chunk_gates` now injects `source_language` for
`fr` as well as `zh`, while `section_gate_cfg` stays Chinese-only. A French
`pymupdf4llm`/fallback ingest therefore packs consecutive French blocks up to
`max_chars` and isolates an English block; `en`/`ru` packing is unchanged.

Regression test `test_french_block_gate_packs_french_and_isolates_english`
builds the real gate from the checked-in YAML and asserts
`block_gate(FR_PROSE) is None`, `block_gate(EN_PROSE) == "non_english_language"`,
and that `split_markdown_into_chunks(..., block_gate=..., source_language="fr")`
returns two chunks (packed French + isolated English).

### 2. Document gate — fixed

The `fr` branch now applies `source.min_doc_latin_ratio` (default 0.15) before
lingua, which quarantines Russian/Chinese/Arabic documents that the
Western-European candidate set cannot classify. The sample window shrinks to
`min(4000, max(1000, len // 3))` when the document is longer than 4,000 chars, so
the tail sample reaches the French body of a 4,001–7,999-char paper. The
single-verdict shortcut now requires exactly one sampled window
(`len(starts) == 1`) instead of `len < 2 * window`.

Tests: `test_document_gate_quarantines_non_latin_documents`,
`test_document_gate_keeps_french_paper_with_english_frontmatter` and
`test_document_gate_quarantines_mid_length_english_paper`.

### 3. French bibliography/affiliations — fixed

`REFERENCE_HEADING_RE` matches `Références`, `Références bibliographiques` and
`Bibliographie`; `REFERENCE_ENTRY_RE` adds Western-European diacritics to its
uppercase/lowercase classes, covering accented initials and surnames.
`affiliation_keywords` gained the French institutional terms and
`boilerplate_terms` the French standalone headings listed in the finding.
Tests cover headings, accented numbered/author-style entries and the
`Université Paris-Saclay, Laboratoire …, CNRS` affiliation.

### 4. Inference and alias parity — fixed

`source_script_ok`'s English inference now requires `"french" not in allowed`.
A parametrized test (`test_fr_aliases_are_consistent_across_modules`) asserts
every `FR_SOURCE_ALIASES` value selects the `fr` segmenter and yields the French
prompt names from `translate_batch` and `worker_approver`.

### 5. Documentation drift — fixed

`config.yaml` now documents the three-window (scaled) rule and the
`min_doc_latin_ratio` floor, `README.md` links `translate_text.py` relative to
the repository root, and `docs/FRENCH_SUPPORT.md` points at
`PROD_INSTANCES.md §5`. `README.md`, `ARCHITECTURE.md` and
`PROD_INSTANCES.md` also record the new document-gate and artifact behavior.

### 6. Lint — fixed

`ruff check tests/test_french_ingestion.py` is clean (unused `# noqa` removed,
f-string used). The two new `fr` blocks in `preprocess_translations.py` no longer
raise `I001`/`SIM102`; remaining diagnostics in that file are pre-existing
elsewhere.

### Verification after the fixes

- `.venv-local/bin/pytest -q tests/test_french_ingestion.py` → **26 passed**.
- `.venv-local/bin/pytest -q tests/test_chinese_ingestion.py tests/test_russian_ingestion.py tests/test_source_language_gate.py tests/test_source_math_gate.py` → **234 passed, 3 skipped**.
- Full suite → **802 passed, 8 skipped, 2 failed**, both pre-existing
  `duckdb.Relation.fetchone` failures in `tests/test_catalog_export.py`.
- Direct probes on the fixed tree: `Références`/`Bibliographie` →
  `reference_like`; accented entries → `reference_like`; French affiliation →
  `affiliation_like`; Russian document under `fr` →
  `foreign_language_document (latin_ratio=0.000 < 0.15)`; 6,402-char French paper
  with a 3,200-char English frontmatter → `None`.
