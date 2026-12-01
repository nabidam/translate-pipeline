# Code review: Chinese (zh→fa) pipeline support

Review date: 2026-12-01. Reviewed `feat/chinese-support` at `6b465f3` against
`main` at `0bbef4b`. All four findings were reproduced locally. Reproductions
used synthetic inputs and, for the PDF admission check, a temporary SQLite
database. No live provider or production database was used.

All four findings were accepted and fixed in `a66606c`; see
[Resolution](#resolution-fixed-in-a66606c) for the changes and the re-run
verification. The sections below preserve the review as submitted.

| Finding | Priority | Suggested fix | Status |
|---|---|---|---|
| [1. Russian Markdown packing changes](#1-russian-markdown-packing-changes) | High | Inject the pipeline language into the Markdown packing gate only for Chinese. | Fixed |
| [2. Chinese splitting removes existing whitespace](#2-chinese-splitting-removes-existing-whitespace) | Medium | Pack contiguous slices of the original paragraph, including separators. | Fixed |
| [3. Chinese bibliographies pass the source gate](#3-chinese-bibliographies-pass-the-source-gate) | Medium | Match standalone Chinese headings directly and recognize unspaced entries at line starts. | Fixed |
| [4. Short Japanese PDFs can bypass quarantine](#4-short-japanese-pdfs-can-bypass-quarantine) | Low | Apply the Chinese document language check to PDFs admitted below 100 characters. | Fixed |

## 1. Russian Markdown packing changes

**Location:** [`pdf_ingester.py:288–295`](../pdf_ingester.py#L288-L295),
`PdfIngesterWorker._build_block_gate`.

**Confirmed:** The new `source_language` override also changes the gate used
to pack existing English and Russian sources. That breaks the compatibility
claim in the [Chinese ingestion docs](../README.md#L165-L168).
New ingests and re-ingests through a Markdown backend can get different chunk
indices, hashes, and approved text. The
[Russian books instance](PROD_INSTANCES.md#L146-L156)
uses Markdown extraction by default.

**Reproduction:** With the checked-in config and `translate.source_language: ru`,
pass the worker's block gate to `split_markdown_into_chunks(..., 4000)` on this
two-block input:

```text
При увеличении давления в камере происходит изменение фазового состава вещества. Результаты подтверждают теоретическую модель процесса.

The results of the experiment show that the material expands as the temperature increases.
```

On `main`, both blocks pass the packing gate and form one chunk that passes
the Russian approval gate. On the reviewed branch, the packing gate isolates
the English block. It is emitted separately and fails approval with
`low_english_latin_signal`.

**Suggested fix:** Resolve the ingester's source language once, before building
the block gate. Inject it into the loaded gate config only for supported Chinese
aliases (`zh`, `chinese`, `zho`, `cmn`, `中文`). Leave the gate config as loaded for
English and Russian Markdown packing. Keep the approver's existing per-instance
language handling.

**Regression test:** Use the real ingester gate with the checked-in gate YAML.
Assert the Russian fixture produces exactly the combined chunk above. In the
same pipeline path, assert two valid Han prose blocks pack together for `zh`.

## 2. Chinese splitting removes existing whitespace

**Location:** [`translate_text.py:219–223`](../translate_text.py#L219-L223)
and [`translate_text.py:244–269`](../translate_text.py#L244-L269), `_split_paragraph`.

**Confirmed:** The `zh` path strips whitespace from individual PySBD segments
and then packs them with `sep = ""`. Existing spaces and line breaks are lost
before chunks are cached or sent for translation.

**Reproduction:**

```python
from translate_text import split_into_chunks

source = (
    "本文采用标准测量方法。\n"
    "ASTM E8 describes the test. Apply ISO 6892 next."
    "最后比较两种方法的测量数据。"
)
chunks = split_into_chunks(source, 70)
assert "".join(chunks) == source  # Fails at 6b465f3.
```

The first output chunk contains `方法。ASTM` and `test.Apply` where the input
had a newline and a space.

**Suggested fix:** In the Chinese path, use sentence boundaries to slice the
original paragraph contiguously. Retain whitespace before, between, and after
the segments, and count it toward `max_chars`. For the same-length sanitized
PySBD fallback, derive offsets from the shadow string and slice the original.
Use raw offsets for the regex fallback too, and hard-slice spans that still
exceed the limit. Keep the English and Russian packing rules intact.

**Regression test:** The assertion above passes, each chunk is at most 70
characters, and the existing unspaced-Chinese fixture still round-trips exactly.

## 3. Chinese bibliographies pass the source gate

**Location:** [`preprocess_translations.py:48–56`](../preprocess_translations.py#L48-L56)
and [`preprocess_translations.py:422–433`](../preprocess_translations.py#L422-L433).

**Confirmed:** Under the checked-in gate config with `source_language: zh`,
`source_gate_reason` returns `None` for both a bare `参考文献` and the following
three-entry bibliography:

```text
[1]张伟. 电磁理论研究[J]. 物理学报, 2023, 72(10): 1-10.
[2]李明. 材料结构分析[J]. 科学通报, 2022, 67(5): 2-12.
[3]王芳. 城市发展模式[J]. 地理研究, 2021, 40(8): 3-13.
```

The heading matches the regex but counts as four words against a configured
limit of three. The entry regex requires whitespace after `]`, so the list
scores zero entries. Both forms can reach paid translation; postprocessing
shares the same ineffective reference check.

**Suggested fix:** Match standalone Chinese headings (`参考文献`, `引用文献`,
`参考资料`) independently of the word limit. Give Chinese numbered entries a
line-start pattern with optional horizontal whitespace after `]`. Keep the
existing Latin/Cyrillic patterns and bibliography density thresholds.

**Regression test:** Both inputs above yield `reference_like` through the source
gate and the shared `reject_references` rule. Chinese prose with several inline
`[n]` citations, or a sentence beginning with `参考文献`, remains eligible.

## 4. Short Japanese PDFs can bypass quarantine

**Location:** [`preprocess_translations.py:465–488`](../preprocess_translations.py#L465-L488),
`source_document_language_reason`.

**Confirmed:** With `source.min_chars_per_page: 50`, write the 62-character
[`JA_PROSE`](../tests/test_chinese_ingestion.py#L32-L35) fixture to a one-page
PDF with PyMuPDF's `japan` font. Run `PdfIngesterWorker` and `ApproverWorker`
with `source_language: zh`, using the SQLite and inline-executor helpers in
[`tests/test_ingest_extraction_fallback.py`](../tests/test_ingest_extraction_fallback.py).
The document becomes `ACTIVE` and its single `PENDING` chunk is approved.

The shared helper returns before measuring kana for text under 100 characters.
This matters when the text-layer minimum is below 100: the Chinese chunk gate
allows Japanese classification by design, leaving no later document-level veto.

**Suggested fix:** Keep the 100-character guard on the Russian path. Apply the
configured Han and kana thresholds to Chinese documents that pass the ingester's
minimum-text check, including short PDFs. Use `source.max_doc_kana_share` as the
kana threshold; the chunk-level `max_source_kana_share` key in the shared YAML
has no reader and should be removed to avoid implying a second check.

**Regression test:** With the same fixture and configuration, the document is
`QUARANTINED` with `kana_share` in its reason and has no chunks. A short Chinese
PDF above the configured text minimum still ingests. A Chinese document below
the document kana threshold can still contain a Japanese quotation.

## Verification

- Full offline suite: **588 passed** on `6b465f3`.
- Math protection self-test, 567-chunk read-only audit, and `git diff --check`
  all passed.
- Ruff reported six baseline diagnostics and one new unused `pytest` import
  at [`tests/test_chinese_ingestion.py:16`](../tests/test_chinese_ingestion.py#L16).
  Remove the import if the added regression tests do not use it. Mypy reported
  44 diagnostics on both branches.
- After fixing the findings, run the focused regressions and the full pytest
  suite. Recheck the Russian packing fixture against `0bbef4b`.

## Resolution (fixed in `a66606c`)

### 1. Russian Markdown packing changes — fixed

`PdfIngesterWorker._build_block_gate` now injects `source_language` into the
ingest-time gate config only for Chinese aliases (`zh`, `chinese`, `zho`, `cmn`,
`中文`). English and Russian get the gate config exactly as loaded, matching
`main`'s packing decisions.

Regression test `test_markdown_packing_gate_language_is_chinese_only` builds the
real ingester gate from the checked-in YAML and asserts the Russian fixture of
this report produces the single combined chunk verbatim, while two Han prose
blocks pack into one chunk for `zh`. Cross-checked against `main` (`0bbef4b`)
with the same fixture: one chunk, identical text.

### 2. Chinese splitting removes existing whitespace — fixed

`translate_text._split_paragraph` routes Han-dominant paragraphs to a new
`_split_paragraph_zh`, which takes PySBD `zh` **char spans** and emits contiguous
slices of the original paragraph (no strip-and-rejoin). Whitespace between
sentences stays with the following chunk, trailing whitespace stays on the last
chunk, and an oversized sentence is still hard-sliced at `max_chars`. English
and Russian keep the original packing path, including its regex fallback pattern.

Regression tests: the reproduction (`"".join(chunks) == source`, every chunk
≤ 70, newline preserved), the existing unspaced-Chinese round-trip, and a
hard-slice case (`join` exact, every chunk ≤ limit).

### 3. Chinese bibliographies pass the source gate — fixed

- `REFERENCE_HEADING_ZH_RE` matches a standalone `参考文献` / `引用文献` /
  `参考资料` line (optional full/half-width colon) and `reject_references`
  returns `reference_like` for it independently of `heading_only_max_words`.
  The shared check covers both the source gate and postprocessing.
- `REFERENCE_ENTRY_RE` gained a line-start branch for Chinese numbered entries
  with optional horizontal whitespace after `]` (`[1]张伟…`). Latin/Cyrillic
  patterns and the density thresholds are unchanged.

Regression tests cover the bare heading, the three-entry bibliography (both the
source gate and `reject_references`), and two false-positive guards: prose with
inline `[n]` citations and a sentence that starts with `参考文献` stay eligible.

### 4. Short Japanese PDFs can bypass quarantine — fixed

The 100-character guard moved inside the Russian branch of
`source_document_language_reason`. Chinese applies its Han/kana thresholds at
any length that passed the ingester's `min_chars_per_page` check, so a short
Japanese PDF has no later document-level veto to slip past. The unused
`language_validation.max_source_kana_share` key was removed from
`preprocess_translations.yaml`; the document-level `source.max_doc_kana_share`
is the only kana threshold.

Regression tests write one-page PDFs with PyMuPDF's `japan` / `china-s` fonts and
run the real `PdfIngesterWorker` against SQLite: the 62-character Japanese
fixture is `QUARANTINED` with `kana_share` in the reason and zero chunks, while
the short Chinese fixture still ingests `ACTIVE`. Unit tests also pin the
Russian guard and the "Chinese document with a small Japanese quotation" case.

### Re-run verification

- Focused suite: `tests/test_chinese_ingestion.py` **29 passed** (18 before,
  11 regressions added).
- Full offline suite: **599 passed** (`588` before).
- en/ru differential probe re-run (`main` `0bbef4b` vs the fixed branch, 373
  ru/en paragraphs and whole documents): **zero differences** in word counts,
  script checks, gate reasons, chunk counts and chunk hashes; the shared
  document-language helper still reproduces the old Russian decision (0
  mismatches); the full postprocess chain over 4000 en→fa rows accepts the same
  3982 rows with a byte-identical output CSV (`cbb063e0…`).
- `ruff`: only the pre-existing `F401` (`defaultdict` in
  `preprocess_translations.py`) remains; the new unused `pytest` import is gone.
- On the production host (Python 3.14.5 venv, deployed `11e6e73`): the zh module
  is **29 passed**; the full suite is 589 passed, 8 skipped, 2 failed. Both
  failures reproduce identically on the pre-fix commit `6b465f3` in the same
  environment — `test_concurrent_deployments_...` expects `/tmp/opencode` to
  exist, and the syncer legacy-math fan-out test validates differently in that
  environment — so neither is caused by these fixes. Local full suite: 599
  passed.
