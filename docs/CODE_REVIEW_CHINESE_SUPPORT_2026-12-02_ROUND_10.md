# Code review: Chinese (zh→fa) pipeline support — round 10

**Disposition: NOT PASS.** All three exact Round 9 reproductions pass on
`52738f8`. The revised date and publisher rules still reject valid prose,
and newspaper entries with Chinese-formatted dates now escape both filters.

Reviewed `cd703b4..52738f8` on `feat/chinese-support`. See the
[Round 9 report](CODE_REVIEW_CHINESE_SUPPORT_2026-12-02_ROUND_9.md).
For each reproduction, place the text on one PDF page with PyMuPDF's
`china-s` font and preserve the line breaks. Use plain ingestion, the
checked-in gate config, `source_language: zh`, and `min_chars_per_page: 100`.
Approval used temporary SQLite; CSV cleaning used supplied Persian rows.

## Medium — A date at the start of a prose sentence counts as a newspaper date

The [newspaper branch](../preprocess_translations.py#L107) accepts 2–12 Han
characters followed by a full stop and a date. The Han characters can be
the end of any sentence. The [position check](../preprocess_translations.py#L479-L495)
accepts that match after any recognized type code, including matrix labels
such as `[C]。`:

```text
为了复现实验，我们核对了三份论文的模型参数和记录。早期研究
[1]建立了校准模型。阻尼项写为矩阵[C]。第一组试验在恒温环境下进行。2021-03-15完成了重复测量，后续研究
[2]更新了网格配置。质量项写为矩阵[M]。第二组试验采用相同流程。2022-06-21核对了记录，近期工作
[3]分析了坐标变换。旋转项写为矩阵[R]。第三组数据与模型预测一致。2023-09-27公开了原始记录。
```

`cd703b4` counts zero entries. `52738f8` counts three and rejects the only
chunk as `reference_like` at approval and in CSV cleaning. Changing just
the three full stops before the dates to colons restores approval.

**Suggested fix:** Validate the full-stop separator inside a structured
newspaper field tied to `[N]` or `[N/OL]`. Test the original newspaper
fixture and this prose variant together.

## Medium — The `出版` branch accepts the year prefix of a later event date

The [publisher corroboration](../preprocess_translations.py#L106-L108)
accepts four year digits after `出版,` without checking what follows them.
It bypasses the end-of-year check in the next branch. A prose label followed
by a use of the verb `出版` and then an event date matches:

```text
为了比较三份实验报告采用的符号，我们对照了各版本的模型和配套资料。早期工作
[1]给出了校准模型。阻尼项写为矩阵[C]。发行说明：原版手册尚未正式出版，2021年3月15日发布了预告，后续研究
[2]提出了离散方案。质量项写为矩阵[M]。版本说明：配套教材已经正式出版，2022年6月21日补充了勘误，近期工作
[3]改进了转换算法。旋转项写为矩阵[R]。文档说明：该报告将由项目组出版，2023年9月27日公布了目录。
```

Both snapshots count three. On `52738f8`, approval and CSV cleaning reject
the PDF as `reference_like`. Replacing only `出版` with `发行` drops the
count to zero and restores approval.

**Suggested fix:** Use the same complete-year check in the `出版` branch
and validate that the date belongs to the publisher field. Keep the
traditional `臺北: 五南圖書出版, 2017年。` positive fixture.

## Low — Newspaper dates written with 年, 月, and 日 pass both filters

The [date alternatives](../preprocess_translations.py#L107-L108) accept
hyphenated full dates and standalone `YYYY年` fields. A full Chinese date
matches neither, even in an entry with a newspaper name, `[N]`, and edition:

```text
[1]张伟. 优化城市公共交通网络提升通勤效率[N]. 人民日报, 2021年3月15日(08).
[2]赵敏. 科学规划助力可持续城市交通体系建设[N]. 光明日报, 2022年6月21日(05).
[3]王芳. 区域交通一体化促进产业资源合理配置[N]. 经济日报, 2023年9月27日(07).
```

`cd703b4` counts three and returns `reference_like` at both checks.
`52738f8` counts zero, approves the chunk, and keeps its Persian translation
in the cleaned CSV. Changing only the dates to `YYYY-MM-DD` restores rejection.

**Suggested fix:** Accept `YYYY年M月D日` inside a validated newspaper field,
with tests for both date forms and the measurement-date prose above.

## Verification

- The exact Round 9 measurement-date and publishing-verb PDFs are approved
  and kept in CSV cleaning. The exact full-stop newspaper PDF is rejected
  as `reference_like` at both stages, as are the Round 8 wrapped-newspaper
  and traditional-publisher controls.
- Both timing cases stayed close to linear from 1,000 to 8,000 characters.
  At 8,000 characters, the repeated-suffix case went from **1.48 ms** to
  **3.15 ms**; the no-suffix case went from **3.03 ms** to **1.49 ms**.
- **631 tests passed**, including **61** Chinese ingestion tests. Math
  self-test, 567-chunk cache audit, and `git diff --check` passed.
- Ruff and mypy with `--explicit-package-bases` showed no new diagnostics
  on the changed Python files compared with `cd703b4`.

## Resolution (fixed in `9298015`)

### Full stop before a prose date — fixed

A full publication date is now newspaper evidence only after `[N]` or
`[N/OL]`. The hyphenated form (`2021-03-15`) and the Chinese form
(`2021年3月15日`) share one validated newspaper field, with a comma, full
stop, semicolon, or ideographic comma between the name and the date. The
generic field matcher no longer accepts a full date at all: it keeps the
comma-year forms (`工程力学, 2023,`, `物理学报, 2020.`,
`三民書局, 2018年。`) and the access-date/URL forms.

The report fixture counts zero entries and passes the source gate,
postprocessing, an end-to-end `preprocess()` run, and a real
`PdfIngesterWorker` ingest. Replacing the three full stops with commas,
colons, or semicolons also counts zero, so the fix does not depend on the
separator alone. The comma, full-stop, and `[N/OL]` newspaper positives still
count three and are rejected at both checks.

### `出版` year prefix of a later event date — fixed

The `出版` publisher branch now uses the same complete-year check as the
comma-year branch: the year must be followed by field-ending punctuation, or
by `年` and then punctuation or the end of the entry. `出版，2023年9月27日`
has `年` followed by a digit, so it no longer corroborates the type marker.
The traditional positive `臺北: 五南圖書出版, 2017年。` still counts.

The report fixture counts zero entries and passes the source gate,
postprocessing, `preprocess()`, and a real PDF ingest. The Round 9
publishing-verb and measurement-date prose and the traditional bibliography
still behave as before.

### Newspaper `年/月/日` dates — fixed

The validated `[N]` / `[N/OL]` newspaper field accepts `YYYY年M月D日` as well
as `YYYY-MM-DD`. The new fixture counts three entries and is rejected at the
source gate, in postprocessing, through `preprocess()`, and through a real PDF
ingest. The hyphenated newspaper fixtures, including the wrapped-date form,
still count three.

### Re-run verification

- Focused Chinese module: **67 passed** (61 before the round-10 fixes).
- Full offline suite: **637 passed**.
- Round 4–9 fixtures still behave as before, including the comma/full-stop
  newspaper controls, wrapped newspaper date, long journal name, traditional
  publishers, and the measurement-date, experiment-date, organisation-word,
  and publishing-verb prose.
- Timing at 8,000 characters stays near-linear: repeated matrix suffixes
  **3.07 ms**, suffix-free prose **1.46 ms**.
- `git diff --check` passed. Ruff and mypy are not installed in this
  workspace venv, so the changed files were exercised through pytest and the
  compile/import path instead.
