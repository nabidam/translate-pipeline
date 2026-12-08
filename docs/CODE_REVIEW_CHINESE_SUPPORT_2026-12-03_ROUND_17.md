# Code review: Chinese (zh→fa) pipeline support — round 17

**Disposition: NOT PASS for an unattended Chinese academic corpus run.** Fresh
ingestion passes all six exact [Round 16](CODE_REVIEW_CHINESE_SUPPORT_2026-12-03_ROUND_16.md)
reproductions. The broader review still found partially untranslated results and
altered scientific units in the clean CSV. It also confirmed Japanese and
bibliography leakage, plus two regressions that discard usable Chinese pairs.

Reviewed `feat/chinese-support` at `442510c` plus its working-tree changes.
“Round 16” below means the previous reviewed tree: `442510c` with the three
blobs recorded in the Round 16 report. “Round 17” means this snapshot:

| Modified file | Round 17 blob | Modified file | Round 17 blob |
|---|---|---|---|
| `preprocess_translations.py` | `3f092ea` | `preprocess_translations.yaml` | `f3de2de` |
| `pdf_ingester.py` | `dc5775a` | `chunk_cache.py` | `6265db5` |
| `source_gate.py` | `e5c729c` | `worker_approver.py` | `35c383c` |
| `regate_approved_chunks.py` | `173ba66` | `reapprove_rejected_chunks.py` | `4da48ae` |
| `tests/test_chinese_ingestion.py` | `27cbd7b` | `tests/test_source_math_gate.py` | `66ef28f` |
| `README.md` | `69cd332` | | |

