# Code review: Chinese (zh→fa) pipeline support — round 9

**Disposition: NOT PASS on `cd703b4`; all three findings fixed in `5f73a0d`.**
See [Resolution](#resolution-fixed-in-5f73a0d). The review below is preserved as
submitted.

Reviewed `afdacb8..cd703b4` on `feat/chinese-support`. See the
[Round 8 report](CODE_REVIEW_CHINESE_SUPPORT_2026-12-02_ROUND_8.md).
For each reproduction, put the text on one PDF page with PyMuPDF's `china-s`
font and preserve the line breaks. Use plain ingestion, the checked-in gate
config, `source_language: zh`, and `min_chars_per_page: 100`. Approval used
temporary SQLite; CSV cleaning used supplied Persian rows.

## Medium — A comma before a measurement date is sufficient bibliography evidence

The [date branch](../preprocess_translations.py#L98-L104) matches a comma and
a year followed by `年` anywhere in the candidate. It never checks for the
journal or newspaper name described in the comment. The
[position check](../preprocess_translations.py#L470-L486) only requires the
date to occur somewhere after a type-like suffix. In prose whose citations
wrap to the next line, the date can belong to a later sentence:

```text
为了复现结构动力学实验，我们汇总了三组公开数据及其采集过程。已有研究
[1]建立了状态模型。阻尼项写为矩阵[C]。为记录误差，2021年3月15日完成第一组试验，后续研究
[2]调整了边界条件。质量项写为矩阵[M]。为验证重复性，2022年6月21日完成第二组试验，近期工作
[3]补充了第三组数据。旋转项写为矩阵[R]。在相同条件下，2023年9月27日完成第三组试验。
```

`afdacb8` counts zero entries. `cd703b4` counts three and rejects the PDF's
only chunk at approval and in CSV cleaning as `reference_like`. Changing
only the commas immediately before the dates to full stops restores approval.

**Suggested fix:** Recognize a date as part of the publication field after
the title/type suffix, rather than treating any later comma and year as a
field. Keep the long journal name and wrapped newspaper date fixtures.

## Medium — `出版` used as a verb satisfies the publisher matcher

The [new `出版` alternative](../preprocess_translations.py#L86-L101) makes
`教材说明：相关内容尚未正式出版。` (“Textbook note: the material has not yet
been formally published”) look like a complete place/publisher pair. Both
sides of the colon can be ordinary prose:

```text
为了比较三份实验报告采用的符号，我们对照了各版本的模型和配套资料。早期工作
[1]给出了校准模型。阻尼项写为矩阵[C]。教材说明：相关内容尚未正式出版。后续研究
[2]提出了离散方案。质量项写为矩阵[M]。版本说明：修订手册已在去年出版。近期工作
[3]改进了转换算法。旋转项写为矩阵[R]。资料说明：补充说明将于明年正式出版。
```

`afdacb8` counts zero and both reference checks pass. `cd703b4` counts three
and returns `reference_like` at approval and in CSV cleaning. Replacing only
`出版` with `发布` in those sentences drops the count back to zero.

**Suggested fix:** Require corroboration for a publisher ending in `出版`,
such as a publication year in the same field or a recognized place and
imprint. Keep the traditional publisher positives and add this prose fixture.

## Low — A full stop between a newspaper name and date now bypasses both filters

[`preprocess_translations.py:102`](../preprocess_translations.py#L102)
requires a comma before a full publication date. A full stop between the
newspaper and date leaves even a type-coded entry with an edition uncounted:

```text
[1]张伟. 优化城市公共交通网络提升通勤效率[N]. 人民日报。2021-03-15(08).
[2]赵敏. 科学规划助力可持续城市交通体系建设[N]. 光明日报。2022-06-21(05).
[3]王芳. 区域交通一体化促进产业资源合理配置[N]. 经济日报。2023-09-27(07).
```

`afdacb8` counts three entries and returns `reference_like` at both checks.
`cd703b4` counts zero, approves the PDF's only chunk, and keeps the Persian
translation in the cleaned CSV. Changing the three separators back to commas
restores rejection.

**Suggested fix:** Accept both separators inside a validated newspaper field.
Test both forms against the measurement-date prose above.

## Verification

- The original Round 8 measurement-date and organization-word PDFs are
  approved and kept in CSV cleaning. The long-journal, traditional-publisher,
  and wrapped-newspaper PDFs are rejected as `reference_like` at both stages.
- The repeated-suffix timing case remained close to linear. At 8,000
  characters it fell from **10.29 ms** to **2.06 ms**. The no-suffix case
  stayed close to linear and increased from **1.50 ms** to **3.14 ms**.
- **626 tests passed**, including **56** Chinese ingestion tests. Math
  self-test, 567-chunk cache audit, and `git diff --check` passed.
- Ruff and mypy with `--explicit-package-bases` showed no new diagnostics on
  the changed Python files compared with `afdacb8`.

## Resolution (fixed in `5f73a0d`)

### Comma before a measurement date — fixed

A publication year now has to close its field. The comma-year branch accepts
`2023,` / `2020.` / a volume-issue continuation, and `年` only when it is
followed by punctuation or the end of the entry (`2003年。`, `2017年。`). The
prose form `为记录误差，2021年3月15日完成…` has `年` followed by a digit, so it
no longer matches.

The report fixture counts zero entries and passes the source gate, the
postprocessing check, an end-to-end `preprocess()` run, and a real
`PdfIngesterWorker` ingest (document `ACTIVE`, chunk approved). The long-journal
and wrapped-newspaper positives still count three.

### `出版` used as a verb — fixed

Bare `出版` is no longer a publisher name. A publisher ending in `出版` is
accepted only when followed by its publication year
(`臺北: 五南圖書出版, 2017年。`), which corroborates the imprint. Prose such as
`教材说明：相关内容尚未正式出版。` has `出版` followed by `。`, not a year, and
supplies no evidence.

The report fixture counts zero entries and passes all four checks plus a real
PDF ingest. The traditional positive list, including
`五南圖書出版, 2017年`, still counts three and is rejected.

### Full stop between newspaper name and date — fixed

A newspaper field accepts either a comma or a full stop between the name and a
full `YYYY-MM-DD` date (whitespace-tolerant at the separators). Both the comma
and full-stop fixtures count three entries and are rejected at the source gate,
in postprocessing, and through a real PDF ingest.

The measurement-date prose above (a comma before `2021年3月15日`, not a
`YYYY-MM-DD` date) stays approved, so the two findings pull in opposite
directions without conflict.

### Re-run verification

- Focused Chinese module: **61 passed** (56 before the round-9 fixes).
- Full offline suite: **631 passed**.
- Round 8 measurement-date/organisation-word prose, long-journal, traditional,
  and wrapped-newspaper fixtures, and the Round 4–7 fixtures all still behave as
  before.
- Timings stay near-linear (`reference_entry_count`, 8,000 characters):
  repeated matrix suffixes **3.08 ms**, suffix-free prose **1.45 ms**. Scanning
  for type suffixes before locating fields keeps the no-suffix case on the fast
  path.
- en/ru differential probe vs `main` `0bbef4b` (373 ru/en paragraphs and whole
  documents): zero differences in word counts, script checks, gate reasons,
  chunk counts and chunk hashes; the 4000-row en→fa postprocess run accepts the
  same 3982 rows with a byte-identical CSV (`cbb063e0…`).
- `ruff`: same pre-existing diagnostics only (recovery script `E402`,
  `defaultdict` `F401`).
- Production host (Python 3.14.5 venv, deployed `9ff1865`): Chinese module
  **61 passed**; full suite 621 passed, 8 skipped, 2 failed. The two failures are
  the same environment-bound tests already shown to fail identically on the
  pre-fix commits (deploy-test `/tmp/opencode` path, syncer legacy-math fan-out),
  not regressions from these fixes.
