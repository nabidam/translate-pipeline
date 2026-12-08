# Code review: Chinese (zh→fa) pipeline support — round 15

**Disposition: NOT PASS.** The exact Round 14 classification cases now pass,
and the original tail copies are gone. Round 15 confirmed two ways to reject
technical prose, two ways to miss real bibliographies, and two gaps in the
near-linear scan fix.

Reviewed the `feat/chinese-support` working tree against `eea6fa1`:
`preprocess_translations.py` (`6994de6`), `tests/test_chinese_ingestion.py`
(`15bc8bd`), and `README.md` (`0b78cb1`). See the
[Round 14 report](CODE_REVIEW_CHINESE_SUPPORT_2026-12-02_ROUND_14.md).

For each classification case, both versions ingested a one-page PyMuPDF PDF
with the `china-s` font and the fixture's line breaks. Plain extraction used
`source_language: zh`, `min_chars_per_page: 100`, and `max_chars: 2000`.
Each PDF yielded one identical chunk on both versions. `ApproverWorker` ran
against temporary SQLite with the checked-in gate settings, math protection
enabled, and LLM approval disabled. `preprocess()` cleaned the extracted
chunk with a fixed Persian test translation. The
[reference filter](../preprocess_translations.yaml#L171-L175) requires at least
three entries and six entries per 1,000 characters.

## Medium — The journal matcher still crosses a sentence boundary into a dataset DOI

[`_ZH_JOURNAL_ABBREV_WORD` and `_ZH_JOURNAL_SEP`](../preprocess_translations.py#L168-L180)
allow `FEM.` as an abbreviation and the colon as title punctuation. Together
they turn two unrelated sentences into a journal name. In the
[Round 14 prose fixture](../tests/test_chinese_ingestion.py#L722-L728), replace
`Preload remained constant. Load case A` with `We used FEM. Dataset A: Static Loading`.
The resulting candidate line is:

```text
[33]建立了校准模型。纵轴表示能量[J]。 We used FEM. Dataset A: Static Loading, 2024-09-12, DOI: 10.5281/zenodo.11111111。
```

**Confirmed:** `eea6fa1` counts two entries and keeps the chunk. The working
tree counts the prose at `[33]` as the third and rejects the chunk at approval
and CSV cleaning as `reference_like`. Changing `FEM.` to `FEM。` restores
acceptance. With `We used FEM. Dataset A` or `Tests began in May. Load case A`,
both versions reject the prose: the remaining ambiguity also occurs without
the new colon support.

**Suggested fix:** Require journal-name evidence for ambiguous periods before
accepting the date and DOI. Cover sentence endings such as `FEM.` and `May.`
alongside genuine abbreviated titles.

## Medium — Parenthesized lab notes pass as newspaper language metadata

The [newspaper trailer](../preprocess_translations.py#L146-L152) accepts any
parenthesized text up to 40 characters. The
[entry-end check](../preprocess_translations.py#L569-L578) therefore accepts a
lab note as metadata even though the prose continues past the calibration
date. The [documented exception](../README.md#L217-L220) is for attached URLs
and language notes.

```text
为比较不同平台的测量误差，我们复核了早期研究的方法。文献
[33]建立了校准模型。输出变量为作用力[N]。校准日期，2021-03-15。（首轮样件仅用于验证平台稳定性）。
[1]赵敏. 非线性有限元离散模型的时域求解方法研究[J]. 工程力学, 2023, 40(10): 2-12.
[2]王芳. 高速列车车体结构振动响应的试验分析[J]. 振动与冲击, 2022, 41(18): 121-131。
```

**Confirmed:** `eea6fa1` counts two entries and keeps the chunk. The working
tree counts three and rejects it as `reference_like` at both stages. Removing
only the parentheses restores acceptance. The genuine `(in Chinese).`
newspaper fixture counts three on the working tree.

**Suggested fix:** Match supported language-note forms instead of arbitrary
parentheses. Test a parenthesized prose continuation alongside the language note.

## Low — Common journal abbreviations longer than five letters stop counting

The [abbreviation pattern](../preprocess_translations.py#L168-L172) caps each
period-bearing token at five letters. In the
[online-first journal fixture](../tests/test_chinese_ingestion.py#L647-L652), use
`J. Comput. Phys.` (Journal of Computational Physics) or `J. Geophys. Res.`
(Journal of Geophysical Research) as the first entry's journal name. For the
computational physics variant, the probe also used `10.1016/j.jcp.2024.113362`
as the DOI.

**Confirmed:** `eea6fa1` counts three and rejects both bibliographies;
the working tree counts two, approves them, and keeps them in the cleaned
CSV. `J. Bridge Eng.` still counts on both versions.

**Suggested fix:** Recognize longer journal abbreviations when supported by
the citation context. Add `Comput.` and `Geophys.` to the regression fixtures.

## Low — A `www.` URL followed by a language note still hides a newspaper reference

The [trailer pattern](../preprocess_translations.py#L150-L152) skips whitespace
only before the first trailer token. The URL stops at the next space, and the
[entry-end check](../preprocess_translations.py#L575-L578) fails on the note.
Append ` (in Chinese).` to the first line of the
[`www.` newspaper fixture](../tests/test_chinese_ingestion.py#L746-L751):

```text
[1]张伟. 优化城市公共交通网络提升通勤效率[N/OL]. 新京报, 2021-03-15(08). www.bjnews.com.cn/detail/1615770000.html. (in Chinese).
```

**Confirmed:** Both versions count two entries, approve the bibliography, and
keep it in the cleaned CSV. The reverse order also fails. With either item
alone, the working tree counts three and rejects the bibliography. Adding
`https://` before `www.` also restores rejection, through the
[generic HTTP fallback](../preprocess_translations.py#L102-L110).

**Suggested fix:** Allow whitespace between valid trailer fields and still
require the entry to end after the last field. Test a URL and note together.

## Low — The copy-volume test skips the code it is meant to exercise

The [test](../tests/test_chinese_ingestion.py#L1673-L1689) passes `[1]` into
`_zh_type_suffix_evidence()` as part of its input. The
[production caller](../preprocess_translations.py#L609-L624) strips this
marker first. With the marker present, the
[author check](../preprocess_translations.py#L554-L565) sees the digit and
skips every candidate before either tail check runs.

**Confirmed:** The copy-volume test passes unchanged against `eea6fa1`.
The [timing test](../tests/test_chinese_ingestion.py#L1637-L1655) also passes
against `eea6fa1`: 4× input gives about 4.1× elapsed time for both probes,
below its 12× limit. It does catch the older journal tail search in `087d400`
(about 15×). Removing `[1]` from the direct helper probe yields the following
recorded slice volumes for 8,000-character entries (test limit: 64,000):

| Probe | Characters copied on `eea6fa1` | Characters copied on working tree |
|---|---:|---:|
| Journal date fields | 1,037,265 | 10,807 |
| Newspaper date fields | 1,148,850 | 11,985 |

**Suggested fix:** Pass the marker-free entry to the copy-volume probe and
check that both date branches are exercised. It should fail on `eea6fa1` and
pass with the offset checks.

## Low — Newspaper URL trailers can still scan overlapping entry tails

The [URL trailer branch](../preprocess_translations.py#L150-L152) scans up to
whitespace or a small set of delimiters. In run-together text it can swallow
later `[N].` fields as part of the same URL-like token. The end check then
fails on the trailing prose, so the next candidate scans much of the same
text again. This breaks the [near-linear scan claim](../README.md#L227-L229)
without copying the entry tail.

**Confirmed:** Call `reference_entry_count()` on `[1]给出对称模型。` followed
by repeated `输出变量为作用力[N].校准日期.2021-03-15.www.example.org/` and a
final ` 后续说明`. Both versions return zero. The summed trailer match spans
roughly quadruple on each doubling. Times below are the fastest of seven
calls on Python 3.13.1.

| Source characters | Summed trailer match spans | `eea6fa1` | Working tree |
|---:|---:|---:|---:|
| 1,423 | 22,336 | 0.36 ms | 0.62 ms |
| 2,831 | 89,728 | 0.69 ms | 1.73 ms |
| 5,647 | 359,680 | 1.38 ms | 5.31 ms |
| 11,279 | 1,440,256 | 2.86 ms | 18.40 ms |

The default approval and CSV filters reject this probe as `too_many_urls`
before reference counting. The slowdown affects direct counting or configs
that let URL-dense text reach the reference filter.

**Suggested fix:** Scan URL-like runs once and reuse their end offsets, or
stop a trailer token at the next field boundary. Include URL-bearing probes
in the scaling check.

## Verification

- Ran 24 classification fixtures and controls through PDF ingest, approval,
  and CSV cleaning on both snapshots. The exact Round 14 cases (the lowercase
  sentence ending, three punctuated titles, and separate URL and language
  trailers) now behave as expected. The Round 13 lab-date, journal-prose,
  comma-before-DOI, and newspaper edition cases still pass.
- Offline suite: **669 passed**, including **99** Chinese ingestion tests.
  Math self-test, 567-chunk cache audit, and `git diff --check` passed.
- Ruff and mypy (`--explicit-package-bases`) produced the same diagnostics on
  both snapshots: one Ruff diagnostic and 45 mypy diagnostics.
