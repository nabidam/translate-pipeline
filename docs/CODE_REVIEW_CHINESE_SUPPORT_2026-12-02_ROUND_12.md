# Code review: Chinese (zh→fa) pipeline support — round 12

**Disposition: NOT PASS.** All three exact Round 11 reproductions now behave as
expected. Round 12 confirmed five issues: the changed filter rejects technical
prose in two cases, misses two bibliography formats, and takes quadratic time
on unbroken Latin text in the newspaper scan.

Reviewed `f7f93f4..0ac6a1c` on `feat/chinese-support`. See the
[Round 11 report](CODE_REVIEW_CHINESE_SUPPORT_2026-12-02_ROUND_11.md).
For the classification findings, put each fixture on one PDF page using
PyMuPDF's `china-s` font and preserve the line breaks. Use plain extraction,
`source_language: zh`, `min_chars_per_page: 100`, `max_chars: 2000`, the
checked-in gate config, and deterministic approval with math protection enabled.
Each PDF produced one chunk. Results below come from `ApproverWorker` with
temporary SQLite and `preprocess()` with the extracted source and a fixed
Persian test translation. The reference filter requires
[three entries and six entries per 1,000 characters](../preprocess_translations.yaml#L171-L175).

## Medium — English load-case labels can turn `[N]` units into newspaper references

The [Latin masthead pattern](../preprocess_translations.py#L114-L134) accepts
labels such as `Load case A`. The date pattern matches even when the date runs
straight into a prose verb. The field is next to `[N]。`, so it also passes
the [attachment check](../preprocess_translations.py#L554-L560):

```text
为了比较轨道车辆的动力性能，我们重新核对了三份研究的力学模型。已有研究
[1]建立了校准模型。输出变量为作用力[N]。Load case A, 2021-03-15完成了重复测量，后续研究
[2]更新了网格配置。图中纵轴表示纵向载荷[N]。Load case B, 2022-06-21核对了记录，近期工作
[3]分析了支座受力。仿真直接输出支座反力[N]。Load case C, 2023-09-27公开了原始数据。
```

**Confirmed:** `f7f93f4` counts zero and keeps the chunk at both stages.
`0ac6a1c` counts three and rejects it as `reference_like` at both stages.
Replacing only `[N]` with `（牛顿）` restores approval and CSV acceptance.

**Suggested fix:** Require the date to close a publication field, including
valid edition and end-of-field forms. Test the Latin-label prose alongside
the Latin and mixed-script newspaper positives.

## Medium — An earlier DOI can turn a later `[J]` unit into an online-first citation

The [DOI corroboration check](../preprocess_translations.py#L530-L537) searches
the entire candidate before validating the suffix and attached field. In this
chunk the DOI precedes the joule unit `[J]`. The
[journal field pattern](../preprocess_translations.py#L135-L142) reads the next
experiment label and date as journal metadata:

```text
关于支座系统的能量耗散，早期研究
[33]建立了校准模型。原始数据编号见 DOI: 10.5281/zenodo.11111111，测得的能量单位为焦耳[J]。第一组试验，2024-09-12完成了能量校准，并记录了误差。
[1]赵敏. 非线性有限元离散模型的时域求解方法研究[J]. 工程力学, 2023, 40(10): 2-12.
[2]王芳. 高速列车车体结构振动响应的试验分析[J]. 振动与冲击, 2022, 41(18): 121-131.
```

**Confirmed:** `f7f93f4` counts the two bibliography entries and keeps the
chunk. `0ac6a1c` counts `[33]` as the third entry and rejects the whole chunk,
including the body prose, as `reference_like` at both stages.

**Suggested fix:** Bind the corroborating DOI to the matched journal
publication field after its complete date. Keep the original online-first
fixture and a control with a DOI before the suffix.

## Medium — Newspaper matching no longer scales linearly on long Latin runs

The [Latin name branch](../preprocess_translations.py#L114-L119) starts with a
letter followed by an unbounded run of name characters. The
[unanchored scan](../preprocess_translations.py#L523-L529) tries it at each
letter in a long run. When no date follows, the regex reads the remainder of
the run again at each position. The [README describes near-linear field
scanning](../README.md#L214-L217).

**Confirmed:** Timed `reference_entry_count()` on one Han-starting `[1]`
candidate containing `[N]。` and an unbroken Latin identifier, with no
newspaper field. Both revisions count zero. Median per-call times on Python
3.13.1 (five samples of three calls each):

| Source length | `f7f93f4` | `0ac6a1c` |
|---:|---:|---:|
| 1,000 | 0.15 ms | 31.91 ms |
| 2,000 | 0.29 ms | 131.14 ms |
| 4,000 | 0.56 ms | 530.31 ms |
| 8,000 | 1.11 ms | 2,138.20 ms |

The slowdown already shows at the Chinese instance's
[2,000-character budget](PROD_INSTANCES.md#L515). Doubling input length roughly
quadruples runtime. The Round 11 timing controls use matrix suffixes or no
suffix, so they bypass the new `[N]` scan.

**Suggested fix:** Bound the name scan at the actual `[N]` field boundary and
add a timing check that exercises that branch.

## Low — Valid Chinese newspaper names no longer count as references

The [new masthead restriction](../preprocess_translations.py#L111-L119)
requires a Han-only name to end in `报` or `報`. It excludes `南方周末` and
`人民日报海外版`. Its negative lookbehind also excludes `文汇报` because the
last two characters are `汇报`.

```text
[1]张伟. 优化城市公共交通网络提升通勤效率[N]. 南方周末, 2021-03-15(08).
[2]赵敏. 科学规划助力可持续城市交通体系建设[N]. 光明日报, 2022年6月21日(05).
[3]王芳. 区域交通一体化促进产业资源合理配置[N]. 经济日报, 2023-09-27(07).
```

**Confirmed:** `f7f93f4` counts three and rejects the bibliography at both
stages. `0ac6a1c` counts two, approves the chunk, and keeps its translation
in the cleaned CSV. `人民日报海外版` and `文汇报` give the same result when
substituted in entry 1. Replacing entry 1's masthead with `人民日报` restores
the count of three and rejection.

**Suggested fix:** Use the attached type and complete date, with the edition
as corroboration when present, to recognize names outside the suffix heuristic.

## Low — Periods in abbreviated journal names defeat online-first date detection

The [journal field pattern](../preprocess_translations.py#L135-L142) excludes
periods anywhere in the name. Even with an attached full date and one explicit
DOI, `J. Bridge Eng.` fails the match:

```text
[1]张伟, 李明. 基于多源观测数据融合的桥梁结构状态识别方法[J/OL]. J. Bridge Eng., 2024-09-12. DOI: 10.1061/JBENF2.BEENG-6188.
[2]赵敏. 非线性有限元离散模型的时域求解方法研究[J]. 工程力学, 2023, 40(10): 2-12.
[3]王芳. 高速列车车体结构振动响应的试验分析[J]. 振动与冲击, 2022, 41(18): 121-131.
```

**Confirmed:** Both revisions count two with the abbreviated name, so the
bibliography passes approval and CSV cleaning. Changing only `J. Bridge Eng.`
to `Journal of Bridge Engineering` makes `0ac6a1c` count three and reject at
both stages. The new online-first support still misses the abbreviated form.

**Suggested fix:** Allow abbreviation periods in the attached journal name
when a complete publication date and nearby DOI corroborate the field.

## Verification

- All three exact Round 11 PDF reproductions now pass: the original newton
  prose is kept, and the Latin-masthead and online-first bibliographies are
  rejected. Each fixture was compared with `f7f93f4`.
- Offline suite: **644 passed**. Math self-test and the 567-chunk cache audit
  passed. `git diff --check` passed for the reviewed range.
- Ruff and mypy reported the same diagnostics on both snapshots (one Ruff
  diagnostic and 45 mypy diagnostics with `--explicit-package-bases`).

## Resolution (fixed in `515f066`)

### Latin load-case labels before a date — fixed

A publication date now has to close its field: an optional edition `(08)` and
then end-of-field punctuation or the end of the entry. `Load case A,
2021-03-15完成了…` has a Han verb after the date, so the newspaper field does
not match. The masthead itself is now a bounded token rather than a suffix
heuristic, so the date boundary is what separates a masthead from prose.

The report fixture counts zero entries and passes the source gate,
postprocessing, `preprocess()`, and a real PDF ingest. The comma, full-stop,
Chinese-date, `[N/OL]`, and wrapped newspaper positives still count three.

### DOI before a `[J]` unit — fixed

Newspaper and journal fields are matched with `re.match` starting directly at
the type suffix, not by scanning the whole entry. A DOI or URL now corroborates
an online-first journal field only when it appears after that field's complete
date. The DOI before `焦耳[J]` no longer supports the later experiment label.

The report fixture counts two real entries, stays below the configured minimum,
and passes the source gate, postprocessing, `preprocess()`, and a real PDF
ingest. The original online-first fixture still counts three and is rejected.

### Newspaper scan on long Latin runs — fixed

The Latin masthead is bounded and the field match is anchored at the suffix,
instead of an unanchored `finditer` over every letter. The no-date long-run
case is linear again:

| Source length | `0ac6a1c` | `515f066` |
|---:|---:|---:|
| 1,000 | 31.91 ms | 0.12 ms |
| 2,000 | 131.14 ms | 0.23 ms |
| 4,000 | 530.31 ms | 0.48 ms |
| 8,000 | 2,138.20 ms | 0.88 ms |

The 8,000-character case is covered by a new timing test.

### Chinese mastheads outside the suffix heuristic — fixed

Han mastheads no longer have to end in `报`/`報`, and the `汇报` lookbehind is
gone. `南方周末`, `人民日报海外版`, and `文汇报` all count three and are
rejected at both checks with the existing Chinese newspaper date.

### Abbreviated journal names — fixed

The journal name may contain abbreviation periods and internal commas. The
attached field plus the DOI after the date corroborates `J. Bridge Eng.,
2024-09-12. DOI: …`. The fixture counts three and is rejected at both checks
and through a real PDF ingest.

### Re-run verification

- Focused Chinese module: **82 passed** (74 before the round-12 fixes).
- Full offline suite: **652 passed**.
- Round 4–11 fixtures still behave as before, including all newspaper
  separator/date forms, the wrapped date, traditional publishers, the long
  journal name, online-first `工程力学`, and the measurement-date,
  experiment-date, organisation-word, publishing-verb, full-stop-date,
  publisher-prefix, newton-unit, online-first, and Latin/mixed masthead
  controls.
- `git diff --check` passed. Ruff and mypy are not installed in this
  workspace venv, so the changed files were exercised through pytest and the
  import/compile path instead.
