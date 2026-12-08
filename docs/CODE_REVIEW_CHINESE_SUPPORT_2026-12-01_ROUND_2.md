# Code review: Chinese (zh→fa) pipeline support — round 2

**Disposition: NOT PASS on `6b56ded`; both findings fixed in `08f5951`.**
See [Resolution](#resolution-fixed-in-08f5951). The review below is preserved as
submitted.

Reviewed `6b465f3..6b56ded` on `feat/chinese-support`, with `main` at `0bbef4b`
as the compatibility baseline. [Round 1 report](CODE_REVIEW_CHINESE_SUPPORT_2026-12-01.md).

## Medium — Spaced and wrapped Chinese citations still count as references

[`preprocess_translations.py:48–50`](../preprocess_translations.py#L48-L50)
adds a line-start branch for Han entries but leaves Han in the older
whitespace-prefixed branch. Three ordinary inline citations still meet the
bibliography count and density thresholds:

```text
已有研究 [1] 表明该方法有效，后续实验 [2] 验证了这一结论，近期工作 [3] 扩展了其适用范围。
```

With the checked-in gate config and `source_language: zh`, both
`source_gate_reason` and `reject_references` return `reference_like`. The
same happens if the spaces on either side of each citation are line breaks,
which PDF extraction can produce. The new Han branch uses `\s*`, so it can
match the Han text on the following line even if the old branch is corrected.
The current [negative test](../tests/test_chinese_ingestion.py#L369-L375)
only exercises unspaced citations.

**Suggested fix:** Restore the old branch to Latin/Cyrillic only. Keep Han
entries in the line-start branch and use horizontal whitespace before and
after the bracketed number. An in-memory probe of those changes kept spaced
and unspaced reference lists rejected while both prose variants passed the
source gate and shared reference check. Add both prose variants to the test.

## Medium — A Han quotation still changes Russian chunking and approval

[`translate_text.py:19–28`](../translate_text.py#L19-L28) selects `zh` for any
sample with at least 20 Han characters and no more kana than Han. The
[plain and Markdown ingest paths](../pdf_ingester.py#L639-L654) supply no
configured language to the splitter. Separately, the shared
[Lingua candidate list](../preprocess_translations.yaml#L110-L126) enables
Chinese and Japanese even in Russian pipelines.

Reproduce with `split_into_chunks(text, 165)`, then run the source gate on
each chunk with the checked-in YAML and `source_language: ru`. Use this single
paragraph:

```text
Результаты измерений приведены на рис. 1. Полученные значения согласуются с предложенной моделью. Авторы приводят в качестве примера цитату: «在实验条件下测量结果显示该方法适用于不同类型的材料». Этот пример иллюстрирует связь между независимыми наблюдениями. Подробное описание процедуры дано в приложении к статье.
```

| Snapshot | Detected language | Chunk lengths | Approval |
|---|---|---|---|
| `main` (`0bbef4b`) | Russian | 97, 135, 56 | All pass |
| Round 2 (`6b56ded`) | Chinese | 98, 136, 56 | Middle chunk: `non_english_language` |

The input has 222 Cyrillic characters and 25 Han characters. Forcing the
Russian splitter restores the baseline lengths but leaves the rejection.
Restoring the baseline detector candidates restores approval, independently
of the splitter. The original two-block Russian Markdown fixture now passes;
it does not cover this mixed-script case.

**Suggested fix:** Carry the configured source language into plain and Markdown
splitting. For existing `en`/`ru` pipelines, retain the legacy English/Russian
segmenter selection even when the paragraph quotes Han. Scope the new default
Lingua candidates to `zh`, consistently in source gating and postprocessing.
Add a differential test that checks exact chunk text and gate verdicts on
the mixed Russian fixture, alongside the Chinese whitespace round-trip.

## Verification

- All original reproductions pass: Russian Markdown packing, Chinese
  whitespace preservation, standalone headings and unspaced reference lists,
  and short Japanese PDF quarantine. On `6b465f3`, six tests from the current
  Chinese module failed on those cases; all **29** now pass.
- Chinese whitespace and control characters survived in 117 length-limit
  cases each for the real PySBD path and forced regex fallback.
- Full offline suite: **599 passed**. Math self-test, 567-chunk cache audit,
  and `git diff --check` passed. Ruff and mypy reported only baseline diagnostics
  on the reviewed Python files.

## Resolution (fixed in `08f5951`)

### Spaced and wrapped Chinese citations — fixed

`REFERENCE_ENTRY_RE`'s whitespace-prefixed branch is back to Latin/Cyrillic
initials only; Han entries live solely in the line-start branch, which now uses
horizontal whitespace on both sides of the number
(`^[^\S\r\n]*\[\d{1,3}\][^\S\r\n]*[\u4E00-\u9FFF]`). A citation in the
middle of a prose line, separated by spaces or surrounded by line breaks, can no
longer reach the entry-count or density thresholds.

Regression coverage: the unspaced, spaced and line-broken prose variants all
pass `source_gate_reason` and `pp.reject_references`; Chinese reference lists
with no gap, one ASCII space, or one ideographic space (U+3000) after `]` still
return `reference_like`.

### Han quotation no longer changes Russian chunking/approval — fixed

- `split_into_chunks(..., source_language=...)` and
  `split_markdown_into_chunks(..., source_language=...)` accept the configured
  pipeline language, and `PdfIngesterWorker` passes `self.source_language` on
  both the plain and Markdown paths (the process-pool submission carries it too).
  `_split_language` forces `zh` only for a zh pipeline; every other configured
  pipeline keeps main's legacy Cyrillic-dominant choice, so a Han quotation in a
  Russian paragraph cannot switch its segmenter. `_detect_language` (used only by
  callers without a pipeline config) now also requires Han to outnumber
  Cyrillic.
- `preprocess_translations.yaml` is back to the en/ru lingua baseline
  (`English, Russian, French, German, Spanish, Italian`; allowed
  `English, Russian`). New shared helpers (`source_language_of`,
  `foreign_language_candidates`, `foreign_language_allowed`) append
  `Chinese`/`Japanese` and allow them only for a zh pipeline. The source gate
  (`source_gate_reason`) and postprocessing (`reject_foreign_language`) both call
  these helpers, so a chunk cannot get different verdicts between the two.

Regression test `test_russian_mixed_script_chunking_matches_baseline` asserts the
mixed fixture produces exactly the main chunks (97 / 135 / 56 characters, exact
text) with and without an explicit `source_language`, and that every chunk passes
both `source_gate_reason` and `reject_foreign_language` under `ru`.
`test_lingua_candidates_are_scoped_to_the_chinese_pipeline` pins the candidate
and allowed sets for both pipelines.

### Re-run verification

- Focused Chinese module: **31 passed** (29 before the round-2 fixes).
- Full offline suite: **601 passed**.
- Report reproductions: spaced and line-broken citation prose passes the gate
  and shared reference check; spaced/ideographic Chinese bibliographies are
  rejected; the mixed Russian fixture splits into the `main` chunks exactly
  (97/135/56) and every chunk passes both checks under `ru`.
- en/ru differential probe vs `main` `0bbef4b` (373 ru/en paragraphs and whole
  documents): **zero differences** in word counts, script checks, gate reasons,
  chunk counts and chunk hashes; 4000-row en→fa postprocess run accepts the same
  3982 rows with a byte-identical CSV (`cbb063e0…`).
- `ruff`: only the pre-existing `F401` (`defaultdict`) remains.
- Production host (Python 3.14.5 venv, deployed `bae8bdb`): Chinese module
  **31 passed**; full suite 591 passed, 8 skipped, 2 failed. The two failures are
  the same environment-bound tests already shown to fail identically on the
  pre-fix commit (deploy-test `/tmp/opencode` path, syncer legacy-math fan-out),
  not regressions from these fixes.
