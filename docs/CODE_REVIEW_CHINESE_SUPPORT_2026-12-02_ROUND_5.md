# Code review: Chinese (zh→fa) pipeline support — round 5

**Disposition: NOT PASS on `8d70f88`; the finding is fixed in `405f249`.**
See [Resolution](#resolution-fixed-in-405f249). The review below is preserved as
submitted.

Reviewed `cd8a994..8d70f88` on `feat/chinese-support`. See the
[Round 4 report](CODE_REVIEW_CHINESE_SUPPORT_2026-12-02_ROUND_4.md).

## Medium — Sentence-ending matrix names match publication-type suffixes

[`preprocess_translations.py:64–72`](../preprocess_translations.py#L64-L72)
checks for an allowed publication code followed by a full stop anywhere in
the candidate entry. It also matches matrix notation such as `[C]。`, `[M]。`,
and `[R]。` at the end of sentences. When PDF extraction wraps before a citation,
the line-start `[n]` and the matrix name together count as a bibliography entry.

```text
当结构受到周期激励时，需要区分三个矩阵在动力方程中的作用。已有研究
[1]提出的等效模型将阻尼项记为矩阵[C]。集中质量的计算可以参考文献
[2]提出的离散化方案，质量项记为矩阵[M]。关于坐标约束的处理，后续工作
[3]给出了局部坐标系的旋转矩阵[R]。这些矩阵共同决定了系统的响应特征。
```

**Reproduction:** Put these four lines on one page using PyMuPDF's `china-s`
font. With the checked-in gate config and `source_language: zh`, plain
ingestion makes the document `ACTIVE` and approval rejects its only chunk.
The reference count is three, and CSV postprocessing also rejects it as
`reference_like`. Removing just the brackets around the matrix names leaves
the citations in place and drops the reference count to zero.

**Suggested fix:** Treat a type code as one part of an entry. Require
bibliographic context, such as an author/title boundary and a publisher,
journal, or access-date field in the same entry. Keep the split-line
year/volume matching. Add this PDF layout as a negative test and include
positive type-code fixtures with a publisher or access date but no volume or
page range. The [current positive cases](../tests/test_chinese_ingestion.py#L414-L425)
all contain year/volume evidence, so they pass even if the type-code branch
never matches.

## Verification

- The Round 4 PDF with split year and volume fields is rejected as
  `reference_like` at approval and by the CSV postprocessor.
- The Round 4 prose containing `[XYZ]`, `[PQR]`, and `[ABC]` is approved and
  kept in the cleaned CSV. A bibliography with `[M].`, `[D].`, and `[J].` and
  no year/volume pattern is rejected at both stages.
- **609 tests passed**, including **39** Chinese ingestion tests. Math
  self-test, 567-chunk cache audit, and `git diff --check` passed.
- Ruff and mypy with `--explicit-package-bases` showed no new diagnostics on
  the changed Python files compared with `cd8a994`.

## Resolution (fixed in `405f249`)

### Sentence-ending matrix names — fixed

A type suffix now counts only in citation context. `_ZH_ENTRY_EVIDENCE_RE`
requires, within the joined entry:

1. an author/title boundary full stop before the title (`张伟. 题名…`),
2. a real GB/T 7714 type code followed by an ASCII/full-width full stop
   (`[J].`, `[EB/OL].`), and
3. a non-empty publication or access field after it (`物理学报, …`,
   `北京: …`, `[2020-05-01]. …`).

Sentence-ending matrix notation has neither the boundary stop nor the ASCII
suffix stop (`矩阵[C]。`), so the report fixture counts zero entries and passes
the source gate, the postprocessing check, an end-to-end `preprocess()` run, and
a real `PdfIngesterWorker` ingest (document `ACTIVE`, chunk approved). Split-line
year/volume matching is unchanged.

Positive coverage now includes a four-entry bibliography that relies on the type
branch alone (publisher/journal and access-date fields, no volume/page range):
`[M]. 北京: 科学出版社.`, `[D]. 北京: 清华大学.`, `[J]. 物理学报.`, and
`[EB/OL]. [2020-05-01]. https://example.org/data.` all return `reference_like`.

### Re-run verification

- Focused Chinese module: **40 passed** (39 before the round-5 fixes).
- Full offline suite: **610 passed**.
- Round 4 reproductions (split year/volume, `[XYZ]`/`[PQR]`/`[ABC]`) still
  behave as before.
- en/ru differential probe vs `main` `0bbef4b` (373 ru/en paragraphs and whole
  documents): zero differences in word counts, script checks, gate reasons,
  chunk counts and chunk hashes; the 4000-row en→fa postprocess run accepts the
  same 3982 rows with a byte-identical CSV (`cbb063e0…`).
- `ruff`: same pre-existing diagnostics only (recovery script `E402`,
  `defaultdict` `F401`).
- Production host (Python 3.14.5 venv, deployed `d7b7e3c`): Chinese module
  **40 passed**; full suite 600 passed, 8 skipped, 2 failed. The two failures are
  the same environment-bound tests already shown to fail identically on the
  pre-fix commits (deploy-test `/tmp/opencode` path, syncer legacy-math fan-out),
  not regressions from this fix.
