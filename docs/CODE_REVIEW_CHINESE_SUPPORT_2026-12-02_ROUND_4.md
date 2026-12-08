# Code review: Chinese (zh→fa) pipeline support — round 4

**Disposition: NOT PASS on `cd8a994`; both findings fixed in `a505ca5`.**
See [Resolution](#resolution-fixed-in-a505ca5). The review below is preserved as
submitted.

Reviewed `130859e..cd8a994` on `feat/chinese-support`, using `main` at `0bbef4b`
as the compatibility baseline. See the [Round 3 report](CODE_REVIEW_CHINESE_SUPPORT_2026-12-01_ROUND_3.md).

## Medium — Reference metadata split across lines escapes both filters

[`preprocess_translations.py:436–449`](../preprocess_translations.py#L436-L449)
looks for evidence on each line independently. The existing
[continuation test](../tests/test_chinese_ingestion.py#L401-L412) places the
complete year and page range on one continuation line. When a PDF wraps
between those fields, neither line matches the evidence pattern:

```text
[1]张伟, 王明. 关于脉冲电磁场在多层介质中传播问题的实验研究. 物理学报, 2023,
72(10): 405-419.
[2]李明, 周楠. 金属材料内部微观结构变化对断裂韧性的影响分析. 科学通报, 2022,
67(5): 512-524.
[3]王芳, 郑华. 城市交通网络对区域人口分布和经济活动的影响研究. 地理研究, 2021,
40(8): 963-976.
```

**Reproduction:** Use the checked-in gate config with `source_language: zh`.
`130859e` counts three entries and rejects the chunk as `reference_like`.
`cd8a994` counts zero and approves the chunk. The same text on one generated
PDF page was approved through `PdfIngesterWorker` and `ApproverWorker`; the
CSV postprocessor also kept it when supplied a Persian translation. Replacing
only the line breaks between year and volume with spaces restores rejection.

**Suggested fix:** Search for evidence across each whole candidate entry,
joining its continuation lines before matching. End the candidate at the next
entry marker or blank line so evidence cannot cross into a separate entry.
Add this split-year fixture to the source gate and CSV postprocessing tests.

## Medium — Bracketed matrix names still cause wrapped prose to be rejected

[`preprocess_translations.py:61–65`](../preprocess_translations.py#L61-L65)
treats any bracketed string of one to three uppercase letters as a publication
type. That makes ordinary scientific notation count as bibliography evidence
when the paragraph wraps before citation numbers:

```text
为了比较三种离散算法的误差传播特征，我们依据不同的离散格式构造计算模型。已有研究
[1]通过系数矩阵[XYZ]确定了稳定条件，并利用边界条件推导出收敛速度。后续工作
[2]借助状态矩阵[PQR]验证了这些条件在非均匀网格上的适用性。近期文献
[3]利用传递矩阵[ABC]研究模型误差的累积过程，并讨论步长变化对结果的影响。
```

**Reproduction:** Put these four lines on a page using PyMuPDF's `china-s`
font and run plain ingestion and approval with the checked-in gate config
and `source_language: zh`. The document becomes `ACTIVE`, but the gate
counts three entries and rejects its only chunk as `reference_like`. The
same reference check rejects the normalized text in postprocessing.

**Suggested fix:** Match actual GB/T 7714 type codes in citation context,
such as a type suffix on a title followed by publication fields, or require
independent evidence when a bracketed token is ambiguous. Add this prose
fixture alongside positive examples with `[J]`, `[M]`, and `[EB/OL]`.

## Verified fixes and checks

- Round 3's wrapped citation PDF is `ACTIVE` with its chunk approved.
- Full-width `［１］` and `［Ｊ］` markers produce `reference_like` in both source
  approval and CSV postprocessing.
- The recovery CLI dry run produces exactly the plain ingester's chunk text
  and source hashes for the mixed Russian fixture at limits `142` and `165`.
- The `languages`-omitted config restores `main`'s source and postprocess
  verdicts. The verdicts with an explicit candidate list also match `main`.
- **605 tests passed**, including **35** Chinese ingestion tests. Math
  self-test, 567-chunk cache audit, and `git diff --check` passed.
- Ruff and mypy with `--explicit-package-bases` showed no new diagnostics on
  the changed Python files compared with `130859e`. The plain changed-file
  mypy invocation reports the recovery script under two module names because
  it is both passed by path and imported as `scripts.reextract_corrupt_doc`.

## Resolution (fixed in `a505ca5`)

### Reference metadata split across lines — fixed

`_zh_reference_entry_count` now builds each candidate entry from its line-start
`[n]` marker **plus every continuation line**, joined with a space, and matches
the evidence pattern against the whole entry. A candidate ends at the next `[n]`
marker or a blank line, so a year listed under one entry cannot become evidence
for its neighbour. The report's split-year fixture now counts three entries and
returns `reference_like` from the source gate, the shared reference check, and a
`preprocess()` run; the same text with spaces instead of line breaks still
rejects.

A `test_entry_evidence_does_not_cross_an_entry_boundary` case pins the boundary:
two evidence-free entries followed by a year on a continuation line count as one
entry, not three.

### Bracketed matrix names — fixed

Type-suffix evidence now accepts only actual GB/T 7714 document-type codes
(`J, M, C, G, N, D, R, S, P, A, Z, DB, CP, EB, CM, DS`), optionally with a
carrier suffix (`[J/OL]`, `[M/CD]`, `[DB/DK]`, ...), and only as a title suffix
followed by a period (`[J].`, `[EB/OL].`). A bare `[XYZ]`, `[PQR]`, or `[ABC]`
is no longer publication evidence, so the report's matrix prose fixture counts
zero entries and passes the source gate, the postprocessing check, an end-to-end
`preprocess()` run, and a real `PdfIngesterWorker` ingest (document `ACTIVE`,
chunk approved).

Positive coverage asserts `[J]`, `[M]`, `[EB/OL]`, `[J/OL]`, and `[DB]` entries
are still rejected.

### Re-run verification

- Focused Chinese module: **39 passed** (35 before the round-4 fixes).
- Full offline suite: **609 passed**.
- All Round 3 reproductions still pass.
- en/ru differential probe vs `main` `0bbef4b` (373 ru/en paragraphs and whole
  documents): zero differences in word counts, script checks, gate reasons,
  chunk counts and chunk hashes; the 4000-row en→fa postprocess run accepts the
  same 3982 rows with a byte-identical CSV (`cbb063e0…`).
- `ruff`: same diagnostics as before the change (pre-existing `E402` in the
  recovery script and the `defaultdict` `F401`).
- Production host (Python 3.14.5 venv, deployed `62de9a2`): Chinese module
  **39 passed**; full suite 599 passed, 8 skipped, 2 failed. The two failures are
  the same environment-bound tests already shown to fail identically on the
  pre-fix commits (deploy-test `/tmp/opencode` path, syncer legacy-math fan-out),
  not regressions from these fixes.
