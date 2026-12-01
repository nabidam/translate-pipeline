# Code review: Chinese (zh→fa) pipeline support — round 7

**Disposition: NOT PASS on `3e24571`; all three findings fixed in `83e8aa9`.**
See [Resolution](#resolution-fixed-in-83e8aa9). The review below is preserved as
submitted.

Reviewed `f321ab5..3e24571` on `feat/chinese-support`. See the
[Round 6 report](CODE_REVIEW_CHINESE_SUPPORT_2026-12-02_ROUND_6.md).

## Medium — Prose labels following matrix notation count as publisher fields

[`preprocess_translations.py:83–84`](../preprocess_translations.py#L83-L84)
accepts any 2–20 Han characters followed by a colon and a Han or Latin letter
as a place/publisher field. The
[author check](../preprocess_translations.py#L451-L464) also accepts short
ordinary clauses up to their first full stop. After a PDF wraps before each
citation, phrases such as `需要注意：` (“note that:”) complete the pattern:

```text
为评估边界条件对模态的影响，我们比较了三种结构模型。已有研究
[1]给出了基础模型。阻尼项写成矩阵[C]。需要注意：该矩阵不满足对称性，后续研究
[2]采用了离散质量。质量项写成矩阵[M]。特别说明：计算时忽略较小的非对角项。近期工作
[3]加入了坐标变换。旋转项写成矩阵[R]。实验结果：三个矩阵在试验范围内均表现稳定。
```

**Reproduction:** Put the four lines on one page using PyMuPDF's `china-s`
font. Use plain ingestion, the checked-in gate config, `source_language: zh`,
and `min_chars_per_page: 100`. `3e24571` counts three entries and rejects
the PDF's only chunk at approval and in CSV postprocessing as `reference_like`.
`f321ab5` counts zero and both reference checks pass. On `3e24571`, changing
only the colons to commas restores approval.

**Suggested fix:** Validate the author and publication fields as fields of
the citation. A generic colon label alone should not qualify as a publisher;
require publisher evidence or corroborating metadata. Keep this prose fixture
alongside positive type-only entries with a place and publisher.

## Medium — Each matching suffix can rescan the rest of the entry

[`preprocess_translations.py:451–465`](../preprocess_translations.py#L451-L465)
copies and searches the entire remaining string for every type suffix that
passes the author check. When there are many suffixes and no publication
field, the repeated scans cost quadratic time. The
[new timing test](../tests/test_chinese_ingestion.py#L627-L640) has no type
suffix, so it exercises none of these searches.

**Reproduction:** Start with `[1]给出对称模型。`, then repeat
`阻尼项记为矩阵[C]。质量项记为矩阵[M]。` up to the desired length. The reference
count stays at zero. Local timings for `reference_entry_count` on `3e24571`:

| Characters | Round 6 prose (no suffixes) | Prose with repeated matrix labels |
| ---: | ---: | ---: |
| 1,000 | 0.18 ms | 4.81 ms |
| 2,000 | 0.37 ms | 19.76 ms |
| 4,000 | 0.75 ms | 76.71 ms |
| 8,000 | 1.47 ms | 314.05 ms |

The original no-suffix case improved from 32.26 ms to 0.37 ms at 2,000
characters. With repeated suffixes, doubling input length still takes about
four times as long.

**Suggested fix:** Validate the author once and inspect publication fields
in a single pass, or validate a bounded field after each suffix. Add a
scaling check with multiple recognized suffixes and no publication field.

## Low — Newspaper references with a full publication date escape both filters

The type list [includes `[N]`](../preprocess_translations.py#L64-L66), but the
[publication-year branch](../preprocess_translations.py#L83-L87) requires a
comma or full stop after the year. It misses a newspaper's unbracketed
`YYYY-MM-DD` publication date, even when the newspaper name and edition are
present:

```text
[1]张伟. 优化城市公共交通网络提升通勤效率[N]. 人民日报, 2021-03-15(08).
[2]赵敏. 科学规划助力可持续城市交通体系建设[N]. 光明日报, 2022-06-21(05).
[3]王芳. 区域交通一体化促进产业资源合理配置[N]. 经济日报, 2023-09-27(07).
```

**Reproduction:** Put the three entries on one PDF page with the same config
as above. `f321ab5` returns `reference_like` at both checks. `3e24571` counts
zero, approves the PDF's only chunk, and keeps the row in the cleaned CSV
when supplied a Persian translation.

**Suggested fix:** Recognize a complete publication date in the appropriate
field of a type-coded reference. Add the newspaper fixture without a URL or
volume fields so the date must carry the match.

## Verification

- The Round 6 decimal/matrix PDF is approved and kept in the cleaned CSV.
  Both ASCII and ideographic variants of the Round 6 bibliography are
  rejected as `reference_like` at approval and in CSV cleaning.
- **613 tests passed**, including **43** Chinese ingestion tests. Math
  self-test, 567-chunk cache audit, and `git diff --check` passed.
- Ruff and mypy with `--explicit-package-bases` showed no new diagnostics on
  the changed Python files compared with `f321ab5`.

## Resolution (fixed in `83e8aa9`)

### Prose labels as publisher fields — fixed

The place/publisher branch is no longer a generic `Han{2,20}: letter` label. It
now requires a real publisher or organisation name after the colon
(`出版社`, `印书馆`, `书局`, `报社`, `大学`, `学院`, `研究院`, `研究所`,
`科学院`, `工程院`, `公司`, `集团`, `学会`, `协会`, `委员会`, `图书馆`,
`博物馆`), with a short place token before it. A colon label such as
`需要注意：该矩阵不满足对称性` or `实验结果：三个矩阵在试验范围内均表现稳定`
therefore supplies no publication evidence.

The report fixture counts zero entries and passes the source gate, the
postprocessing check, an end-to-end `preprocess()` run, and a real
`PdfIngesterWorker` ingest (document `ACTIVE`, chunk approved). Positive
type-only entries that rely on place/publisher alone
(`北京: 科学出版社.`, `北京: 清华大学.`) still count, alongside the
journal-year and access-date variants.

### Repeated suffixes rescanned the entry — fixed

`_zh_type_suffix_evidence` now inspects only a fixed **96-character window**
after each suffix (`_ZH_FIELD_WINDOW`) instead of slicing and searching the
remaining entry. The suffix scan is a single `finditer`, so the whole check is
linear in entry length even when many matrix labels pass the author test.

| Characters | `3e24571` (repeated suffixes) | `83e8aa9` |
| ---: | ---: | ---: |
| 1,000 | 4.81 ms | 1.20 ms |
| 2,000 | 19.76 ms | 2.44 ms |
| 4,000 | 76.71 ms | 4.92 ms |
| 8,000 | 314.05 ms | 10.04 ms |

The new scaling test (`test_repeated_type_suffixes_do_not_rescan_the_entry`)
builds 8,000 characters of `阻尼项记为矩阵[C]。质量项记为矩阵[M]。` after an
entry start, asserts zero entries, and caps the run at a quarter second.

### Newspaper publication dates — fixed

The publication-field check accepts an unbracketed `YYYY-MM-DD` date (and
`/` or en-dash variants), so `[N]` references whose only field is the newspaper,
the full date, and the edition (`人民日报, 2021-03-15(08).`) now count. The
report's three-entry fixture counts three entries and returns `reference_like`
at the source gate, in postprocessing, and through a real PDF ingest.

### Re-run verification

- Focused Chinese module: **47 passed** (43 before the round-7 fixes).
- Full offline suite: **617 passed**.
- Round 6 decimal probe, Round 6 paired `.`/`。` bibliographies, and Round 4/5
  fixtures still behave as before.
- en/ru differential probe vs `main` `0bbef4b` (373 ru/en paragraphs and whole
  documents): zero differences in word counts, script checks, gate reasons,
  chunk counts and chunk hashes; the 4000-row en→fa postprocess run accepts the
  same 3982 rows with a byte-identical CSV (`cbb063e0…`).
- `ruff`: same pre-existing diagnostics only (recovery script `E402`,
  `defaultdict` `F401`).
- Production host (Python 3.14.5 venv, deployed `4139a59`): Chinese module
  **47 passed**; full suite 607 passed, 8 skipped, 2 failed. The two failures are
  the same environment-bound tests already shown to fail identically on the
  pre-fix commits (deploy-test `/tmp/opencode` path, syncer legacy-math fan-out),
  not regressions from these fixes.
