# Code review: Chinese (zh→fa) pipeline support — round 18

**Disposition: Not ready for an unattended Chinese academic corpus run.** The
exact [Round 17 cases](CODE_REVIEW_CHINESE_SUPPORT_2026-12-03_ROUND_17.md) now
behave as expected. New cases still put mismatched equations and partly
untranslated text in the clean CSV. The default plain extractor can also
submit foreign abstracts or discard adjacent Chinese prose.

Reviewed `feat/chinese-support` at `442510c` plus the working-tree changes
below. Findings were confirmed locally with the checked-in gate settings,
except where the re-gate finding specifies a threshold change.

| File | Reviewed blob | File | Reviewed blob |
|---|---|---|---|
| `preprocess_translations.py` | `6707996cc4` | `preprocess_translations.yaml` | `91566f0c6d` |
| `pdf_ingester.py` | `956e6197a1` | `extractors.py` | `800732d7f1` |
| `chunk_cache.py` | `627a04b4dd` | `source_gate.py` | `f951894532` |
| `worker_approver.py` | `e6732a460e` | `regate_approved_chunks.py` | `327068affd` |
| `reapprove_rejected_chunks.py` | `b685d809ed` | `README.md` | `1bf8aaee7b` |
| `tests/test_chinese_ingestion.py` | `dc95f35ef0` | `tests/test_source_math_gate.py` | `66ef28ff8b` |