| Severity | Confirmed finding | Affected snapshot |
|---|---|---|
| High | [Measurements break up untranslated Han prose](#1-measurements-break-up-untranslated-han-prose) | Both |
| High | [CSV normalization alters protected TeX](#2-csv-normalization-alters-protected-tex) | Both |
| Medium | [Japanese abstracts still enter the Chinese dataset](#3-japanese-abstracts-still-enter-the-chinese-dataset) | Both |
| Medium | [Preserved Chinese URLs and short names trigger target rejection](#4-preserved-chinese-urls-and-short-names-trigger-target-rejection) | Round 17 |
| Medium | [Bibliographies spanning pages still pass approval](#5-bibliographies-spanning-pages-still-pass-approval) | Both |
| Medium | [Markdown rejects appendix prose after the final reference](#6-markdown-rejects-appendix-prose-after-the-final-reference) | Round 17 |
| Low | [Older bibliography caches bypass the new section check](#7-older-bibliography-caches-bypass-the-new-section-check) | Upgrade to Round 17 |

## 1. Measurements break up untranslated Han prose

The [target span pattern](../preprocess_translations.py#L39-L46) bridges spaces
and certain punctuation. Digits, units, and symbols start new spans. The
[length check](../preprocess_translations.py#L1062-L1075) tests each span
individually against the 12-Han limit. The
[copy score](../preprocess_translations.py#L1256-L1264) still measures only
tokens carrying Latin or Cyrillic, and the [configured maximum](../preprocess_translations.yaml#L228-L239)
is `1.00`.

**Reproduction:** Concatenate these lines into one `china-s` PDF paragraph. In
the Batch reply, translate the first sentence as
`این پژوهش رفتار خستگی سه گروه از مواد مرکب را در محیطی با شرایط ثابت مقایسه می‌کند.`
and append the extracted source after the first `。` unchanged.

```text
本研究比较三组复合材料在恒定环境下的疲劳性能。
试验温度为25 °C，相对湿度为45%。每组试样重复测试5次，初始载荷为10 N。
载荷逐步增至20 N，加载速度为2 mm/min。最大位移为4 mm，卸载后残余应变为0.3%。
```

**Confirmed on both snapshots:** The 112-character source chunk was approved
and submitted. The target copied **48 of 70 source Han characters**. The longest
Han span contained eight characters. The target had 43.05% Persian-script
characters and a copy score of 0.286. Sync stored `DONE`; incremental and
standalone cleaning both kept the row. A complete Persian translation of the
same input passed too.

**Suggested fix:** Measure aggregate copied Han prose or join evidence across
measurements before applying the limit. Exclude exact preserved identifiers and
TeX, and cover mixed-script cases like finding 4.

## 2. CSV normalization alters protected TeX

The [cleaner](../preprocess_translations.py#L495-L507) normalizes both fields
before collecting equation metadata. [NFKC normalization](../preprocess_translations.py#L307-L326)
therefore rewrites text inside protected spans. The
[exact-match policy](../preprocess_translations.py#L1231-L1251) then compares
the rewritten spans. The [documented contract](../README.md#L261-L265) says to
“restore the original bytes before writing the final training pair.”

**Reproduction:** Append this line to the Chinese prose from Round 16 finding 1.
Use PyMuPDF `TextWriter` with `Font("cjk")` for the line so the PDF text layer
retains `³`. Return a Persian translation with the supplied math placeholder.

```text
观测量记为 \(V_i = V_{i-1} + \Delta V_i\;\text{汇总第一个采样周期的观测体积（cm³）}\)。
```

**Confirmed on both snapshots:** The restored DB target and raw CSV kept
`（cm³）` intact. Both clean CSV fields changed it to `(cm3)`, flattening the
cubic unit. The row still reports `math_parse_status=parsed`,
`math_span_count=1`, and `math_match_status=matched`. A Traditional Chinese
control with two ASCII TeX spans preserved both spans from extraction through
the clean CSV.

**Suggested fix:** Compare and retain parser-validated spans from the raw
fields. Normalize the surrounding prose and assert byte equality from the
extracted source through the clean CSV.

## 3. Japanese abstracts still enter the Chinese dataset

Both gates use the [same kana test](../preprocess_translations.py#L1007-L1057):
reject at 10 kana **and** 25% of Han plus kana. A lower share leaves even a
confident Japanese verdict eligible because the
[allowlist includes Japanese](../preprocess_translations.py#L991-L998). The
instance is [documented as Chinese-only](PROD_INSTANCES.md#L555-L561).

**Reproduction A — standalone abstract:** Substitute the following Japanese
page into the three-page Chinese/Japanese/English PDF from Round 16 finding 2.

```text
本研究では、東日本大震災後の地域経済復興過程を検証した。被災四県の雇用統計、住宅再建実績及び公共施設整備計画を比較し、産業構造の差異と人口移動の関連性を分析した。実証結果は復興政策の地域別評価に活用できる。
```

**Confirmed on both snapshots:** The document had 9.91% kana; the separate
Japanese chunk had 22 kana and a 22.68% kana share. Lingua returned `JAPANESE`
with confidence `1.000`. The chunk was approved, sent under the Chinese prompt,
and kept with a fake Persian reply. The English page was rejected.

**Reproduction B — same-page abstracts:** Put `摘要` plus Chinese prose and
`要旨` plus the original Round 16 Japanese abstract in separate text blocks on
one page. On this PDF, [plain extraction](../extractors.py#L53-L56) retains line
breaks but emits no blank line between those blocks. The [plain splitter](../translate_text.py#L85-L97)
made one 220-character chunk with 10.89% kana; the whole chunk reached the clean
CSV on both snapshots. On Round 17, selecting `pymupdf4llm` for the same PDF
separated the Japanese abstract and rejected its prose. A Chinese paragraph
containing `「地域社会への影響が見られる。」` still passed even though Lingua
also classified that control as Japanese.

**Suggested fix:** Preserve layout or language boundaries before chunking
abstracts. Distinguish a Japanese section from a bounded quotation using those
boundaries and language evidence; test both before tightening the thresholds.

## 4. Preserved Chinese URLs and short names trigger target rejection

The new [residual-Han check](../preprocess_translations.py#L1062-L1075) exempts
exact source TeX and scans the rest of the Persian target as prose. The
[translation prompt](../translate_batch.py#L102-L110) requires URL preservation.

**Reproduction:** Ingest this `china-s` PDF paragraph. Return a Persian
translation with the URL unchanged.

```text
试验数据及分析代码可从国家能源局的公开资料库取得。读者可访问 https://data.example.org/国家能源局区域可再生能源电力消纳监测平台 下载完整的记录。本研究比较不同运行条件下的能耗，并据此提出改进措施。
```

**Confirmed regression:** Both snapshots approved the source and stored the
reply as `DONE`. Round 16 kept the row; Round 17 rejected it in incremental and
standalone cleaning as `residual_han_in_target` because the path contains 20
Han characters. An otherwise identical pair using `/energy-monitoring` passed.

A second PDF retained the original institution names in a Persian parenthesis:
`(北京大学、清华大学、中国科学院)`. The three names contain four, four, and five
Han characters. The span pattern joins them across `、` and rejects the row at
13. Round 16 kept the list, and Round 17 kept the same names when individually
quoted as `«北京大学»، «清华大学»، «中国科学院»`.

**Suggested fix:** Exempt bounded links identical to a source link. Treat
delimited lists of verified short names as separate items. Keep checks on the
remaining prose so the exemptions do not admit the copied tail in finding 1.

## 5. Bibliographies spanning pages still pass approval

Reference isolation is called only on the
[Markdown path](../pdf_ingester.py#L670-L687). Plain extraction joins pages with
blank lines, and the splitter makes a chunk boundary there. The Markdown
[run detector](../preprocess_translations.py#L721-L769) also ends a run when
anything other than whitespace occurs between verified references. Each
resulting fragment can miss the [three-entry floor](../preprocess_translations.yaml#L173-L177).

**Reproduction:** On page 1, place 130+ characters of Chinese prose above
`参考文献` and entries `[1]` and `[2]` of
[`ZH_ASCII_BIBLIOGRAPHY`](../tests/test_chinese_ingestion.py#L947-L951). Put
entry `[3]` on page 2. For the running-header variant, place
`工程力学与材料性能研究` above `[3]` as a separate page-header text block.
Full extracted text counts three references in every case.

| Round 17 extraction | Entries per cached chunk | Outcome after fake Batch |
|---|---|---|
| `plain`, no header | 2, 1 | Both chunks (all three entries) in clean CSV |
| `pymupdf4llm`, no header | 0, 3 | Only the prose chunk in clean CSV |
| `pymupdf4llm`, running header | 0 (heading), 2, 1 | Heading rejected; both reference-bearing chunks in clean CSV |

Round 16 kept both reference-bearing chunks in all three runs. The documented
primary backend is [`plain`](PROD_INSTANCES.md#L514-L519). The Markdown checks
selected the backend directly to exercise the same packing path used when
fallback wins.

**Suggested fix:** Preserve reference-section context before splitting either
backend, and continue a verified run across identified page furniture. Keep
body prose in its own chunk.

## 6. Markdown rejects appendix prose after the final reference

[`_reference_entry_spans()`](../preprocess_translations.py#L657-L697) treats all
nonblank lines until the next marker or blank line as continuation text. The
[Markdown section end](../preprocess_translations.py#L732-L747) inherits that
offset. Once three entries qualify, unrelated text at the end can go into the
rejected reference chunk too.

**Reproduction:** Render Chinese body prose, `参考文献`, and the same three
references on one page. Put `[3]` and the following two lines in one text box
with single line breaks. `pymupdf4llm` retains those single breaks.

```text
附录A 原始数据说明
本文根据公开资料补充了县级样本的测量记录。每组试验记录均包含采集地点和测量条件。
```

**Confirmed regression:** Round 16 approved the chunk containing `[3]` and the
appendix. Round 17 included the appendix in a 201-character reference chunk and
rejected it as `reference_like`; only the preceding body prose reached the clean
CSV. Rendering the appendix in its own Markdown block let it reach the clean
CSV while the references were rejected.

**Suggested fix:** End the span at a recognized section heading or the close
of the final citation field. Test a tight appendix heading alongside genuine
wrapped citations.

## 7. Older bibliography caches bypass the new section check

The new [cache reader](../source_gate.py#L175-L191) reconstructs sections only
from recorded `split_sections` ranges. The [ingester skips existing paths](../pdf_ingester.py#L409-L418)
and the [re-gate utility](../regate_approved_chunks.py#L44-L70) only sees the old
cached text if those ranges are absent.

**Confirmed on upgrade:** Ingest and approve the one-page Round 16 Markdown
bibliography on Round 16. Leave both chunks pending, then use the same SQLite
DB and cache with Round 17. Re-ingest returned zero and re-gate reported
`passes_current_gate: 2` with zero rejects. Both pending chunks were submitted
and reached the clean CSV. Fresh Round 17 ingestion of the same file rejects
the entire bibliography before submission.

**Suggested fix:** Document a targeted re-ingest for legacy Chinese Markdown
caches or provide a section-aware migration for affected pending documents.
This matters when reusing an existing test or corpus cache.

## Round 16 follow-up

| Exact Round 16 case | Round 17 result |
|---|---|
| Copied tail containing 71 of 94 source Han characters | Stored raw, rejected as `residual_han_in_target` by both cleaners. |
| Japanese abstract with 30.14% kana share | Rejected before submission and by standalone cleaning; the Chinese prose and the short Japanese quotation control still pass. |
| One-page, three-entry Markdown bibliography | Rejected before submission at `max_chars: 2000`. At `80`, both cached fragments were rejected using section metadata; neither fragment failed the reference filter on its own. |
| `Opt. Express` and `Eur. Phys. J. C` | Both count three and are rejected as `reference_like`; the `FEM.` and `May.` prose controls still count two and pass. |
| `（中文）。`, `（繁體中文）。`, `（中文，附英文摘要）。`, and `(In Chinese).` | All count three and are rejected as `reference_like`; the laboratory-note prose control still passes. |
| `www.bjnews.com.cn/detail/新闻.html.` | Counts three and is rejected as `reference_like`, matching the encoded path and the URL-plus-note controls in both orders. |

## Verification

- **696 tests passed**, including **126** Chinese ingestion tests. The math
  self-test passed 14 round trips. The read-only audit examined 567 cached
  chunks; none contained protected math. `git diff --check` passed.
- Ran 42 PDF/backend cases per snapshot using the real ingester, persisted
  SQLite approvals, Batch request construction, sync, and incremental CSV
  export. Used the checked-in filters, `source_language: zh`,
  `target_language: fa`, `min_chars_per_page: 100`, `max_chars: 2000` except
  the explicit split control, math protection on, and LLM approval off. The
  [fake Batch provider](../tests/fakes.py#L225-L264) supplied controlled replies;
  request prompts and the DB, raw CSV, and clean CSV outcomes were checked.
  Standalone cleaning was also checked against the same gate config with `zh`
  set explicitly. The upgrade probe used a separate throwaway database.
- Dry-ran both maintenance CLIs on the fresh split Markdown cache. Reapproval
  found zero eligible fragments at the default three-entry floor and two when
  the floor was raised to four. Re-gating flagged both fragments after seeding
  them as approved in the temporary DB.
- The [deterministic trailer scan](../tests/test_chinese_ingestion.py#L2042-L2058)
  exercised 128 field candidates with each URL form. Total matched spans were
  3,064 characters for 5,647 ASCII-path input characters and 3,960 for 6,543
  Han-path input characters. Both probes counted zero entries.
- Ruff passed for the modified Python files. Focused mypy
  (`--explicit-package-bases --follow-imports=silent`) reported 17 diagnostics
  versus 15 on Round 16: new missing annotations for `documents` in
  `chunk_cache.py` and `rejected_references` in `source_gate.py`.
  Runtime probes used Python 3.13.1, PyMuPDF / pymupdf4llm 1.28.0,
  and Lingua 2.2.0.
- `/mnt/c/paper/chinese/downloads` was unavailable in this workspace. The review
  did not measure live translation quality or the prevalence of these failures
  in the production corpus.
