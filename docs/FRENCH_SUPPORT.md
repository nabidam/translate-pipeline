# French (`fr→fa`) source support

Status: **implemented** on branch `feat/french-support`, deployed to the
`fr_papers_pipeline` instance (2026-12-11). This document records the readiness
audit, the gaps that blocked French, the changes, and the validation.

## 1. Readiness audit (before the change)

The pipeline had no `fr` branch anywhere, but most of the machinery is
language-parameterized. What already worked when `translate.source_language`
was set to `fr`:

- **Config plumbing** — `source_language` is read generically
  (`pp.source_language_of`, ingester, prompt builder). No enum rejects `fr`.
- **Latin script gate** — `source_script_ok` fell through to its default
  Latin-ratio check, which French prose satisfies.
- **Lingua baseline** — `FOREIGN_LANGUAGE_BASELINE` already listed `French`, so
  the detector could classify French chunks.
- **Catalog identity** — `catalog/identity.py` already accepts `fr` in
  `SUPPORTED_LANGS`.
- **Nested corpus trees** — the ingester walks `input_root/<domain_dir>/`
  recursively (`os.walk`), so a two-level `domain/subfield/*.pdf` corpus needs
  only a `domain_dirs` mapping for the top level.
- **Two-level copies** — deploy never deletes `pdfs/` or the runtime
  `translate_*` directories.

What blocked or degraded French:

| # | Gap | Effect before the fix |
|---|---|---|
| 1 | `preprocess_translations.foreign_language_allowed` returned the YAML `allowed` list (`English`, `Russian`) for any language other than ru/zh/en. | **Hard blocker:** every French chunk was rejected `non_english_language`; nothing could be translated. |
| 2 | `translate_text._split_language` used the legacy Cyrillic-vs-Latin script guess for every non-zh pipeline. | French always used the English `pysbd` segmenter; French abbreviations/quotation marks (`M.`, `Dr`, `«…»`) were mis-split. |
| 3 | `source_document_language_reason` returned `None` for `fr`. | Non-French PDFs (HAL carries English/German papers) were ingested and chunked; the chunk gate rejected them later, wasting DB/chunk work. |
| 4 | `translate_batch.build_system_prompt` fell back to `"fr academic and scientific text"`; `worker_approver` had no French entry. | Typo-looking prompt language (`fr`) and an approval prompt naming `fr` instead of `French`. |
| 5 | `source_script_ok` had no explicit `fr` branch. | Correct by fall-through only; not documented/tested. |
| 6 | `domains.json` had no `Life Sciences` domain. | The HAL `sdv` tree (1,000 PDFs) had no taxonomy home. |

## 2. Changes

### Code

- **`translate_text.py`** — `_FR_SOURCE_ALIASES` (`fr`, `french`, `fra`,
  `français`, `francais`) and `_DEDICATED_SEGMENTERS = {"zh": "zh", "fr": "fr"}`.
  A `fr` pipeline always uses the `pysbd` French segmenter; other pipelines keep
  their legacy per-paragraph choice, so their chunk boundaries do not move.
- **`preprocess_translations.py`**
  - `FR_SOURCE_ALIASES` exported.
  - `source_script_ok`: explicit French branch — Latin floor
    (`min_en_latin_ratio`, 0.30 / 0.20 short). French identity is not a script
    question.
  - `foreign_language_allowed`: `fr → ["French"]`, independent of the shared
    YAML `allowed` list. English abstracts inside French papers are rejected as
    non-French at chunk level.
  - `foreign_language_candidates`: guarantees `French` is in the candidate set
    for a `fr` pipeline.
  - `source_document_language_reason`: new `fr` branch. Because French shares
    the Latin script, it classifies **up to three windows** (start, middle,
    end; 4,000 chars each) with lingua and quarantines only when **no window is
    French** and at least two windows are confidently another language (one
    window is enough for a short document). A HAL-style French paper that opens
    with an English title/abstract page therefore stays ACTIVE; a genuinely
    English/German paper is quarantined as
    `foreign_language_document (lingua=english conf=1.000)`.
  - `source_script_ok` auto-inference: `allowed: [French]` without English
    infers `fr`.
  - CLI `--source-language` help lists `fr`.
