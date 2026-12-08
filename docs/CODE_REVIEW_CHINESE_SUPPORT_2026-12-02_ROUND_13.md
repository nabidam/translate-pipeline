# Code review: Chinese (zh→fa) pipeline support — round 13

**Disposition: NOT PASS.** All five Round 12 findings pass their original
checks. Round 13 confirmed four regressions: two ways to reject technical
prose, a date rule that misses two bibliography formats, and repeated scans
in the journal matcher.

Reviewed `0ac6a1c..087d400` on `feat/chinese-support`. See the
[Round 12 report](CODE_REVIEW_CHINESE_SUPPORT_2026-12-02_ROUND_12.md).
Each classification fixture was written to a one-page PDF with PyMuPDF's
`china-s` font, preserving the line breaks. Plain extraction used
`source_language: zh`, `min_chars_per_page: 100`, and `max_chars: 2000`.
Each PDF produced one chunk. Approval used `ApproverWorker` with SQLite,
the checked-in gate config, math protection enabled, and LLM approval off.
CSV cleaning used `preprocess()` on the extracted chunk with a fixed Persian
test translation. The [reference rule](../preprocess_translations.yaml#L171-L175)
requires at least three entries and six entries per 1,000 characters.

## Medium — Chinese lab date labels count as newspaper mastheads

The [new masthead pattern](../preprocess_translations.py#L111-L138) lets any
short run of Han characters serve as the name. A calibration label followed
by a date and a full stop now counts after a newton unit `[N]`, even when the
candidate continues with experiment prose:

```text
为了追溯载荷测量的配置与记录，本文核对了三份早期实验报告。前人工作
[1]建立了校准模型。输出变量为作用力[N]。校准日期，2021-03-15。第一组试验在恒温环境下进行，后续研究
[2]更新了网格配置。图中纵轴表示纵向载荷[N]。复测日期，2022年6月21日。第二组试验采用相同流程，近期工作
[3]分析了支座受力。仿真直接输出支座反力[N]。归档日期，2023-09-27。第三组试验使用同一组标样。
```

**Confirmed:** `0ac6a1c` counts zero and keeps the chunk at both stages.
`087d400` counts three and rejects it as `reference_like` at both stages.
Replacing only `[N]` with `（牛顿）` restores approval and CSV acceptance.
The [architecture contract](../ARCHITECTURE.md#L1145-L1157) distinguishes
citation mentions from bibliography entries.

**Suggested fix:** Require a bare masthead and full date to close the entry,
or require corroborating publication metadata when more text follows. Keep
the Round 12 masthead fixtures and test a closed lab date inside prose.

## Medium — The journal matcher crosses a sentence boundary and uses an unrelated DOI

The [journal field pattern](../preprocess_translations.py#L139-L146) allows
every ASCII period in the candidate name, so it also crosses complete
sentences. The [DOI lookup](../preprocess_translations.py#L536-L542) then
accepts an identifier anywhere after the date. In this fixture `[J]` is a
joule unit and the DOI identifies a separate waveform deposit:

```text
为比较隔振装置的能量损失，我们采用已有研究的试验方法。文献
[33]建立了校准模型。纵轴表示能量[J]。 Preload remained constant. Load case A, 2024-09-12. 原始波形已另行公开，数据编号为 DOI: 10.5281/zenodo.11111111。
[1]赵敏. 非线性有限元离散模型的时域求解方法研究[J]. 工程力学, 2023, 40(10): 2-12.
[2]王芳. 高速列车车体结构振动响应的试验分析[J]. 振动与冲击, 2022, 41(18): 121-131。
```

**Confirmed:** `0ac6a1c` counts two and keeps the chunk. `087d400` counts
`[33]` as a third entry and rejects the whole chunk as `reference_like` at
both stages. Changing only the period after `constant` to `。` restores the
count of two and acceptance. Removing only the data DOI also restores them.

**Suggested fix:** Limit periods in the journal name to abbreviation syntax
and require the DOI to belong to the publication metadata immediately after
the date. Test this fixture alongside `J. Bridge Eng.`.

## Low — Date closure misses lettered newspaper editions and comma-separated journal DOIs

The [shared date terminator](../preprocess_translations.py#L124-L145) allows
only digits inside edition parentheses and excludes a comma after the date.
Both restrictions lose reference layouts that `0ac6a1c` recognized:

```text
[1]张伟. 优化城市公共交通网络提升通勤效率[N]. 新京报, 2021-03-15(A08).
[2]赵敏. 科学规划助力可持续城市交通体系建设[N]. 光明日报, 2022年6月21日(05).
[3]王芳. 区域交通一体化促进产业资源合理配置[N]. 经济日报, 2023-09-27(07).
```

For the journal case, change `2024-09-12. DOI:` to `2024-09-12, DOI:` in the
first entry of the [online-first fixture](../tests/test_chinese_ingestion.py#L647-L652).

**Confirmed:** For each variant `0ac6a1c` counts three and rejects at both
stages. `087d400` counts two, approves the chunk, and keeps its translation
in the cleaned CSV. The newspaper variant `（第08版）` has the same result
as `(A08)`. Using `(08)` or restoring the period before `DOI:` fixes the
respective count and rejection on `087d400`.

**Suggested fix:** Recognize edition codes and `第…版` in the newspaper tail.
In the journal tail, accept a comma when it introduces attached DOI metadata.

## Low — Each journal candidate can rescan the rest of the entry

Inside the [type-suffix loop](../preprocess_translations.py#L518-L542), every
matched journal field slices and searches the remaining entry for a DOI or
URL. With repeated date fields and no identifier, each search revisits text
that the next candidate will scan again. The baseline searched for DOI/URL
once, consistent with the [near-linear scan contract](../README.md#L214-L217).

**Confirmed:** Timed `reference_entry_count()` on one Han-starting `[1]`
candidate with repeated `测量输出能量[J]。 Phase A, 2024-09-12。` fields and no
DOI or URL. Both revisions count zero. Median per-call times on Python 3.13.1
(five samples of three calls each):

| Source length | `0ac6a1c` | `087d400` |
|---:|---:|---:|
| 1,000 | 0.25 ms | 1.00 ms |
| 2,000 | 0.49 ms | 3.27 ms |
| 4,000 | 0.91 ms | 12.40 ms |
| 8,000 | 1.85 ms | 46.60 ms |

The cost roughly quadruples per doubling at the larger sizes. The
[Round 12 timing test](../tests/test_chinese_ingestion.py#L1217-L1224)
exercises the newspaper branch only.

**Suggested fix:** Match the corroborating identifier inside the attached
journal field without scanning the rest of the entry per candidate. Cover
the repeated `[J]` case in the performance check.

## Verification

- Reproduced all Round 12 classification fixes through PDF ingest, approval,
  and CSV cleaning, including all three Chinese mastheads and the abbreviated
  journal. The Round 12 unbroken Latin newspaper probe improved from 2,202.42
  ms to 1.09 ms at 8,000 characters.
- Offline suite: **652 passed**, including **82** Chinese ingestion tests.
  Math self-test, 567-chunk cache audit, and `git diff --check` passed.
- Ruff and mypy with `--explicit-package-bases` reported identical baseline
  diagnostics on both snapshots (one Ruff and 45 mypy diagnostics).

## Resolution (fixed in `c699d73`)

### Lab date labels as newspaper mastheads — fixed

The `[N]` branch now requires the masthead + full date field to close the
entry: nothing but whitespace may follow the field's date close.
`校准日期，2021-03-15。第一组试验…` keeps running past the date, so the
report fixture counts zero entries and passes the source gate, postprocessing,
`preprocess()`, and a real PDF ingest. A genuine entry that ends exactly at
the labelled date still counts (new control test), and the Round 12 masthead
positives (comma/full-stop/Chinese-date/wrapped dates, Latin and mixed-script
mastheads) still count three.

### Journal field crossing a sentence boundary — fixed

The journal name is now a run of words in which a period is allowed only in
abbreviation syntax (letter, period, then space or field separator), and the
corroborating DOI or URL must start directly after the field's date close.
The report fixture counts its two real entries and stays below the configured
minimum at both stages and through a real PDF ingest; both report controls
(the `。` after `constant`, the removed data DOI) give the same result. The
abbreviated `J. Bridge Eng.` positive still counts three and is rejected at
both stages.

### Lettered editions and comma-separated journal DOIs — fixed

The date's field close recognizes edition codes `(08)`, `(A08)`,
`（第08版）` (and bare `第…版`) and accepts a comma when it introduces the
attached DOI. The report's newspaper variant counts three and is rejected at
both stages and through a real PDF ingest, as is the online-first entry with
`2024-09-12, DOI: …`; the period form is unchanged.

### Repeated journal candidates rescanning the entry tail — fixed

The DOI/URL corroboration is an anchored match at the field's date close
instead of a search over the remaining entry, so each `[J]` candidate does
constant extra work. Median per-call times on the same Python build
(five samples of three calls each):

| Source length | `0ac6a1c` | `087d400` | `c699d73` |
|---:|---:|---:|---:|
| 1,000 | 0.25 ms | 1.00 ms | 0.29 ms |
| 2,000 | 0.49 ms | 3.27 ms | 0.57 ms |
| 4,000 | 0.91 ms | 12.40 ms | 1.15 ms |
| 8,000 | 1.85 ms | 46.60 ms | 2.29 ms |

The repeated `[J]` case is covered by a new timing test.

### Re-run verification

- Focused Chinese module: **91 passed** (82 before the round-13 fixes).
- Full offline suite: **661 passed**.
- The Round 12 unbroken Latin newspaper probe stays fast at 8,000 characters
  (0.92 ms).
- `git diff --check` passed. Ruff and mypy are not installed in this
  workspace venv, so the changed files were exercised through pytest and the
  import/compile path instead.
