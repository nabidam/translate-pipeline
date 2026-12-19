# French (`fr→fa`) source support

Status: **implemented** and merged into `main` (2026-12-19, `279d49a`);
deployed to the `fr_papers_pipeline` instance (2026-12-11). This document
records the readiness audit, the gaps that blocked French, the changes, and the
validation.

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
  - `source_document_language_reason`: new `fr` branch. A
    `source.min_doc_latin_ratio` floor (0.15) quarantines non-Latin PDFs before
    lingua, whose Western-European candidate set cannot classify them. Because
    French shares the Latin script, it then classifies **up to three windows**
    (start, middle, end; 4,000 chars each, shrunk to a third of a
    4,001–7,999-char paper) and quarantines only when **no window is French**
    and at least two windows are confidently another language (one window is
    enough for a truly single-window document). A HAL-style French paper that
    opens with an English title/abstract page therefore stays ACTIVE; a
    genuinely English/German paper is quarantined as
    `foreign_language_document (lingua=english conf=1.000)`, and a non-Latin
    paper as `foreign_language_document (latin_ratio=…)`.
  - `PdfIngesterWorker._build_chunk_gates` injects `source_language: fr` into
    the ingest-time block gate, so `pymupdf4llm` Markdown packs French prose up
    to `max_chars` and isolates English abstract blocks instead of emitting one
    chunk per French paragraph. The section-break gate stays Chinese-only, and
    `en`/`ru` packing is untouched.
  - `REFERENCE_HEADING_RE` matches `Références`, `Références bibliographiques`
    and `Bibliographie`; `REFERENCE_ENTRY_RE` covers Western-European
    diacritics in initials and surnames (`[1] É. Galois`, `Lefèvre, J.`).
  - `source_script_ok` auto-inference: `allowed: [French]` without English
    infers `fr`; an `allowed` list containing French no longer falls into the
    English branch.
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
  source-language list, `min_doc_latin_ratio: 0.15` and the three-window rule in
  the document-gate comment, and the foreign-language `allowed` note
  (`ru/zh/en/fr` override it in code). `affiliation_keywords` gains French
  institutional terms (`université`, `département`, `institut`, `laboratoire`,
  `faculté`, `école`, `équipe`, `cnrs`, `inria`, `inserm`, `umr`) and
  `boilerplate_terms` gains French standalone headings (`résumé`, `mots-clés`,
  `mots clés`, `bibliographie`, `références`, `remerciements`).
- **`tests/test_french_ingestion.py`** — 26 tests: segmenter selection and
  abbreviation handling, Latin script gate, chunk gate (French accepted /
  English rejected), French-only allowed set, block packing, document gate
  (French, English, non-Latin, mid-length frontmatter, short text, no-lingua
  fallback), French bibliography headings and accented entries, affiliations,
  alias parity across modules, postprocess accept/reject, prompt language naming
  for both workers.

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

- `tests/test_french_ingestion.py`: **26 passed**.
- French + existing language/gate suites (`test_french_ingestion.py`,
  `test_chinese_ingestion.py`, `test_russian_ingestion.py`,
  `test_source_language_gate.py`, `test_source_math_gate.py`,
  `test_ingest_extraction_fallback.py`): **272 passed, 3 skipped** — no zh/ru
  behaviour change (re-verified at `3237333` after the Round-1 fixes).
- Full suite: **802 passed, 8 skipped, 2 failed**. Both failures are unrelated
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

## 4. Round-1 review fixes

The first code review ([CODE_REVIEW_FRENCH_SUPPORT_2026-12-11.md](CODE_REVIEW_FRENCH_SUPPORT_2026-12-11.md))
found one High and five lower-severity issues; all are fixed in this change set.

- **High — Markdown block packing**: the ingest-time gate now injects
  `source_language: fr`, so `pymupdf4llm`/fallback extraction packs French prose
  instead of isolating every French block. `en`/`ru` packing and the Chinese-only
  section gate are unchanged. Regression tests build the real gate and assert
  French blocks pack while an English block stays isolated.
- **Medium — document gate**: added the `min_doc_latin_ratio` floor for
  non-Latin PDFs, shrank the sampling window to a third of a 4,001–7,999-char
  paper, and made the single-verdict rule apply only when there is truly one
  window. Tests cover Russian/Chinese quarantine and a mid-length French paper
  with a 3,200-char English frontmatter.
- **Medium — French artifacts**: French bibliography headings, accented
  reference entries and affiliation/institutional terms are now recognized; the
  YAML lists and regexes have direct tests.
- **Low — inference/parity**: `source_script_ok` no longer infers `en` when the
  allowed list contains French, and a parametrized test asserts all
  `FR_SOURCE_ALIASES` produce the French segmenter and prompt names in every
  module.
- **Low — docs/lint**: config comments, README links and the §5 instance link
  are corrected, and the new file/blocks pass `ruff check`.

## 5. Round-2 review

The second review
([CODE_REVIEW_FRENCH_SUPPORT_2026-12-11_ROUND_2.md](CODE_REVIEW_FRENCH_SUPPORT_2026-12-11_ROUND_2.md))
reviewed `3237333` (the Round-1 fix commit plus its documentation) and returned
**PASS**: all six Round-1 findings verified fixed against the updated code and
covered by tests, and no blocking finding. It also re-ran the suite (272 passed,
3 skipped on the language/gate subset; 26 French tests) and `ruff` on the new
test file (clean). No code change came out of Round 2; the only follow-up was
redeploying the instance so the Round-1 fixes are live.

## 6. Instance

See [PROD_INSTANCES.md §5](PROD_INSTANCES.md#5-instance-4--fr_papers_pipeline-french-papers-frfa)
for paths, database, config highlights, and the run outcome.

The first full run finished on Dec 19 2026: 186,125 chunks `DONE` (98.0 % of
the approved corpus), 3,755 `FAILED` (mostly Mathematics `provider_output_invalid`),
6,974 documents `COMPLETED`. `normal.extra_body: {reasoning_effort: none}` is
part of this branch and was required to make the run practical. Per-instance
numbers, the metrics rebuild and the shutdown procedure live in
[PROD_INSTANCES.md §5](PROD_INSTANCES.md#5-instance-4--fr_papers_pipeline-french-papers-frfa).