| Severity | Confirmed finding |
|---|---|
| High | [Width folding creates unchecked TeX in the clean CSV](#1-width-folding-creates-unchecked-tex-in-the-clean-csv) |
| High | [Scientific abbreviations hide copied Chinese prose](#2-scientific-abbreviations-hide-copied-chinese-prose) |
| Medium | [Plain extraction merges foreign abstracts with Chinese body text](#3-plain-extraction-merges-foreign-abstracts-with-chinese-body-text) |
| Medium | [URL punctuation breaks link exemptions and citation detection](#4-url-punctuation-breaks-link-exemptions-and-citation-detection) |
| Medium | [Volume and page numbers interrupt cross-page bibliographies](#5-volume-and-page-numbers-interrupt-cross-page-bibliographies) |
| Medium | [Appendix headings without spaces still lose Chinese prose](#6-appendix-headings-without-spaces-still-lose-chinese-prose) |
| Low | [Re-gating misses newly eligible reference runs in current caches](#7-re-gating-misses-newly-eligible-reference-runs-in-current-caches) |

## 1. Width folding creates unchecked TeX in the clean CSV

[`canonicalize_row()`](../preprocess_translations.py#L560-L576) computes math
metadata on the raw input. [NFKC normalization](../preprocess_translations.py#L348-L351)
still runs on everything outside the raw literal ranges, including full-width
delimiters the [TeX scanner](../preprocess_translations.py#L279-L288) does not
recognize. The [exact-match gate](../preprocess_translations.py#L1363-L1383)
never checks the new spans. The [documented CSV contract](../README.md#L254-L265)
requires exact TeX matches and auditable math metadata.

**Reproduction:** Append `疲劳寿命的计算模型为＄x＝y＋1＄，并据此比较各组试验结果。`
to the Chinese prose of a `plain` PDF. PyMuPDF `TextWriter` with `Font("cjk")`
preserves the full-width characters. Return a Persian translation containing
`＄x＝y＋2＄`, or omit the formula from the reply.

**Confirmed regression:** The source was approved and the reply stored as
`DONE`. Incremental export and `preprocess_translations.py --source-language zh`
both emitted `$x=y+1$` on the source side. They kept `$x=y+2$` or no formula on
the target side, while reporting `none / 0 / not_applicable`. The parser
recognized the emitted ASCII spans on re-read. On the same raw rows, the
committed `442510c` cleaner returned `math_spans_changed`. The Round 17
control with `（cm³）` inside recognized TeX now preserves the exact bytes.

**Suggested fix:** Keep raw-span equality and verify that prose normalization
does not introduce unvalidated TeX into the final fields.

## 2. Scientific abbreviations hide copied Chinese prose

The [target scanner](../preprocess_translations.py#L42-L54) bridges numbers and
some measurement units, but parentheses containing ordinary acronyms still
end a span. The [residual-Han gate](../preprocess_translations.py#L1189-L1207)
looks at each span independently. The [source-copy score](../preprocess_translations.py#L1388-L1396)
has no Han-specific check.

**Reproduction:** Put the following text in one Chinese PDF paragraph. In the
fake reply, translate the first sentence as `این پژوهش توانایی سه مدل عددی را در پیش‌بینی عمر خستگی مواد مرکب مقایسه می‌کند.`
and append the extracted source after the first `。` unchanged.

```text
本研究比较三种数值模型对复合材料疲劳寿命的预测能力。
基于有限元（FEM）计算应力；以相关法（DIC）测量位移；以载荷传感器（LC）测定载荷。
以均方根误差（RMSE）评价精度；以决定系数（R2）衡量拟合度；以平均绝对误差（MAE）评价偏差。
```

**Confirmed:** The reply copied **58 of 83 source Han characters**. The scanner
saw spans of `5, 8, 10, 10, 9, 12, 4` Han characters; none exceeded the
configured limit of 12. The reply was 39.24% Persian-script, stored as `DONE`,
and kept by both cleaners. The fully translated control with all six acronyms
retained also passed. The exact Round 17 numeric-measurement case now fails
with `residual_han_in_target` as expected.

**Suggested fix:** Measure aggregate source-attested Han prose across acronyms
and units after excluding exact preserved literals and short names.

## 3. Plain extraction merges foreign abstracts with Chinese body text

The [Japanese abstract finder](../preprocess_translations.py#L1120-L1135)
stops at a blank line or one of a [small set of headings](../preprocess_translations.py#L245-L262).
Plain PyMuPDF extraction [keeps only text](../extractors.py#L60-L63), so nearby
layout blocks can have a single newline between them. If the finder extends
into the next section, the kana threshold is applied to both together.
The [Chinese allowlist](../preprocess_translations.py#L1099-L1109) still accepts
a Japanese Lingua verdict when the kana rule does not fire.

**Reproduction:** Render `摘要` with [`ZH_ABSTRACT`](../tests/test_chinese_ingestion.py#L40-L44),
`要旨` with `JA_ABSTRACT`, and `1 研究方法` with the following body as three
separate text blocks on one page. Use `plain` and `max_chars: 2000`.

```text
试验采用独立样本，并按地区分层抽取学校。我们用相同的统计口径核对各组记录。
```

**Confirmed:** The Japanese abstract plus methods text measured **19.82%**
kana. The whole page was approved as one chunk, despite Lingua classifying it
as Japanese at `1.000`, and reached the clean CSV after a fake Persian reply.
With shorter methods text (`各地样本按统一标准分层抽取。复测结果一致。`), the
abstract became an isolated rejection and took the Chinese methods text with
it. Renaming the heading to `1 引言`, or using `pymupdf4llm`, kept both Chinese
blocks and rejected only the Japanese abstract.

A same-page `Abstract` heading plus English prose also reached the clean CSV
with `plain`. In that control, Lingua called the merged chunk Chinese;
`pymupdf4llm` kept the Chinese block and rejected the English block separately.

**Suggested fix:** Preserve layout boundaries for labeled foreign abstracts
before running the chunk gate; keep numbered Chinese sections and inline
quotations eligible.

## 4. URL punctuation breaks link exemptions and citation detection

The [URL body pattern](../preprocess_translations.py#L179-L189) omits commas and
semicolons. The inline matcher handles balanced parentheses separately, but
the newspaper-trailer matcher does not. The cleaner only exempts the
[matched source literals](../preprocess_translations.py#L577-L588), although
the [prompt requires URL preservation](../translate_batch.py#L102-L110).

**Reproduction A:** Include the following whitespace-delimited link in a
Chinese paragraph and copy it byte-for-byte into the Persian reply.

```text
https://data.example.org/archive,国家能源局区域可再生能源电力消纳监测平台
```

**Confirmed:** The scanner stopped at `archive`; the remaining 20 Han
characters were treated as untranslated prose. Sync stored `DONE`, then both
cleaners rejected `residual_han_in_target`. A semicolon behaved the same way;
the percent-encoded comma (`%2C`) and the bare Han path both passed.

**Reproduction B:** In the
[`ZH_ONLINE_NEWSPAPER_URL_BIBLIOGRAPHY`](../tests/test_chinese_ingestion.py#L1061-L1065)
fixture, replace `1615770000.html` with `archive(新闻).html`. The committed
`442510c` code counted three references; the current code counted two. The
bibliography was approved, submitted, and kept in the clean CSV. The
`archive%28新闻%29.html` control was rejected before submission.

**Suggested fix:** Use a bounded URL parser that preserves valid internal
punctuation and still stops at citation delimiters.

## 5. Volume and page numbers interrupt cross-page bibliographies

[`_page_header_between()`](../preprocess_translations.py#L805-L815) accepts one
running header matching [6–24 consecutive Han characters](../preprocess_translations.py#L257).
If the running header has volume or page information, the
[reference-section scan](../preprocess_translations.py#L836-L852) breaks the run,
leaving fragments under the [three-entry minimum](../preprocess_translations.yaml#L174-L177).

**Reproduction:** Place at least 130 characters of Chinese body text,
`参考文献`, and entries `[1]` and `[2]` of
[`ZH_ASCII_BIBLIOGRAPHY`](../tests/test_chinese_ingestion.py#L1120-L1124) on
page 1. Place `工程力学与材料性能研究 第12卷 47` above `[3]` on page 2.

**Confirmed:** The full text counted three references. Both `plain` and
`pymupdf4llm` produced approved chunks with two and one references respectively,
and all three entries reached the clean CSV. Replacing the header with
`工程力学与材料性能研究` or removing it made both backends reject all three
entries while keeping the Chinese body.

**Suggested fix:** Use page position and consecutive citation numbering to
handle running headers with volume and page labels, with a control where
the same text appears inside the page body.

## 6. Appendix headings without spaces still lose Chinese prose

The [appendix-heading pattern](../preprocess_translations.py#L245-L256)
requires whitespace or a colon before the title. An unmatched title and its
prose become [continuation lines of the last reference](../preprocess_translations.py#L754-L778).
The approver then rejects the whole section as `reference_like`.

**Reproduction:** On one page, render Chinese body text followed by
`参考文献` and the same three references. Put the last reference and these
two lines in one text box with single line breaks:

```text
附录A原始数据说明
本文根据公开资料补充了县级样本的测量记录。每组试验记录均包含采集地点和测量条件。
```

**Confirmed:** Both `plain` and `pymupdf4llm` placed the appendix inside the
rejected reference chunk. Only the preceding body text reached the clean CSV.
`附录A 原始数据说明` and `附录A：原始数据说明` kept the same appendix on both
backends while still rejecting the references.

**Suggested fix:** Recognize appendix labels with adjacent Chinese titles at
verified reference ends; test them alongside genuinely wrapped citations.

## 7. Re-gating misses newly eligible reference runs in current caches

[Ingestion](../pdf_ingester.py#L313-L322) only isolates reference runs
satisfying the gate config at that time. The cache still writes
[`split_sections: []`](../pdf_ingester.py#L778-L780) when there are no split
ranges. [`load_gate_chunks()`](../source_gate.py#L197-L221) searches adjacent
chunks only when the field is absent. A stricter reference threshold therefore
has no effect on an existing run split across chunks with an empty field.

**Reproduction:** With `min_reference_entries: 4`, ingest a plain PDF with
Chinese body text on the first page, `参考文献` and `[1]`–`[2]` on the second,
and `[3]` on the third. Approve the chunks, leave them pending, change the
minimum to 3, and run `regate_approved_chunks.py`.

**Confirmed:** All three chunks stayed approved. Re-ingest skipped the
existing PDF and the re-gate CLI reported `passes_current_gate: 3` and zero
rejects. Both reference chunks reached the clean CSV after fake Batch replies.
The same cache texts with `split_sections` absent flagged both reference
chunks. Fresh ingestion at the stricter threshold approved the body and
rejected the isolated reference run.

**Suggested fix:** Re-evaluate uncovered adjacent chunks under the current
thresholds, or retain reference boundaries independently of gate thresholds.

## Round 17 follow-up and verification

- Replayed the 42 prior PDF/backend probes. The exact copied-measurement tail,
  kanji-rich and labeled Japanese abstracts, and page-spanning reference cases
  now fail at the intended stage. The exact Han link, bounded name list,
  tight appendix with a space, and raw TeX with `（cm³）` now reach clean output.
  Both reference fragments in the old `(2, 1)` cache were identified by the
  current cache reader. Journal, newspaper, Chinese prose, and quoted Japanese
  controls from Round 17 still behave as expected.
- Confirmed the new cases through PDF ingestion, SQLite approval state, real
  Batch request construction, fake Batch replies, sync, and incremental CSV
  export. Checked standalone cleaning with `--source-language zh` for the
  math reproduction and exercised the same cleaner on the other raw rows.
  Settings: `zh` → `fa`, `max_chars: 2000` except explicit split controls,
  `min_chars_per_page: 100`, math protection on, LLM approval off. Runtime:
  Python 3.13.1, PyMuPDF / pymupdf4llm 1.28.0, Lingua 2.2.0.
- `uv run --frozen pytest -q`: **723 passed** (153 Chinese ingestion cases).
  Ruff passed for the modified Python files. Focused mypy reported the same
  19 diagnostics as `442510c` across eight production modules. The math
  self-test passed 14 round trips. The read-only cache audit examined 567
  chunks; none contained protected math.
- `/mnt/c/paper/chinese/downloads` was unavailable. The probes establish the
  failure modes; their prevalence in the corpus and live translation quality
  remain unmeasured.