- **`translate_batch.py`** — prompt language `French academic and scientific
  text`.
- **`worker_approver.py`** — `fr`/`fra`/`french`/`français`/`francais` → `French`.
- **`domains.json`** — new top-level `Life Sciences` domain with 25 subfields
  (food/nutrition, animal/plant biology, biochem/molecular, cell, development,
  reproduction, bioinformatics, biodiversity, biotechnology, cancer, ecology,
  ethics, genetics, biomedical engineering, food engineering, immunology,
  medicine/pathology, microbiology/parasitology, neuroscience, agriculture,
  pharmaceutical sciences, public health, toxicology, other).
- **`config.yaml` / `preprocess_translations.yaml`** — `fr` documented in the
  source-language list, the document-gate comment, and the foreign-language
  `allowed` note (`ru/zh/en/fr` override it in code).
- **`tests/test_french_ingestion.py`** — 14 tests: segmenter selection and
  abbreviation handling, Latin script gate, chunk gate (French accepted /
  English rejected), French-only allowed set, document gate (French, English,
  short text, no-lingua fallback), postprocess accept/reject, prompt language
  naming for both workers.

### Corpus mapping

`docs/fr_domain_mapping.json` maps the HAL tree
(`/mnt/c/paper/french`, 9 top dirs, 175 level-2 dirs) to the pipeline taxonomy.
Each entry records the source dir, HAL code, HAL French label, pipeline domain,
English subfield, generalized target path, and PDF count. Engineering (`spi`)
is split per subfield (mechanical/electrical/energy/materials/physics/
interdisciplinary); `sdu.astr` → Physics, the rest of `sdu`/`sde` → Earth and
Environmental Sciences; `stat` → Mathematics; `sdv` → Life Sciences.

The corpus was copied to `pdfs/<Domain>/<Subfield>/` inside the instance
(13 GB, 7,327 PDFs, 175/175 directories verified). The ingester walks the
second level recursively and attributes every document to the top-level
domain. Subfields survive in the path and the mapping JSON;
`documents.subfield` is `NULL` (no `book_catalog` was generated — the user
confirmed the mapping JSON is sufficient).

## 3. Validation

### Local

- `tests/test_french_ingestion.py`: **14 passed**.
- Existing language suites (`test_chinese_ingestion.py`,
  `test_russian_ingestion.py`, `test_source_language_gate.py`): **217 passed,
  3 skipped** — no zh/ru behaviour change.
- Full suite: **790 passed, 8 skipped, 2 failed**. Both failures are unrelated
  to this work: `tests/test_catalog_export.py` uses `duckdb.Relation.fetchone`,
  removed by the locally installed duckdb; the catalog code/tests predate this
  branch and were not touched.

### Production (fr_papers_db, no paid calls)

- Document-gate sample of 120 random corpus PDFs: **116 pass, 4 quarantined**
  — all four titles are English (`Quantitative risk assessment…`,
  `Tobramycin and Amikacin…`, `AC Optimal Power Flow…`, `Characterization of
  plasmids…`). French papers whose first page is an English abstract pass.
- Test ingestion (`input_root: ./test_pdfs`, 3 PDFs per mapped domain, 33
  docs), `main.py --once --poll-only`: **32 ACTIVE + 1 English quarantine**,
  **1,077 chunks**, max chunk **3,999 chars** (cap 4,000), **892 approved /
  185 source-gate rejects**, 0 extraction/split errors. Domain attribution
  matched the mapping for all 11 domains present.
- Test state removed afterwards: `test_pdfs/`, chunk cache deleted, DB tables
  truncated (`RESTART IDENTITY`), `input_root` restored to `./pdfs`.

## 4. Instance

See [PROD_INSTANCES.md §4](PROD_INSTANCES.md#4-instance-4--fr_papers_pipeline-french-papers-frfa)
for paths, database, config highlights, and the first-run checklist.
