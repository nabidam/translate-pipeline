# Code review: Chinese (zh→fa) pipeline support — round 6

**Disposition: NOT PASS on `f321ab5`; all three findings fixed in `412d91d`.**
See [Resolution](#resolution-fixed-in-412d91d). The review below is preserved as
submitted.

Reviewed `8d70f88..f321ab5` on `feat/chinese-support`. See the
[Round 5 report](CODE_REVIEW_CHINESE_SUPPORT_2026-12-02_ROUND_5.md).

## Medium — Decimal points can satisfy the author/title check

[`preprocess_translations.py:68–74`](../preprocess_translations.py#L68-L74)
treats a period anywhere before a bracketed type code as an author/title
boundary. A decimal point qualifies. After `[CODE].`, any non-space character
qualifies as a publication field, including the opening of another sentence.

```text
研究人员需要考察阻尼、质量和坐标转换三个矩阵对结构响应的影响. 可以参考文献
[1]给出的模型，比例系数取0.15，并将阻尼项写成矩阵[C]. 这个矩阵随频率变化. 质量离散沿用文献
[2]提出的方案，计算步长取0.02秒，质量项写成矩阵[M]. 计算后还需要检查收敛性. 最后参照文献
[3]给出的参数，转角设为0.5弧度，坐标变换写成矩阵[R]. 这个矩阵应满足正交条件.
```

**Reproduction:** Put the four lines on one page using PyMuPDF's `china-s`
font. With the checked-in gate config and `source_language: zh`, plain
ingestion creates an `ACTIVE` document. Approval and CSV postprocessing
reject its only chunk as `reference_like`. The matcher counts three entries;
removing the brackets around `C`, `M`, and `R` drops the count to zero.

**Suggested fix:** Match a plausible author field at the start of the
candidate and require publication or access evidence after the type code.
A place/publisher field, publication year, or access date can supply that
evidence. Add this fixture alongside the Round 5 prose and type-only
bibliographies. Keep the separate year/volume check for untyped entries.

## Medium — The reference check now scales quadratically on ordinary prose

The unanchored `[^.．\r\n]+[.．]` branch in
[`preprocess_translations.py:72`](../preprocess_translations.py#L72) scans to
the end of a candidate without an ASCII or full-width period, then repeats
from the next character. Chinese prose commonly uses only `。`. This runs
even when the candidate has no publication-type code at all.

**Reproduction:** Benchmark `pp.reference_entry_count` on a line beginning
with `[1]给出了以下参数：` followed by Chinese prose with `。` and no periods
or type codes. Both snapshots return zero. Local timed calls:

| Characters | `8d70f88` | `f321ab5` |
| --- | ---: | ---: |
| 1,000 | 0.19 ms | 8.27 ms |
| 2,000 | 0.37 ms | 33.08 ms |
| 4,000 | 0.74 ms | 132.58 ms |
| 8,000 | 1.49 ms | 529.65 ms |

At the [Chinese instance's 2,000-character chunk limit](PROD_INSTANCES.md#L515),
the check took about 90 times longer. Approval and CSV postprocessing both
call it.

**Suggested fix:** Locate candidate type suffixes with a simple scan, then
validate the surrounding fields without retrying an unbounded prefix at
each character. Benchmark the no-match case and keep near-linear scaling.

## Low — References using ideographic full stops now pass both filters

[`preprocess_translations.py:72–74`](../preprocess_translations.py#L72-L74)
excludes `。` from both citation delimiters. Bibliographic evidence consisting
of author, title, type, publisher, and year is therefore missed when the
source uses that punctuation and has no volume or page range:

```text
[1]张伟, 李聪。 结构动力分析基础与工程案例[M]。 北京: 科学出版社, 2019。
[2]王丽。 有限元离散模型的时域求解方法研究[D]。 南京: 东南大学, 2022。
[3]赵敏。 集中参数振动系统的建模与误差分析[M]。 上海: 同济大学出版社, 2018。
```

**Reproduction:** `8d70f88` counts three entries and returns `reference_like`
for this text. `f321ab5` counts zero, approves the PDF chunk, and keeps the
row in the cleaned CSV. Changing only the full stops to ASCII periods
restores rejection.

**Suggested fix:** Recognize both full-stop forms once the entry's actual
bibliographic fields are validated. Test the paired bibliography fixtures
and both matrix prose fixtures together.

## Verification

- The original Round 5 PDF is approved and kept in the cleaned CSV.
- **610 tests passed**, including **40** Chinese ingestion tests. The math
  self-test, 567-chunk cache audit, and `git diff --check` passed.
- Ruff and mypy with `--explicit-package-bases` reported no new diagnostics
  on the changed Python files compared with `8d70f88`.

## Resolution (fixed in `412d91d`)

### Decimal points as author/title boundaries — fixed

`_zh_type_suffix_evidence` now validates an entry structurally instead of
searching for a period anywhere before the code:

- Each `[CODE].` / `[CODE]。` is located by a plain linear scan.
- The text before it, up to the entry's first `.` / `．` / `。`, must be a
  plausible author field: 1-40 characters, contains Han, and contains no digits
  or brackets. A decimal point such as `0.15` therefore cannot serve as the
  author/title boundary.
- The text after the code must contain a real publication or access field: a
  place/publisher pair (`北京: 科学出版社`), a publication year with its
  delimiter (`2019。`, `2019,`), an access date (`[2020-05-01]`), or a URL.
  The opening of the next sentence (`这个矩阵随频率变化.`) does not qualify.

The report's decimal fixture counts zero entries and passes the source gate, the
postprocessing check, an end-to-end `preprocess()` run, and a real
`PdfIngesterWorker` ingest (document `ACTIVE`, chunk approved).

### Quadratic reference check — fixed

The unanchored `[^.．\r\n]+[.．]` prefix branch is gone.
`_ZH_TYPE_SUFFIX_RE.finditer` locates type suffixes in one pass, and the head/
tail validation is bounded, so a candidate without a type code costs a single
scan. Measured on a line starting `[1]给出了以下参数：` followed by Chinese prose
with `。` and no periods:

| Characters | `f321ab5` | `412d91d` |
| --- | ---: | ---: |
| 1,000 | 8.27 ms | 0.19 ms |
| 2,000 | 33.08 ms | 0.37 ms |
| 4,000 | 132.58 ms | 0.73 ms |
| 8,000 | 529.65 ms | 1.45 ms |

Scaling is linear again, matching the pre-round-5 `8d70f88` baseline. The
regression test asserts 8,000 characters finish well under a quarter second.

### Ideographic full-stop references — fixed

`。` is accepted for the author boundary, the type-suffix terminator, and the
publication-year delimiter. Paired fixtures with identical content (one with
`.`, one with `。`) both count three entries and return `reference_like` at
approval, postprocessing, and in `preprocess()`. The separate year/volume check
for untyped entries is unchanged.

### Re-run verification

- Focused Chinese module: **43 passed** (40 before the round-6 fixes).
- Full offline suite: **613 passed**.
- Round 5's sentence-matrix fixture and Round 4's `[XYZ]`/`[PQR]`/`[ABC]` and
  split-year fixtures still behave as before.
- en/ru differential probe vs `main` `0bbef4b` (373 ru/en paragraphs and whole
  documents): zero differences in word counts, script checks, gate reasons,
  chunk counts and chunk hashes; the 4000-row en→fa postprocess run accepts the
  same 3982 rows with a byte-identical CSV (`cbb063e0…`).
- `ruff`: same pre-existing diagnostics only (recovery script `E402`,
  `defaultdict` `F401`).
- Production host (Python 3.14.5 venv, deployed `e8bc07e`): Chinese module
  **43 passed**; full suite 603 passed, 8 skipped, 2 failed. The two failures are
  the same environment-bound tests already shown to fail identically on the
  pre-fix commits (deploy-test `/tmp/opencode` path, syncer legacy-math fan-out),
  not regressions from these fixes.
