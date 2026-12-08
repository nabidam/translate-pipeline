# Code review: Chinese (zh→fa) pipeline support — round 14

**Disposition: NOT PASS.** The original Round 13 classification cases now
behave as expected, and its journal timing improved. Round 14 confirmed
three classification regressions and one incomplete performance fix.

Reviewed `087d400..eea6fa1` on `feat/chinese-support`. See the
[Round 13 report](CODE_REVIEW_CHINESE_SUPPORT_2026-12-02_ROUND_13.md).
For each classification reproduction, put the fixture on one PDF page with
PyMuPDF's `china-s` font, preserving line breaks. Plain extraction used
`source_language: zh`, `min_chars_per_page: 100`, and `max_chars: 2000`.
Each PDF yielded one chunk. Approval used `ApproverWorker` with temporary
SQLite, the checked-in gate config, math protection enabled, and LLM approval
off. CSV cleaning used `preprocess()` on the extracted chunk with a fixed
Persian test translation. The [reference filter](../preprocess_translations.yaml#L171-L175)
requires three entries and six entries per 1,000 characters.

## Medium — An English sentence ending still passes as a journal abbreviation

[`_ZH_JOURNAL_WORD`](../preprocess_translations.py#L146-L160) accepts a period
after any Latin word if whitespace or a comma follows. It reads `constant.` as an
abbreviation and includes the next sentence in the journal name. This
contradicts the [documented sentence-boundary check](../README.md#L219-L222).
The newly accepted comma before `DOI:` supplies the rest of the match:

```text
为比较隔振装置的能量损失，我们采用已有研究的试验方法。文献
[33]建立了校准模型。纵轴表示能量[J]。 Preload remained constant. Load case A, 2024-09-12, DOI: 10.5281/zenodo.11111111。
[1]赵敏. 非线性有限元离散模型的时域求解方法研究[J]. 工程力学, 2023, 40(10): 2-12.
[2]王芳. 高速列车车体结构振动响应的试验分析[J]. 振动与冲击, 2022, 41(18): 121-131。
```

**Confirmed:** `087d400` counts two entries and keeps the chunk. `eea6fa1`
counts the prose at `[33]` as the third, so approval and CSV cleaning reject
the whole chunk as `reference_like`. Replacing just the period after
`constant` with `。`, or removing the data DOI, restores acceptance.

**Suggested fix:** Validate periods as part of journal abbreviation tokens.
Test `constant. Load case A` alongside `J. Bridge Eng.` and the legitimate
comma-DOI fixture.

## Low — Punctuation in legitimate journal titles hides online-first references

The [Latin journal-name grammar](../preprocess_translations.py#L153-L160)
excludes colons and internal commas, and each word must start with a letter,
so a standalone `&` fails. In the first entry of the
[online-first journal fixture](../tests/test_chinese_ingestion.py#L647-L652),
replace the journal name `工程力学` with any of these names:

- `Transportation Research Part C: Emerging Technologies`
- `Earth, Planets and Space`
- `Materials & Design`

**Confirmed:** `087d400` counts three and rejects the bibliography in each
case. `eea6fa1` counts two, approves it, and keeps the translation in the
cleaned CSV. `Journal of Bridge Engineering` and `J. Bridge Eng.` still count
with the updated matcher.

**Suggested fix:** Accept title-internal punctuation and standalone `&` in
the attached journal-name field while keeping the date and DOI boundaries.

## Low — Newspaper references with a `www.` URL or language note now escape filtering

The [entry-end check](../preprocess_translations.py#L549-L555) requires the
date and edition to be the last metadata. The pipeline's
[URL detector](../preprocess_translations.py#L41) recognizes `www.`, but the
[generic reference fallback](../preprocess_translations.py#L102-L110) only
recognizes URLs with `http://` or `https://`.

```text
[1]张伟. 优化城市公共交通网络提升通勤效率[N/OL]. 新京报, 2021-03-15(08). www.bjnews.com.cn/detail/1615770000.html.
[2]赵敏. 科学规划助力可持续城市交通体系建设[N]. 光明日报, 2022年6月21日(05).
[3]王芳. 区域交通一体化促进产业资源合理配置[N]. 经济日报, 2023-09-27(07).
```

**Confirmed:** `087d400` counts three and rejects the bibliography at both
stages. `eea6fa1` counts two and keeps it. Adding only `https://` before
`www.` restores rejection. The print variant, with `[N]` and `(in Chinese).`
instead of the URL, also drops from three entries to two.

**Suggested fix:** Allow structured trailing metadata such as an attached
URL for `[N/OL]` or a language note, and require the entry to end after it.

## Low — Anchored matching still copies the entry tail for every candidate

The [suffix loop](../preprocess_translations.py#L549-L567) no longer searches
each journal tail for an identifier, but `entry[journal.end():].lstrip()`
still copies the remaining text on every candidate. The new newspaper check
does the same with `entry[newspaper.end():].strip()`. Repeated date fields
therefore still have quadratic copy volume, despite the
[near-linear scan contract](../README.md#L222-L224).

**Confirmed:** Each probe starts with `[1]给出对称模型。`, repeats either
`测量输出能量[J]。 Phase A, 2024-09-12。` or
`输出变量为作用力[N]。校准日期，2021-03-15。`, and ends with `后续说明`. The
table sums `len(entry) - match.end()` at each slice, before whitespace
stripping. Neither probe was classified as a reference entry.

| Source length | Characters sliced, journal | Characters sliced, newspaper |
|---:|---:|---:|
| 1,000 | 15,314 | 17,010 |
| 2,000 | 62,880 | 69,720 |
| 4,000 | 254,784 | 282,296 |
| 8,000 | 1,025,687 | 1,136,010 |

The 8,000-character journal probe still improved from 47.71 ms to 2.29 ms
on Python 3.13.1. However, the new
[250 ms timing test](../tests/test_chinese_ingestion.py#L1469-L1482) also
passed against the unfixed `087d400` counter in 55.11 ms.

**Suggested fix:** Use match offsets for the identifier and entry-end
checks. Test work growth across input sizes so the earlier quadratic scan
fails the regression check.

## Verification

- Verified the Round 13 lab-date and journal-prose fixes, both newspaper
  edition variants, and the comma-before-DOI bibliography through PDF
  ingest, approval, and CSV cleaning. Journal identifier scanning became
  faster; the remaining copies are documented above.
- Offline suite: **661 passed**, including **91** Chinese ingestion tests.
  Math self-test, 567-chunk cache audit, and `git diff --check` passed.
- Ruff and mypy with `--explicit-package-bases` showed identical diagnostics
  on `087d400` and `eea6fa1` (one Ruff and 45 mypy diagnostics).
