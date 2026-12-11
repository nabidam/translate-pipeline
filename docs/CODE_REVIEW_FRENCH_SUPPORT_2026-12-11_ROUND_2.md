# Code review: French (`fr→fa`) pipeline support — round 2

**Disposition: PASS.** All six Round-1 findings (1 High, 2 Medium, 3 Low) are fixed, verified against the updated code, and covered by regression tests. No blocking finding was found.

Reviewed `feat/french-support` at `3237333` (commits `05fdee2`, `64e5561`, `3237333` on top of Round 1 @ `f086e45`).

| File | Reviewed blob | File | Reviewed blob |
|---|---|---|---|
| `pdf_ingester.py` | `ddce6d31e3` | `preprocess_translations.py` | `5847b08b14` |
| `preprocess_translations.yaml` | `55c40fd75c` | `config.yaml` | `a4b7a7b792` |
| `tests/test_french_ingestion.py` | `1ffd9db12e` | `docs/FRENCH_SUPPORT.md` | `97d4cbfe6f` |
| `docs/PROD_INSTANCES.md` | `99fac3bc13` | `README.md` | `5193da5390` |
| `ARCHITECTURE.md` | `1dcf75a7ba` | | |

---

## Round-1 findings — verified fixed

1. **High — Markdown block packing ([`pdf_ingester.py`](../pdf_ingester.py#L292-L310)):**  
   `PdfIngesterWorker._build_chunk_gates` now injects `gate_config["source_language"] = src_lang` for both `ZH_SOURCE_ALIASES` and `FR_SOURCE_ALIASES`, while keeping `section_gate_cfg` scoped to `ZH_SOURCE_ALIASES`. End-to-end check with `PdfIngesterWorker` (`extractor="pymupdf4llm"`, `source_language="fr"`) ingested a mixed document (`FR_PROSE_1`, `FR_PROSE_2`, `EN_PROSE`) as `ACTIVE` with 2 chunks (packed French + isolated English); `en`/`ru` packing is untouched. Covered by `test_french_block_gate_packs_french_and_isolates_english`.

2. **Medium — Document gate ([`preprocess_translations.py`](../preprocess_translations.py#L1077-L1140), [`pdf_ingester.py`](../pdf_ingester.py#L251-L255,L683)):**  
   - Added `source.min_doc_latin_ratio` (default `0.15`) before the lingua window scan: Russian and Chinese documents (with or without an English abstract) now quarantine immediately as `foreign_language_document (latin_ratio=… < 0.15)`.
   - Window width now scales to `min(4000, max(1000, len(stripped) // 3))` for `len(stripped) > 4000`, and single-verdict quarantine is restricted to `len(starts) == 1`. Verified boundary probes:
     - `3,900` chars English → quarantined (`foreign_language_document (lingua=english conf=1.000)`);
     - `4,003` (`2,000` EN + `2,001` FR), `5,504` (`3,200` EN + `2,302` FR), `8,002` (`4,000` EN + `4,000` FR), `12,002` (`4,000` EN + `8,000` FR) → all `None` (`ACTIVE`).
   - Covered by `test_document_gate_quarantines_non_latin_documents`, `test_document_gate_keeps_french_paper_with_english_frontmatter`, and `test_document_gate_quarantines_mid_length_english_paper`.

3. **Medium — French bibliographies & affiliations ([`preprocess_translations.py`](../preprocess_translations.py#L77-L99,L262-L270), [`preprocess_translations.yaml`](../preprocess_translations.yaml#L74-L109)):**  
   - `REFERENCE_HEADING_RE` matches `Références`, `Références bibliographiques`, `Bibliographie` (and ASCII `references bibliographiques`).
   - `REFERENCE_ENTRY_RE` covers Western-European diacritics (`_REF_ENTRY_UPPER`, `_REF_ENTRY_LOWER`) so `[1] É. Galois`, `[2] À. Cauchy`, `Lefèvre, J.`, `Benoît, A.`, and `Côté, M.` match as `reference_like`.
   - `affiliation_keywords` adds `université`, `département`, `institut`, `laboratoire`, `faculté`, `école`, `équipe`, `cnrs`, `inria`, `inserm`, `umr`; `boilerplate_terms` adds `résumé`, `mots-clés`, `mots clés`, `bibliographie`, `références`, `remerciements`. Direct probes confirm all six terms are rejected (`short_boilerplate_only` or `reference_like`).
   - Covered by `test_reference_heading_recognizes_french`, `test_reference_entries_recognize_french_diacritics`, and `test_affiliation_gate_recognizes_french_institutions`.

4. **Low — Inference guard & alias parity ([`preprocess_translations.py`](../preprocess_translations.py#L1217-L1226)):**  
   `source_script_ok` now checks `and "french" not in allowed` in its English fallback branch. `test_fr_aliases_are_consistent_across_modules` verifies all `FR_SOURCE_ALIASES` across `translate_text`, `translate_batch`, and `worker_approver`.

5. **Low — Documentation & config drift:**  
   [`config.yaml:15-24`](../config.yaml#L15-L24), [`README.md:260-301`](../README.md#L260-L301), [`ARCHITECTURE.md:1395-1431`](../ARCHITECTURE.md#L1395-L1431), [`docs/FRENCH_SUPPORT.md:175-178`](../docs/FRENCH_SUPPORT.md#L175-L178), and [`docs/PROD_INSTANCES.md:607-610`](../docs/PROD_INSTANCES.md#L607-L610) are aligned, and broken relative links in `README.md` (`translate_text.py`) and `docs/FRENCH_SUPPORT.md` (`PROD_INSTANCES.md §5`) are fixed.

6. **Low — Lint:**  
   `ruff check tests/test_french_ingestion.py` passes with 0 errors; no diagnostics remain in the added/modified blocks of `preprocess_translations.py` or `pdf_ingester.py`.

---

## Non-blocking operational note

`fr_papers_pipeline` on `hrms-wsl` was deployed earlier at `eb5b9d5` ([`docs/PROD_INSTANCES.md:49`](PROD_INSTANCES.md#L49)); redeploy `feat/french-support` (or post-merge `main`) with `./deploy.sh --clean --dir /mnt/g/Translator/projects/abaspour_test/fr_papers_pipeline` before starting the daemon so the Round-1 fixes are live there.

---

## Verification

- `.venv-local/bin/pytest -q tests/test_french_ingestion.py` → **26 passed**.
- `.venv-local/bin/pytest -q tests/test_french_ingestion.py tests/test_chinese_ingestion.py tests/test_russian_ingestion.py tests/test_source_language_gate.py tests/test_source_math_gate.py tests/test_ingest_extraction_fallback.py` → **272 passed, 3 skipped**.
- `ruff check tests/test_french_ingestion.py` → **All checks passed!**
- Direct Python probes on `HEAD` (`3237333`) verified `PdfIngesterWorker` Markdown ingestion (`1` `ACTIVE` doc, `2` chunks), document-gate window boundaries (`3900`..`12002`), and French boilerplate terms.
