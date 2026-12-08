# Code review: Chinese (zh→fa) pipeline support — round 16

**Disposition: NOT PASS for an unattended Chinese corpus run.** All six exact
Round 15 cases now behave as expected. The end-to-end checks still let a partly
untranslated Chinese response, a standalone Japanese abstract, and a Markdown
bibliography into the cleaned training CSV. The Round 15 fixes also introduce
three bibliography regressions.

Reviewed `feat/chinese-support` at `442510c` plus the working-tree changes to
`preprocess_translations.py` (`7efe5a2`), `tests/test_chinese_ingestion.py`
(`c95a58c`), and `README.md` (`37f2f85`). The three committed blobs at `442510c`
match the snapshot reviewed in [Round 15](CODE_REVIEW_CHINESE_SUPPORT_2026-12-02_ROUND_15.md).

| Severity | Confirmed finding | Affected snapshot |
|---|---|---|
| High | [Untranslated Chinese reaches the clean target](#1-untranslated-chinese-reaches-the-clean-target) | Both |
| Medium | [Japanese abstracts pass the Chinese source gate](#2-japanese-abstracts-pass-the-chinese-source-gate) | Both |
| Medium | [Markdown packing breaks up rejectable bibliographies](#3-markdown-packing-breaks-up-rejectable-bibliographies) | Both |
| Low | [The journal-name guard drops valid abbreviations](#4-the-journal-name-guard-drops-valid-abbreviations) | Working tree |
| Low | [Newspaper references lose Chinese-language notes](#5-newspaper-references-lose-chinese-language-notes) | Working tree |
| Low | [Newspaper references lose URLs with Han paths](#6-newspaper-references-lose-urls-with-han-paths) | Working tree |

## 1. Untranslated Chinese reaches the clean target

The [target script gate](../preprocess_translations.py#L982-L1014) only requires
25% Persian-script characters for a normal pair. The
[copy check](../preprocess_translations.py#L1155-L1163) measures overlap only for
Latin and Cyrillic tokens. The [configured copy limit](../preprocess_translations.yaml#L226-L237)
is `1.00`; lowering it cannot catch a Han-only copy because the overlap score
for that copy is zero.

**Reproduction:** Concatenate these three sentences on one `china-s` PDF page:

```text
本研究考察大学教育制度与区域经济发展之间的关系。
我们整理了各地历年的教育政策与招生统计，分析政策变化对高校人才培养和毕业生就业的影响。
研究发现，区域产业结构、人口流动和财政投入共同影响学生的升学选择。
```

In the fake Batch response, translate only the first sentence as
`این پژوهش رابطهٔ نظام آموزش دانشگاهی و توسعهٔ اقتصادی منطقه‌ای را بررسی می‌کند.`
and append the extracted source after its first `。` to `fa`.

**Confirmed on both snapshots:** The 101-character chunk was approved and
submitted. The reply had 44.76% Persian-script characters and copied 71 of 94
source Han characters. `source_copy_ratio()` returned `0.0`. The
[sync worker](../worker_syncer.py#L251-L269) stored `DONE`, and the
[incremental cleaner](../translation_postprocess.py#L54-L84) kept the entire
untranslated tail in `clean.csv`. Standalone cleaning still accepted the row
with `max_source_copy_ratio: 0`. A complete Persian response passed; a complete
source echo failed as `low_persian_script_signal`.

**Suggested fix:** Add a zh-specific target check for substantial residual Han
prose or copied Han spans. Keep exact TeX and short quoted names eligible. Apply
the check in the shared cleaner so incremental and rebuilt datasets agree.

## 2. Japanese abstracts pass the Chinese source gate

The [document gate](../pdf_ingester.py#L621-L637) measures kana across the entire
PDF. Once it admits a mixed-language document, the chunk gate allows both
[`Chinese` and `Japanese`](../preprocess_translations.py#L920-L929) to preserve
Chinese prose that quotes Japanese. The
[CSV foreign-language check](../preprocess_translations.py#L955-L977) uses the
same allowlist. A standalone Japanese abstract therefore passes both stages in
an otherwise Chinese paper, despite the instance's stated
[Chinese-only output](PROD_INSTANCES.md#L555-L562).

**Reproduction:** Use three pages: the Chinese text from finding 1 followed by
`文章据此讨论公共政策的实施条件，并提出需要纳入长期评估的关键指标。`, the
following Japanese abstract in `japan`, and an English abstract in `helv`:

```text
本研究では、日中両国の大学教育制度の変遷を比較分析する。研究対象は、教育政策の形成過程と地域社会への影響である。分析結果に基づき、今後の共同研究の課題を示す。
```

**Confirmed on both snapshots:** The document's kana share was 11.11%, below
the 20% quarantine threshold. Plain extraction yielded a separate 80-character
Japanese chunk with 30.14% kana share and 64.56% Han. Lingua classified it as
`JAPANESE` with confidence `1.000`. The worker approved it, sent it under the
Chinese prompt, and kept its fake Persian translation in `clean.csv`. The
English abstract was rejected before submission. A Japanese-only PDF was
quarantined, and a Chinese paragraph containing the short quote
`地域社会への影響が見られる。` passed.

**Suggested fix:** Share a conservative chunk-level Japanese rejection rule
between approval and cleaning. Require strong kana evidence across the chunk so
Chinese prose with short Japanese quotations still passes.

## 3. Markdown packing breaks up rejectable bibliographies

[`_pack_gated()`](../translate_text.py#L157-L181) tries to keep each packed group
eligible. When adding the third bibliography block would trigger
`reference_like`, it flushes the first two and starts a new chunk with the
third. Each resulting chunk now falls below the filter's minimum. The
`# 参考文献` heading also falls outside the
[standalone heading pattern](../preprocess_translations.py#L211-L218).

**Reproduction:** On one `china-s` PDF page, put `参考文献` at `(50, 68)` at
15 pt and the three lines of
[`ZH_ASCII_BIBLIOGRAPHY`](../tests/test_chinese_ingestion.py#L805-L809) at
`x=50`, `y=95, 117, 139` at 10 pt. Ingest the same file in separate runs with
`source.extractor: plain` and `source.extractor: pymupdf4llm`. Evaluating the
entire extracted text directly returns `reference_like` on both backends.

| Backend | Entries per cached chunk | Approval | Clean rows after fake Batch |
|---|---|---|---:|
| `plain` | 3 | Rejected as `reference_like` | 0 |
| `pymupdf4llm` | 2, 1 | Both approved | 2 |

**Confirmed on both snapshots.** The Markdown output uses a heading and
blank-line-separated entries. The reproduction selects the Markdown backend
directly; the instance's [configured fallback](PROD_INSTANCES.md#L514-L519) also
uses [this packing path](../pdf_ingester.py#L639-L651) whenever it selects
Markdown output.

**Suggested fix:** Preserve reference-section context through Markdown packing
and approval. Pass a recognized bibliography run as a unit when it fits and
carry that classification across splits when it does not. Test the same PDF
through both backends.

## 4. The journal-name guard drops valid abbreviations

[`_zh_journal_name_is_plausible()`](../preprocess_translations.py#L562-L580)
rejects a name with one dotted abbreviation unless the name starts with a
single-letter initial or contains internal capitals. Its multiple-abbreviation
branch requires every dotted token to have more than one letter, excluding an
initial such as `J.` inside the name.

**Reproduction:** In
[`ZH_LONG_ABBREVIATED_JOURNAL_BIBLIOGRAPHY`](../tests/test_chinese_ingestion.py#L789-L794),
fill the first journal and DOI as follows:

| Journal | DOI in fixture | `442510c` entries | Working-tree entries |
|---|---|---:|---:|
| `Opt. Express` | `10.1364/OE.000001.` | 3 | 2 |
| `Eur. Phys. J. C` | `10.1140/epjc/s10052-024-00001.` | 3 | 2 |

**Confirmed:** The committed snapshot rejected both PDFs at approval and CSV
cleaning as `reference_like`. The working tree approved and kept both.
`J. Bridge Eng.` still counted on both snapshots.

**Suggested fix:** Recognize single abbreviated tokens and interior initials
when the surrounding title and attached publication metadata support them. Keep
the `FEM.` and `May.` prose cases as negative controls.

## 5. Newspaper references lose Chinese-language notes

[`_ZH_LANGUAGE_NOTE`](../preprocess_translations.py#L153-L165) now requires
case-sensitive English language names and lowercase `in`. It no longer accepts
Chinese-language labels after the issue date or sentence-case `(In Chinese).`.

**Reproduction:** Replace `(in Chinese).` in
[`ZH_ONLINE_NEWSPAPER_LANGUAGE_NOTE_BIBLIOGRAPHY`](../tests/test_chinese_ingestion.py#L752-L756)
with `（中文）。`, `（繁體中文）。`, `（中文，附英文摘要）。`, or
`(In Chinese).`. Each PDF counted three entries on `442510c` and two in the
working tree. Approval and CSV cleaning changed from `reference_like` to keep.
The exact lowercase note and `(in Chinese, with English abstract).` still
counted on both snapshots.

**Suggested fix:** Recognize bounded Simplified and Traditional Chinese
language labels and case-fold the English forms. Keep the lab-note case as a
negative control.

## 6. Newspaper references lose URLs with Han paths

[`_ZH_TRAILER_URL`](../preprocess_translations.py#L160-L165) consumes only ASCII
characters after `www.`. A displayed URL's Han slug stops the match, and the
[entry-end check](../preprocess_translations.py#L617-L626) treats the remainder
as prose.

**Reproduction:** In
[`ZH_ONLINE_NEWSPAPER_URL_BIBLIOGRAPHY`](../tests/test_chinese_ingestion.py#L746-L751),
change `www.bjnews.com.cn/detail/1615770000.html.` to
`www.bjnews.com.cn/detail/新闻.html.`. The count fell from three to two; approval
and cleaning changed from `reference_like` on `442510c` to keep in the working
tree. The percent-encoded equivalent `www.bjnews.com.cn/detail/%E6%96%B0%E9%97%BB.html.`
still counted on both snapshots. The `www.` form isolates the trailer branch
from the generic HTTP evidence rule.

**Suggested fix:** Recognize displayed Unicode URLs while stopping at the
next type or field boundary. Test the Unicode and encoded forms alongside the
run-together URL scaling probe.

## Round 15 follow-up

| Round 15 issue | Result in the working tree |
|---|---|
| `FEM.` / `May.` cross a sentence boundary | Both `FEM.` variants and the `May.` case now count two and survive approval and cleaning. |
| Parenthesized lab note counts as newspaper metadata | Now counts two and survives both stages. |
| `J. Comput. Phys.` / `J. Geophys. Res.` missed | Both now count three and are rejected at both stages. See finding 4 for new regressions. |
| `www.` plus a language note missed | Both orders now count three and are rejected at both stages. See findings 5–6 for new regressions. |
| Copy-volume probe skipped the date branches | Marker-free probe now exercises them. At 8,000 characters it copies 10,807 characters for journal fields and 11,985 for newspaper fields, matching `442510c`. The revised test fails against `eea6fa1`, which still copied tails. |
| Newspaper URL trailers rescan overlapping tails | On the same repeated-field probe, from 1,423 to 11,279 source characters, summed trailer match spans grew from 22,336 to 1,440,256 on `442510c` and from 512 to 4,096 in the working tree. Both count zero entries. |

The span measurements confirm the URL scan fix. The new
[wall-clock regression](../tests/test_chinese_ingestion.py#L1781-L1803) is
borderline against `442510c`: it passed the 12× limit on one run and measured
12.08× on another. An assertion on total matched span length would catch the
overlap independently of machine load.

## Verification

- **675 tests passed**, including **105** in `tests/test_chinese_ingestion.py`.
  The math self-test (14 round trips) and 567-chunk cache audit also passed.
- Ran 20 classification cases on both snapshots using one-page `china-s`
  PDFs, plain extraction, `source_language: zh`, `target_language: fa`,
  `min_chars_per_page: 100`, and `max_chars: 2000`. Each case produced one
  identical cached chunk on both snapshots. Approval used temporary SQLite,
  the checked-in rules, math protection enabled, and LLM approval disabled.
  `preprocess()` used a fixed Persian response. The
  [reference filter](../preprocess_translations.yaml#L171-L175) requires at
  least three entries and six entries per 1,000 characters.
- Ran six generated PDFs through `PdfIngesterWorker`, `ApproverWorker`,
  `ExtractorWorker`, and `SyncerWorker` with the repository's
  [fake Batch provider](../tests/fakes.py#L225-L250). Repeated the bibliography
  with `pymupdf4llm`. On both snapshots, the submitted batch used the Chinese
  prompt, valid Simplified Chinese reached the cleaned CSV, and a Traditional
  Chinese sample restored both extracted TeX spans exactly with
  `math_parse_status=parsed`, `math_span_count=2`, `math_match_status=matched`.
- Ruff and mypy diagnostics matched `442510c` after stripping line numbers:
  one Ruff diagnostic and 45 mypy diagnostics for the changed Python files.
- Offline checks used Python 3.13.1 and PyMuPDF / pymupdf4llm 1.28.0. The real
  instance corpus was unavailable here; no live translation quality or corpus
  failure rate was measured.
