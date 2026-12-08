# Code review: Chinese (zh→fa) pipeline support — round 11

**Disposition: NOT PASS.** The three exact Round 10 reproductions pass on
`f7f93f4`. The newspaper matcher still rejects valid engineering prose using
`[N]` for newtons, and two previously detected bibliography layouts now pass
both filters.

Reviewed `52738f8..f7f93f4` on `feat/chinese-support`. See the
[Round 10 report](CODE_REVIEW_CHINESE_SUPPORT_2026-12-02_ROUND_10.md).
For each reproduction, put the text on one PDF page with PyMuPDF's `china-s`
font and preserve the line breaks. Use plain ingestion, the checked-in gate
config, `source_language: zh`, and `min_chars_per_page: 100`. Approval used
temporary SQLite; CSV cleaning used supplied Persian rows.

## Medium — `[N]` as a unit still turns dated engineering prose into bibliography

[`preprocess_translations.py:509–515`](../preprocess_translations.py#L509-L515)
checks that a name/date match occurs somewhere after `[N]`. The
[name/date pattern](../preprocess_translations.py#L116-L120) accepts the last
Han characters of an ordinary sentence as the newspaper name. The unit
label `[N]` therefore suffices when a later sentence starts with a date:

```text
为了比较轨道车辆的动力性能，我们重新核对了三份研究的力学模型。已有研究
[1]建立了校准模型。输出变量为作用力[N]。第一组试验在恒温环境下进行。2021-03-15完成了重复测量，后续研究
[2]更新了网格配置。图中纵轴表示纵向载荷[N]。第二组试验采用相同流程。2022-06-21核对了记录，近期工作
[3]分析了支座受力。仿真直接输出支座反力[N]。第三组结果与模型预测一致。2023-09-27公开了原始数据。
```

`f7f93f4` counts three entries and rejects the PDF's only chunk at approval
and in CSV cleaning as `reference_like`. Replacing only the unit labels with
`(牛顿)` drops the count to zero and restores approval.

**Suggested fix:** Validate the newspaper name/date as a field attached to
the type suffix. Do not associate `[N]` with a date in a later sentence.
Keep the comma, full-stop, and wrapped-date newspaper fixtures alongside
this units fixture.

## Low — An online-first journal reference loses its full publication date as evidence

The [generic field matcher](../preprocess_translations.py#L102-L110) no
longer accepts full publication dates. They count under the
[`N` check](../preprocess_translations.py#L511-L515) only. In this list,
the `[J/OL]` item has a journal name, full publication date, and DOI:

```text
[1]张伟, 李明. 基于多源观测数据融合的桥梁结构状态识别方法[J/OL]. 工程力学, 2024-09-12. DOI: 10.6052/j.issn.1000-4750.2024.09.012.
[2]赵敏. 非线性有限元离散模型的时域求解方法研究[J]. 工程力学, 2023, 40(10): 2-12.
[3]王芳. 高速列车车体结构振动响应的试验分析[J]. 振动与冲击, 2022, 41(18): 121-131.
```

`52738f8` counts three and returns `reference_like` at both checks.
`f7f93f4` counts two, below the [configured minimum](../preprocess_translations.yaml#L173),
so the PDF chunk is approved and its Persian translation is kept in the
cleaned CSV. Changing only `2024-09-12` to `2024` restores rejection.

**Suggested fix:** Accept full dates in a structured journal publication
field, with a journal name and corroborating evidence such as a DOI. Keep
the safeguard against loose dates in body prose.

## Low — A Latin-script newspaper name makes an otherwise complete entry invisible

[`preprocess_translations.py:116–120`](../preprocess_translations.py#L116-L120)
requires Han characters immediately before the name/date separator. The
first `[N]` item here has a Chinese byline and title but retains the name of
the newspaper in English:

```text
[1]艾米·哈蒙. 优化城市公共交通网络提升通勤效率[N]. The New York Times, 2021-03-15(08).
[2]赵敏. 科学规划助力可持续城市交通体系建设[N]. 光明日报, 2022-06-21(05).
[3]王芳. 区域交通一体化促进产业资源合理配置[N]. 经济日报, 2023-09-27(07).
```

`52738f8` counts three and rejects the bibliography at both checks.
`f7f93f4` counts two, approves the PDF chunk, and keeps the Persian
translation in the cleaned CSV. Changing only `The New York Times` to
`纽约时报` restores rejection.

**Suggested fix:** Allow Latin-script and mixed-script newspaper names in
the structured `[N]` publication field. Test the English and Chinese name
variants against the `[N]` units prose above.

## Verification

- Both exact Round 10 prose fixtures are approved and kept in CSV cleaning.
  The original Chinese-date newspaper list, its `[N/OL]` variant, the wrapped
  newspaper list, and the traditional-publisher controls are rejected as
  `reference_like` at both stages.
- Both timing fixtures stayed close to linear from 1,000 to 8,000 characters.
  On `f7f93f4`, the 8,000-character checks took **2.98 ms** with repeated
  suffixes and **1.46 ms** without suffixes.
- **637 tests passed**, including **67** Chinese ingestion tests. Math
  self-test, 567-chunk cache audit, and `git diff --check` passed.
- Ruff and mypy with `--explicit-package-bases` showed no new diagnostics
  on the changed Python files compared with `52738f8`.

## Resolution (fixed in `fdc72bd`)

### `[N]` as the newton unit — fixed

A newspaper field now has to be a publication name attached to the type
suffix, not any Han text before a later date. The masthead is restricted to a
Chinese name ending in `报`/`報` (excluding `报告`, `简报`, `通报`, `汇报`)
or a Latin/mixed-script name, and the field itself must start directly after
`[N]`/`[N/OL]` with only whitespace in between. The `[N]` unit in
`输出变量为作用力[N]。第一组试验…。2021-03-15…` therefore supplies no
evidence.

The report fixture counts zero entries and passes the source gate,
postprocessing, `preprocess()`, and a real PDF ingest. The comma, full-stop,
Chinese-date, `[N/OL]`, and wrapped-date newspaper fixtures still count three
and are rejected at both checks.

### Online-first journal full date — fixed

Journals (`[J]` / `[J/OL]`) now accept a journal name followed by a full date
when the entry also carries a DOI or URL. The field must start directly after
the type suffix, so the safeguard against a loose date in body prose remains.
A journal title may contain commas, so a Latin title with a section label is
still matched.

The report fixture counts three entries and is rejected at the source gate,
in postprocessing, through `preprocess()`, and through a real PDF ingest.
Changing the full date back to `2024` still counts through the existing
comma-year branch.

### Latin and mixed-script newspaper names — fixed

The newspaper masthead accepts Latin names (`The New York Times`) and mixed
Chinese/Latin names (`中国日报 China Daily`) in addition to Chinese names. The
report fixture and the mixed-script variant both count three and are rejected
at both checks; the Latin variant also rejects through a real PDF ingest.

### Re-run verification

- Focused Chinese module: **74 passed** (67 before the round-11 fixes).
- Full offline suite: **644 passed**.
- Round 4–10 fixtures still behave as before, including the newspaper
  comma/full-stop/Chinese-date/`[N/OL]`/wrapped controls, traditional
  publishers, long journal names, and the measurement-date, experiment-date,
  organisation-word, publishing-verb, full-stop-date, and publisher-prefix
  prose.
- Timing at 8,000 characters improved after moving the newspaper and journal
  scans behind their type-code checks: repeated matrix suffixes **2.48 ms**,
  suffix-free prose **1.44 ms**.
- `git diff --check` passed. Ruff and mypy are not installed in this
  workspace venv, so the changed files were exercised through pytest and the
  import/compile path instead.
