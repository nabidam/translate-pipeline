# Code review: Chinese (zh→fa) pipeline support — round 3

**Disposition: NOT PASS on `130859e`; all four findings fixed in `2f10be1`.**
See [Resolution](#resolution-fixed-in-2f10be1). The review below is preserved as
submitted.

Reviewed `6b56ded..130859e` on `feat/chinese-support`, with `main` at `0bbef4b`
as the compatibility baseline. See the [Round 2 report](CODE_REVIEW_CHINESE_SUPPORT_2026-12-01_ROUND_2.md).
All findings below were reproduced locally.

## Medium — Citations at the start of wrapped lines reject valid prose

[`preprocess_translations.py:48–50`](../preprocess_translations.py#L48-L50)
counts a line-start `[n]` followed by any Han character as a bibliography
entry. The [regression test](../tests/test_chinese_ingestion.py#L371-L382)
covers markers with line breaks on both sides. A PDF can wrap just before the
marker and keep the following prose on the same line:

```text
近年来科研人员通过多种实验方法研究材料结构与性能之间的关系，已有研究
[1]表明温度变化会显著影响测量结果。新发布的测量规范对环境作出明确要求，后续实验
[2]验证了这一结论并提出新的估算方法。这些改进减少了操作的随机误差，近期工作
[3]扩展了其适用范围，进一步提高了数据分析的准确性。
```

**Reproduction:** Put the four lines on one page with PyMuPDF's `china-s`
font. Run plain ingestion and approval with `translate.source_language: zh`,
`source.min_chars_per_page: 100`, and the checked-in gate YAML. The document
becomes `ACTIVE`, but its only chunk is rejected. The reference count is
three, and both `source_gate_reason` and the postprocess reference check
return `reference_like`. A space after each `]` gives the same result.

**Suggested fix:** Use the line-start marker to identify a candidate Han entry.
Require bibliographic evidence in the entry, such as a publication type marker
(`[J]`, `[M]`, etc.) or a year with volume/page fields, before counting it.
Check continuation lines as part of an entry when needed. Retain the existing
count and density thresholds. Add this PDF layout as a negative case and keep
the positive spaced and unspaced bibliography cases.

## Low — Full-width Chinese references pass approval and are filtered after translation

The [Han entry regex](../preprocess_translations.py#L50) recognizes only
ASCII brackets. [Postprocessing normalizes source text](../preprocess_translations.py#L140-L152)
before running filters, while the [source gate](../source_gate.py#L278-L288)
passes the raw source into the shared reference check.

**Reproduction:** With the stock gate config and `source_language: zh`, use:

```text
［１］张伟. 电磁理论研究[J]. 物理学报, 2023, 72(10): 1-10.
［２］李明. 材料结构分析[J]. 科学通报, 2022, 67(5): 2-12.
［３］王芳. 城市发展模式[J]. 地理研究, 2021, 40(8): 3-13.
```

`source_gate_reason` returns `None`. An offline run through `preprocess()`
with a Persian target rejects the row as `reference_like` after NFKC folds
`［１］` to `[1]`. This can send a bibliography to paid translation.

**Suggested fix:** Recognize both widths of the numbered marker in the shared
Han check, or fold the marker locally during matching. Assert that approval
and CSV postprocessing both return `reference_like` for this fixture.

## Low — Corrupt-document recovery ignores the configured splitter language

[`translate_text.py:42–54`](../translate_text.py#L42-L54) uses script detection
when the caller omits the pipeline language. The [plain ingester](../pdf_ingester.py#L652-L660)
now passes `self.source_language`. The operator-facing
[re-extraction script](../scripts/reextract_corrupt_doc.py#L188-L200) reads the
same configuration but still calls the splitter without its language.

**Reproduction:** Use `translate.source_language: ru` and `max_chars: 165`.
Put the following lines on one page. Plain ingest and the recovery dry run
process the same text (the cp1251 repair leaves it intact):

```text
Результаты измерений приведены ниже. Авторы цитируют первоначальный отчёт:
本实验分为三个阶段，首先制备不同厚度的材料样品并测量其质量与体积。
随后在受控条件下改变温度和压力，记录系统达到平衡时的各个测量参数。
通过独立重复实验检验数据的一致性，并与理论预测的变化趋势进行比较。
这些结果表明，所提出的模型能在不同条件下准确描述材料的力学行为。
最后讨论测量中不确定性的主要来源以及模型在其他条件下的适用范围。
Затем авторы сравнивают обе модели. Подробности приведены в приложении.
```

The Russian ingester writes chunks of lengths `142, 135, 35`. The dry run
selects `zh` and produces `143, 136, 35`, with different source hashes. With
the same text at a limit of `142`, the recovery path also moves split points
(`109, 134, 71`). The script uses these chunks to replace the cache and DB
rows when run with `--apply`.

**Suggested fix:** Pass the language from `translate.source_language` to the
recovery splitter, with the ingester's English default for an unset language.
Assert exact chunk text and hashes against plain ingest for the same fixture.

## Low — Gate configs that omit `languages` get a different fallback

[`source_gate.py:352–355`](../source_gate.py#L352-L355) now shares the
[postprocess candidate default](../preprocess_translations.py#L583-L620).
When `filters.foreign_language_filter.languages` is absent, `main`'s source
gate used English, French, German, Spanish, and Italian. The shared fallback
adds Russian to that approval detector. The checked-in YAML explicitly
includes Russian on both snapshots, so this affects custom gate configs
that rely on the fallback.

**Reproduction:** Load the gate YAML, set `source_language: en`, and remove
`filters.foreign_language_filter.languages`. Run `source_gate_reason` on:

```text
Measurements were taken in the laboratory under controlled conditions. Русский перевод приведён в приложении. Точность определения параметров зависит от объёма выборки. Измеренные результаты согласуются с теоретической моделью.
```

`main` returns `None`; `130859e` returns `non_english_language`. The
postprocessor returned `non_english_language` on both snapshots. This is a
change at approval and can affect gate-aware Markdown packing with a custom
gate config.

**Suggested fix:** Preserve each caller's legacy fallback when the candidate
list is absent and add the Chinese and Japanese candidates for `zh`. Pin the
approval and postprocess behavior in a test without a `languages` key.

## Verification

- **601 tests passed**, including **31** Chinese ingestion tests.
- Round 2's spaced and isolated-marker citation fixtures pass. The original
  mixed Russian fixture matches `main` byte for byte (chunk lengths
  `97, 135, 56`) and passes approval and postprocessing.
- Math self-test, 567-chunk cache audit, and `git diff --check` passed.
- Ruff and mypy showed the same diagnostics as `main` on the reviewed Python
  files: six Ruff diagnostics and 44 mypy errors.

## Resolution (fixed in `2f10be1`)

### Citations at the start of wrapped lines — fixed

A Chinese entry is now counted only when its line-start `[n]` marker is followed
by Han **and** the entry carries bibliographic evidence: a GB/T 7714
publication-type marker (`[J]`, `[M]`, `[C]`, `[EB/OL]`, ...) or a year with
volume/issue, page-range, or page fields (`2023, 72(10): 1-10`). Evidence on the
entry's continuation line counts; a blank line or the next `[n]` closes it. The
existing entry-count and density thresholds are unchanged, and `[n]`-only lines
from wrapped prose no longer count (`reference_entry_count` = 0 for the fixture).

Regression tests cover the report fixture with a space after `]`, the same prose
through a real `PdfIngesterWorker` run (document `ACTIVE`, its single cached
chunk passes both `source_gate_reason` and `reject_references`), and a
book-style bibliography that has no type marker but carries a wrapped
year + page range (still `reference_like`).

### Full-width Chinese references — fixed

The Han entry count NFKC-folds its input locally before matching, so `［１］` /
`［Ｊ］` are recognized exactly as `[1]` / `[J]`. The fold is confined to the
Han-entry scan; en/ru counts are untouched. The full-width bibliography now
returns `reference_like` from `source_gate_reason`, from `reject_references`, and
from an end-to-end `preprocess()` run.

### Corrupt-document recovery splitter language — fixed

New `scripts.reextract_corrupt_doc.split_language(cfg)` returns
`translate.source_language` or the ingester's `en` fallback, and `main()` passes
it to `split_into_chunks`. A `ru` configuration therefore re-chunks the report's
mixed fixture exactly as plain ingestion did, at both `max_chars` 165 and 142,
with identical chunk text and `en_dedup_hash` values. The pre-fix behavior
(script detection selecting `zh`) is asserted to differ.

### Legacy lingua fallback — fixed

`foreign_language_candidates(cfg, src_lang, default=...)` takes the caller's
legacy fallback. The source gate passes its pre-Chinese default
(`English, French, German, Spanish, Italian`) and postprocessing keeps its own
(`... + Russian`). A gate config without a `languages` key now approves the
report fixture at `source_gate_reason` (as `main` did) while postprocessing keeps
returning `non_english_language`, and a zh config without `languages` still gets
the Chinese/Japanese candidates.

### Re-run verification

- Focused Chinese module: **35 passed** (31 before the round-3 fixes).
- Full offline suite: **605 passed**.
- All four report reproductions now behave as requested; Round 2's spaced and
  isolated-marker fixtures still pass.
- en/ru differential probe vs `main` `0bbef4b` (373 ru/en paragraphs and whole
  documents): zero differences in word counts, script checks, gate reasons,
  chunk counts and chunk hashes; the 4000-row en→fa postprocess run accepts the
  same 3982 rows with a byte-identical CSV (`cbb063e0…`).
- `ruff`: same diagnostics as before the change (pre-existing `E402` in the
  script's path-configured imports and the `defaultdict` `F401`).
- Production host (Python 3.14.5 venv, deployed `a8a8bfd`): Chinese module
  **35 passed**; full suite 595 passed, 8 skipped, 2 failed. The two failures are
  the same environment-bound tests proven to fail identically on the pre-fix
  commit (deploy-test `/tmp/opencode` path, syncer legacy-math fan-out), not
  regressions from these fixes.
