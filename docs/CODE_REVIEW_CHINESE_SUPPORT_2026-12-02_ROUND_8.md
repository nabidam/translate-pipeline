# Code review: Chinese (zh→fa) pipeline support — round 8

**Disposition: NOT PASS on `afdacb8`; all four findings fixed in `ab2c1c6`.**
See [Resolution](#resolution-fixed-in-ab2c1c6). The review below is preserved as
submitted.

Reviewed `3e24571..afdacb8` on `feat/chinese-support`. See the
[Round 7 report](CODE_REVIEW_CHINESE_SUPPORT_2026-12-02_ROUND_7.md).
For the reproductions below, put each fixture on one PDF page with PyMuPDF's
`china-s` font and preserve the line breaks. Use plain ingestion, the checked-in
gate config, `source_language: zh`, and `min_chars_per_page: 100`. Approval
was tested with in-memory SQLite, and CSV cleaning with supplied Persian rows.

## Medium — Experiment dates and organization words still count as bibliography evidence

The new [full-date branch](../preprocess_translations.py#L92-L99) applies to
every recognized type code. It accepts a date anywhere in the window after
the suffix, including a measurement date in a new sentence after `[C]。`:

```text
为了复现结构动力学实验，我们汇总了三组公开数据及其采集过程。已有研究
[1]公布了第一组校准数据。阻尼项写为矩阵[C]。第一组样品在2021-03-15测量，后续研究
[2]公布了第二组校准数据。质量项写为矩阵[M]。第二组样品在2022-06-21测量，近期工作
[3]补充了第三组校准数据。旋转项写为矩阵[R]。第三组样品在2023-09-27测量，结果具有良好重复性。
```

`3e24571` counts zero entries. `afdacb8` counts three and rejects the only
chunk at approval and in CSV cleaning as `reference_like`. Replacing just
the three dates with `当年年初` restores approval.

The [publisher branch](../preprocess_translations.py#L84-L95) has a related
problem: it also matches organization-name substrings in ordinary prose, such
as `大学` in `大学生` (“university student”). This PDF still counts three and
is rejected at both stages:

```text
为了评估教学实验的重复性，研究小组整理了三份结构动力学报告。早期工作
[1]给出了第一套方案。阻尼项写成矩阵[C]。实验对象：大学生志愿者参加了第一轮测量，后续研究
[2]调整了边界条件。质量项写成矩阵[M]。数据来源：研究院的公开试验记录用于比对，近期工作
[3]增加了外部测试。旋转项写成矩阵[R]。协作单位：学院的实验人员按照同一流程完成校准。
```

**Suggested fix:** Match publication metadata in context. For `[N]` entries,
look for a newspaper name and its publication date; for a place/publisher
pair, require a complete publisher field. Don’t use a free-standing date or
organization substring to corroborate a type marker. Keep both prose fixtures
alongside the positive newspaper and publisher-only cases.

## Low — The 96-character window cuts off publication metadata after long journal names

[`preprocess_translations.py:479–480`](../preprocess_translations.py#L479-L480)
searches only the first 96 characters after a type suffix. In this three-entry
list, the first publication year starts 108 characters after `[J].`:

```text
[1]张伟, 李明. 针对高频载荷工况的非线性壳体有限元时域误差估计方法及试验结果对比[J]. Proceedings of the Institution of Mechanical Engineers, Part C: Journal of Mechanical Engineering Science, 2024.
[2]赵敏. 非线性有限元离散模型的时域求解方法研究[J]. 工程力学, 2023, 40(10): 2-12.
[3]王芳. 高速列车车体结构振动响应的试验分析[J]. 振动与冲击, 2022, 41(18): 121-131.
```

`3e24571` counts three entries. `afdacb8` counts two, below the configured
minimum, so the chunk is approved and a Persian translation of these
references is kept in the cleaned CSV. Abbreviating only `Proceedings of the
Institution of Mechanical Engineers,` to `Proc. IMechE` restores rejection.

**Suggested fix:** Inspect the publication field within the complete candidate
entry without rescanning the same text for every suffix. Preserve near-linear
scaling and add a positive fixture with a publication year past character 96.

## Low — Some traditional Chinese publisher names no longer qualify

[`preprocess_translations.py:84–95`](../preprocess_translations.py#L84-L95)
uses forms such as `书局` and omits `書局`. None of the three imprints below
matches the new pattern, and no alternate evidence matches:

```text
[1]張偉, 王明. 城市交通網絡的設計與通勤效率研究[M]. 香港: 三聯書店, 2003年。
[2]趙敏, 王強. 都市軌道交通中的結構振動建模與控制[M]. 臺北: 五南圖書出版, 2017年。
[3]王芳, 孫磊. 區域人口流動與公共交通資源配置研究[M]. 臺北: 三民書局, 2018年。
```

`3e24571` counts three and rejects the list. `afdacb8` counts zero, approves
the chunk, and keeps it in the cleaned CSV. The years followed by `年` are
also missed by the [publication-year pattern](../preprocess_translations.py#L96).

**Suggested fix:** Recognize traditional names and date forms in structured
publisher and publication-year fields. Add this list to the positive fixtures.

## Low — A line break inside a newspaper date defeats detection

The [full-date pattern](../preprocess_translations.py#L97) requires the date to
be contiguous, but [entry joining](../preprocess_translations.py#L505-L506)
inserts a space at a PDF line break. In the Round 7 newspaper fixture, insert
a line break after the first hyphen in each date (e.g. `2021-` on one line and
`03-15(08).` on the next). The same three references drop from three counted
entries to zero. The PDF chunk is approved and the row is kept in CSV cleaning.

**Suggested fix:** Allow whitespace at date separators when validating the
publication field and test the wrapped and unwrapped forms together.

## Verification

- The exact Round 7 colon-label prose is approved and kept in the cleaned CSV.
  The unwrapped Round 7 newspaper fixture is rejected as `reference_like` at
  both stages.
- The Round 7 repeated-suffix benchmark now scales close to linearly. At
  2,000 characters, local timings fell from **20.33 ms** to **2.48 ms**; at
  8,000 characters, from **318.59 ms** to **10.22 ms**.
- **617 tests passed**, including **47** Chinese ingestion tests. Math self-test,
  567-chunk cache audit, and `git diff --check` passed.
- Ruff and mypy with `--explicit-package-bases` showed no new diagnostics on
  the changed Python files compared with `3e24571`.

## Resolution (fixed in `ab2c1c6`)

### Experiment dates and organisation words — fixed

Bibliographic fields are now located once for the whole entry with
`_ZH_ENTRY_FIELD_RE.finditer`, and every branch is anchored to its citation
context instead of accepting a free-standing token in the tail:

- **place:publisher** needs a complete publisher name followed by a field
  boundary (`,` `，` `.` `。` `;` `；` `、` or the end of the entry). The
  `大学` inside `大学生`, `研究院的…`, and `学院的…` is a substring, not a
  complete field, so it no longer qualifies.
- **publication year** must follow a comma (`工程力学, 2023,`, `物理学报,
  2020.`), which is the name/year field separator. The measurement date
  `在2021-03-15测量` has no comma before it and is not evidence.
- **newspaper date** also requires the name/comma context before the date;
  **access date** and **URL** remain field forms.

Both prose fixtures count zero entries and pass the source gate, the
postprocessing check, an end-to-end `preprocess()` run, and a real
`PdfIngesterWorker` ingest (document `ACTIVE`, chunk approved). The positive
newspaper and publisher-only lists still count three and four entries.

### Publication metadata after a long journal name — fixed

The fixed 96-character tail window is gone. Fields are collected once per entry,
and each type suffix that passes the author check is correlated with them by
position (`bisect_left`), so the first publication year may sit past character
96 without rescanning the entry for every suffix. The report's list counts three
entries and returns `reference_like` at the source gate, in postprocessing, in
`preprocess()`, and through a real PDF ingest.

Measured on the repeated matrix-label benchmark (no publication field):

| Characters | `afdacb8` | `ab2c1c6` |
| ---: | ---: | ---: |
| 1,000 | 1.20 ms | 0.19 ms |
| 2,000 | 2.44 ms | 0.36 ms |
| 4,000 | 4.92 ms | 0.71 ms |
| 8,000 | 10.04 ms | 1.42 ms |

Scaling stays linear, and the Round 7 scaling test still passes.

### Traditional Chinese publishers — fixed

Added traditional forms (`書店`, `書局`, `印書館`, `大學`, `學院`, `研究院`,
`研究所`, `科學院`, `工程院`, `集團`, `學會`, `協會`, `委員會`, `圖書館`,
`博物館`), and a publication year may be followed by `年`. The report's list
(`香港: 三聯書店, 2003年。`, `臺北: 五南圖書出版, 2017年。`,
`臺北: 三民書局, 2018年。`) counts three entries and is rejected as
`reference_like` at both checks, in `preprocess()`, and through a real PDF
ingest.

### Wrapped newspaper dates — fixed

Whitespace is allowed around the `-` / `/` separators of a newspaper date, so
entry joining at a PDF line break still matches (`2021-` + space + `03-15`). The
wrapped and unwrapped fixtures both count three entries and are rejected at the
source gate, in postprocessing, and through a PDF ingest.

### Re-run verification

- Focused Chinese module: **56 passed** (47 before the round-8 fixes).
- Full offline suite: **626 passed**.
- Round 7 colon-label prose, repeated-suffix scaling, decimal probe, and the
  Round 4–6 fixtures still behave as before.
- en/ru differential probe vs `main` `0bbef4b` (373 ru/en paragraphs and whole
  documents): zero differences in word counts, script checks, gate reasons,
  chunk counts and chunk hashes; the 4000-row en→fa postprocess run accepts the
  same 3982 rows with a byte-identical CSV (`cbb063e0…`).
- `ruff`: same pre-existing diagnostics only (recovery script `E402`,
  `defaultdict` `F401`).
- Production host (Python 3.14.5 venv, deployed `ab1b493`): Chinese module
  **56 passed**; full suite 616 passed, 8 skipped, 2 failed. The two failures are
  the same environment-bound tests already shown to fail identically on the
  pre-fix commits (deploy-test `/tmp/opencode` path, syncer legacy-math fan-out),
  not regressions from these fixes.
