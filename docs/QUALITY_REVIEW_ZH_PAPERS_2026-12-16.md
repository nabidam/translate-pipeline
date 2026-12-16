# Quality review — `zh_papers` cleaned translations (2026-12-16)

Read-only review of the Chinese-papers export that the `zh_papers_pipeline`
instance currently serves. Nothing here modifies the dataset, the database or
the pipeline; every number below comes from
[`scripts/audit_translation_quality.py`](../scripts/audit_translation_quality.py),
which only opens its input for reading.

The review answers three questions for each of the 13 reported defects: how
often it occurs, where it comes from, and why the existing ingestion gates let
it through. Fix design is a separate step.

## 1. What was audited

| Property | Value |
|---|---|
| File | `zh_papers_clean_translations.csv` (local copy of prod `preprocessed_translations.csv`) |
| Rows | 26,428 |
| Bytes | 135,083,507 |
| SHA-256 | `8a41255696e0bdecb2a0cf12e344421eeb57efdafe8d7450a4db08ca7e416f7d` |
| Columns | `id, en, fa, domain, math_parse_status, math_span_count, math_match_status` |
| `id` shape | `document_id:chunk_idx` — one PDF split into sequential chunks |
| `en` | source text: Chinese, with Japanese, Thai and English passages mixed in |
| `fa` | Persian translation |

Domain spread: Energy Engineering 9,981 · Interdisciplinary 8,957 · Aerospace
Engineering 6,317 · Computer Science 1,024 · Electrical Engineering 149.

The row count matches the export described in
[`reports/zh_papers_pipeline_FINAL_2026-12-14.md`](../reports/zh_papers_pipeline_FINAL_2026-12-14.md)
(28,781 ingested → 26,428 after cleaning), so this file is representative of
what the model actually trains on.

## 2. How it was measured

Two stages, one command:

```bash
.venv-local/bin/python scripts/audit_translation_quality.py \
  zh_papers_clean_translations.csv \
  --source-language zh \
  --out-dir scripts/out/quality_audit/zh_clean_det
```

**Stage 1 — deterministic detectors.** Thirteen detectors, one per issue id,
run over every row. Some of them use document-level context (`build_doc_contexts`
collects, per document, the lines that repeat across chunks and the tail of the
previous chunk), because a running header or a chunk-boundary cut is only
visible by comparing neighbours.

**Stage 2 — LLM judge (optional).** `--llm-mode candidates` sends every row that
stage 1 flagged to a judge model that reports any of the 13 issues with a field,
a confidence and a quoted evidence string; `--llm-mode all` judges every row;
`--llm-mode off` runs detectors only. Verdicts stream to
`quality_audit_llm.jsonl` and are reused, so an interrupted run resumes instead
of paying for the same rows twice. The verdict schema is enforced with
`response_format: json_schema` and unparseable answers are salvaged by
brace-matching rather than dropped.

Stage 1 and stage 2 are a **union, not a vote**: the judge can add an issue a
detector missed, and it can never delete a detector hit. That matters because
the judge under-reports on long rows — on the 300-row smoke run it confirmed the
`intra_word_linebreak` detector on 15 rows but silently skipped 7 rows whose
source is visibly hard-wrapped. Treat the judge as extra recall, and the
detectors as the floor.

Outputs, all under `--out-dir`:

- `quality_audit_rows.jsonl` — one record per audited row, with every hit, its
  metrics and clipped evidence
- `quality_audit_summary.json` — counts, rates, per-issue examples, hamza form
  histogram, repeated-line histogram
- `quality_audit_report.md` — the same as a table document
- `quality_audit_flagged.csv` — the input columns plus one 0/1 column per issue
  (only with `--write-flagged`), shaped so it can drive a later filter step

Full deterministic pass over 26,428 rows: **≈1 min (58 s)**, no network, no writes
outside `--out-dir`.

## 3. The 13 findings

Rows = distinct rows carrying the issue (not (row, field) pairs). "Source" and
"Target" are the columns where it shows up.

| # | Issue id | Rows | Rate | Source | Target |
|---|---|---|---|---|---|
| 1 | `ocr_corruption` | 848 | 3.2% | 712 | 345 |
| 2 | `truncated_sentence` | 13,750 | 52.0% | 11,477 | 7,664 |
| 3 | `intra_word_linebreak` | 20,559 | 77.8% | 19,798 | 10,522 |
| 4 | `running_header_footer` | 9,663 | 36.6% | 9,663 | — |
| 5 | `publication_metadata` | 5,608 | 21.2% | 5,607 | 4,133 |
| 6 | `author_info` | 1,370 | 5.2% | 1,370 | 162 |
| 7 | `reference_list` | 74 | 0.3% | 62 | 70 |
| 8 | `broken_table` | 1,717 | 6.5% | 1,054 | 1,642 |
| 9 | `figure_table_caption` | 3,471 | 13.1% | 2,548 | 3,330 |
| 10 | `too_short` | 1,761 | 6.7% | 750 | 1,009 (pair) |
| 11 | `too_long_multi_topic` | 4,118 | 15.6% | 4,118 (pair) | 4,118 (pair) |
| 12 | `wrong_source_language` | 561 | 2.1% | 561 | — |
| 13 | `persian_hamza_omission` | 14,142 | 53.5% | — | 14,142 |

Only **1,113 rows (4.2%)** are clean under all 13 detectors. The dataset is not
"mostly fine with a few bad rows": the defects are pervasive, and several are
consequences of a single decision each (whitespace handling, the Persian
character map, the chunker).

## 4. Findings in detail

### 4.1 `ocr_corruption` — 848 rows (3.2%)

What it looks like: U+FFFD replacement characters, leftover C1 controls,
private-use glyphs, and runs of punctuation that used to be a glyph.

```
1500:25  ัันวาคม 2564 วารสารวิิชาการภาษาและวััฒนธรรมจีีนนี้้Ě … อยู่่�ในฐานข้้อมููล TCI
1294:9   «==» | «!=») | )»)،
```

Most of the count is the Thai-journal slice: Thai stacks combining marks, the PDF
font has no usable ToUnicode map, and the extractor emits U+FFFD. A smaller
group is Chinese rows where a symbol font produced `.....` / `(!!!/!!!)` runs.

Root cause: extraction, upstream of translation. The pipeline's
`source_gate.glyph_explosion_ratio` catches *repeated* glyphs and
`preprocess_translations.CONTROL_RE` strips C0 only —
`re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]")` — so U+FFFD and the C1 block
(0x80–0x9F, e.g. `\x84`) survive cleaning, and 421 rows still carry U+FFFD.

Fix direction: reject rows above a U+FFFD/C1/private-use ratio, and stop trusting
the Thai journals until the extractor is fixed (`pdftotext -layout` vs the
current path, or OCR fallback).

### 4.2 `truncated_sentence` — 13,750 rows (52.0%)

What it looks like: a chunk starts mid-word or ends without a sentence boundary.

```
2:35  opens as a continuation of: … 群棋迷作家举办的文坛本因坊战的报道中见过梅崎春生…
2:36  … ends open: 杀”,第2 版(69)补订版(76)的【川端康成】作同样追记。现行的第3 版(1983,唯一的编
```

The detector separates the two halves: an opening that continues the previous
chunk is only reported when the previous chunk's tail is also open
(`prev_chunk_ends_open`), so a legitimate section start is not a finding.

Root cause: the chunker cuts on a token/length budget and does not look for a
sentence boundary, and nothing downstream verifies that a chunk begins and ends
where a sentence does. A chunk boundary in the middle of a sentence is a
*labelling* problem, not just cosmetic: the pair is trained as a standalone
translation unit.

Fix direction: cut at the last sentence terminator before the budget (with a
floor), and drop or merge chunks whose boundary cannot be repaired.

### 4.3 `intra_word_linebreak` — 20,559 rows (77.8%)

What it looks like: the PDF's hard-wrapped lines are preserved verbatim, so a
sentence is chopped every ~30 characters.

```
2:35  27/34 internal breaks fall mid-sentence
      … 立命館国際研究 35-4,March 2023
```

Root cause: `preprocess_translations.normalize_text` treats a line break as
structure. It strips each line, collapses inline spaces, caps blank lines, and
then rejoins with `"\n"` (`normalize_text`, whitespace block ~l.411-429). There is
no de-hyphenation and no paragraph reflow, so the wrap pattern of the PDF *is*
the wrap pattern of the dataset. This is also why single words break across
lines and why `running_header_footer` lines end up glued to prose.

Fix direction: join consecutive lines that do not end a sentence, keep the blank
line as the paragraph mark, and only then normalize. This one change reduces
counts for issues 3, 4 and partly 2, 12 at the same time.

### 4.4 `running_header_footer` — 9,663 rows (36.6%)

What it looks like: the journal's running head and the printed page number are
part of the text.

```
2:35  立命館国際研究 35-4,March 2023 | 174 ( 716 )
2:36  纪实文学的创新尝试 现代日本的世相折射(1)(夏) | ( 717 ) 175
```

Lines repeat across the chunks of one document — the audit counts that instead of
guessing from position, which is why it is reliable here. The top offenders in the
corpus:

| Repeated line | Rows |
|---|---|
| `Indexed in the Thai-Journal Citation Index (TCI 2)` | 1,311 |
| `Chinese Journal of Social Science and Management Vol. 8 No. 2, 2024` | 1,054 |
| `วารสารวิิชาการภาษาและวััฒนธรรมจีีน` | 805 |
| `代為載運,許分餘利,尚未買成,經兵船追` | 612 |
| `投稿网站:https:/ / cjam. xjtu. edu. cn 微信公众号:应用力学学报` | 586 |

Note two of those are not headers at all — they are *prose lines* that repeat
because the document itself repeats them (a Thai journal prints the same abstract
on every page). They are reported under this id because "line repeats across
chunks" is the observable, and removing them is the right action either way.

Root cause: no line-frequency pass per document. `boilerplate_filter` in
`preprocess_translations.yaml` requires markers like `abstract` / `references` to
*dominate* a chunk, and an English/Chinese journal masthead is not in its term
list. Page numbers are below `short_text_policy.max_en_words`, but
`reject_numeric_only` only fires when the chunk is *only* a number — a page
number glued to a prose line is invisible.

Fix direction: per document, drop lines that repeat in ≥N chunks (N≈3), and
strip a trailing page-footer pattern (`( 717 ) 175`, `― 54―`) before the
duplicate check.

### 4.5 `publication_metadata` — 5,608 rows (21.2%)

What it looks like: DOI, ISBN, ISSN, copyright, classification codes and
received/accepted dates, in the source and carried into the translation.

```
14:49  ISBN:9789284668502
2:36   … Copyright © 2024 by authors and Viser Technology Pte. Ltd.
```

Measured independently on the source column: DOI 1,863 rows, ISSN 518,
copyright/© 4,421, `第N卷`/`Vol` 5,208.

Root cause: `artifact_filter` caps URL/email/DOI *counts* (≤2 each) and
`boilerplate_filter` needs marker dominance, but an ISBN line or a
`© … Pte. Ltd.` line does not dominate a 2,000-character chunk, and ISBN/ISSN/
classification codes are not in the artifact list at all.

Fix direction: a metadata-line detector with line-level rejection (a line that
*is* a DOI/ISBN/ISSN/© statement is dropped; the chunk is rejected only when the
rest is thin).

### 4.6 `author_info` — 1,370 rows (5.2%)

What it looks like: author names with roles and institutions, emails, ORCIDs,
and Chinese/Japanese affiliation blocks.

```
14:34  hjwang@mail.ncku.edu.tw
3:11   陳慧玲(客員研究員/華中科技大学副教授)
1044:11 作者简介:徐国巍(1992.6—),男,民族:汉族,籍贯:
```

Root cause: `artifact_filter.reject_affiliation_like` matches a fixed keyword list
(`department`, `university`, `институт`, `université`, …) — all Latin or Cyrillic.
A Chinese affiliation (`…大学…`, `…研究所…`) or a Japanese one (`…大学`, `客員研究員`)
matches nothing, and `作者简介` (author bio) is a Chinese-only marker.

Fix direction: add CJK affiliation/bio markers (大学 / 學院 / 学院 / 研究所 /
作者简介 / 通讯作者) to the same dominance rule, and treat an `@`-bearing or
ORCID-bearing line as a metadata line.

### 4.7 `reference_list` — 74 rows (0.3%)

What it looks like: bibliography entries, usually `[1] Author (year). Title…`.

```
232:26  reference heading present | [1] 丁三青(1995).近代以来日本对我国东北邮政的侵夺.历史档案,(3),105-110.
```

This is the *smallest* finding, and the count is honest: `reference_filter` is
already enabled with `min_reference_entries: 3` and
`min_entry_density_per_1k: 6.0`, and it removes nearly all of them before export.
What survives is references split across a chunk boundary, so no single chunk
reaches three entries.

Fix direction: nothing urgent; after the reflow from 4.3 the entry density per
chunk rises and the existing filter catches more.

### 4.8 `broken_table` — 1,717 rows (6.5%)

What it looks like: table rows collapsed into one value per line, or cells glued
to each other.

```
3:7    10%。 | 30
3:3    1950~1979 | 19%
2:9    4 | 148 ( 690 )
```

Root cause: `artifact_filter.reject_table_like` looks for pipe/tab markup. A PDF
table has neither — `pdftotext` gives column-separated cells with spaces only, and
`normalize_text` then trims each cell to its own line. Nothing recognises "many
short numeric lines in a row" as a table.

Fix direction: a table-shape rule (≥5 mostly-numeric short lines, or ≥35% of lines
being numeric cells) rejecting the chunk; tables are not usable as translation
pairs in this dataset anyway.

### 4.9 `figure_table_caption` — 3,471 rows (13.1%)

What it looks like: a chunk or line that is only a caption.

```
3:3    جدول ۱. گونه‌های نویسه و تعداد کاربرد در عنوان‌های آثار ادبیات کودک…
13:47  图6 图7 图8
```

Root cause: no caption rule at all. `图/表` markers appear in 4,473 source rows
(16.9%) and `Figure/Table` in 720; a caption is long enough to pass
`short_text_policy` and has no metadata marker, so it is treated as prose.

Fix direction: line-level rejection when a line matches `^(图|圖|表|Fig|Table)\s*\d+`
and the chunk has no other prose, or when the caption is the only content.

### 4.10 `too_short` — 1,761 rows (6.7%)

What it looks like: a chunk that is a heading, a number, a unit, or a two-word
fragment.

```
12:52  source 9 words / 10 chars | 肆、海盜的身分與類別
13:2   source 2 words / 3 chars | target 2 words / 7 chars
```

Root cause: `length_filter.min_en_chars: 1`, `min_fa_chars: 1`, and
`short_text_policy.max_en_words: 3` with `require_min_alpha_ratio: 0.50` — a
Chinese heading is 8–10 *characters* in 1 word, so the word-based floor never
fires. CJK needs a character floor, not a word floor.

Fix direction: add a `min_source_chars` floor for CJK sources (≥20 chars), and
treat a chunk whose source is a numbered heading as structure, not content.

### 4.11 `too_long_multi_topic` — 4,118 rows (15.6%)

What it looks like: several sections of a paper in one chunk.

```
16:58  10 numbered section headings in one row
109:10 6 numbered section headings in one row
```

Root cause: `length_filter.max_en_chars: 8000` / `max_fa_cjk_chars: 16000` is a
character cap with no notion of topic. A chunk under 8,000 characters can still
contain four sections.

Fix direction: split at numbered section headings (`3.1`, `第2章`, `一、`) before
the length cap, so one chunk holds one section; then the existing caps rarely
fire.

### 4.12 `wrong_source_language` — 561 rows (2.1%)

What it looks like: the "Chinese" source is actually Japanese, Thai, Cyrillic, or
Latin-script text.

```
3:5    Japanese kana: 257 chars, kana share 0.21
27:4   Thai script: 156 chars
1:4    Cyrillic: 45 chars
```

Breakdown of the 561: Thai 483, Latin-script 42, kana 31, Cyrillic 1 (ids `1:4`,
`490:14`, `1507:5`).

Root cause: `foreign_language_filter.zh_min_kana_count: 10` and
`zh_min_kana_share: 0.20` only reject *Japanese* and only when kana is a fifth of
the text. Japanese academic prose is mostly kanji, so a 21%-kana row passes at the
boundary and a 15%-kana row is invisible. Thai, Hangul and Cyrillic have no rule
for a `zh` pipeline at all (`min_source_han_ratio: 0.30` is checked, but a Thai
chunk that quotes Chinese transliterations can clear it).

Fix direction: reject any `zh` chunk above a small floor of Thai/Hangul/Cyrillic
characters, and lower the kana rule to a count-only floor (kana ≥ 10 characters is
already strong evidence of Japanese, independent of share).

### 4.13 `persian_hamza_omission` — 14,142 rows (53.5%)

This one has a single, verifiable cause and is described in §5. **Fixed in code
since this review was first written** — see §5.5.

## 5. Issue 13 in depth: the hamza seat

The reported pairs, all confirmed present: `مسیله→مسئله`, `مسایل→مسائل`,
`مسیول→مسئول`, `مسیولیت→مسئولیت`, `تاثیر→تأثیر`, `تامین→تأمین`, `موثر→مؤثر`,
`مولفه→مؤلفه`.

### 5.1 The cause

`preprocess_translations.PERSIAN_CHAR_MAP`
([preprocess_translations.py:337](../preprocess_translations.py:337)) is applied by
`normalize_text` to **every field** (`normalize_persian_chars: true`, l.399-400):

```python
"ئ": "ی",
"ؤ": "و",
"إ": "ا",
"أ": "ا",
```

Four of the six Arabic letters that carry a hamza seat are folded onto a
seatless letter. This is a *lossy* normalization applied unconditionally, so no
hamza seat can survive the cleaning step, no matter what the model produces:

```python
>>> normalize_text("مسئله مسائل مسئول مسئولیت تأثیر تأمین مؤثر مؤلفه مؤسسه مأمور رئیس قرآن", cfg)
'مسیله مسایل مسیول مسیولیت تاثیر تامین موثر مولفه موسسه مامور رییس قرآن'
```

### 5.2 The corpus proves it

| Check | Result |
|---|---|
| Rows containing `ئ` | **0** of 26,428 |
| Rows containing `ؤ` | **0** |
| Rows containing `إ` | **0** |
| Rows containing `أ` | 2 (3 characters total — inside quoted foreign-script text) |
| Rows with `مسئله` / `مسائل` / `مسئول` / `مسئولیت` / `تأمین` / `مؤثر` / `مؤلفه` | 0 each |
| Rows with `تأثیر` | 2 (both inside quoted passages) |

The wrong forms, by contrast, are everywhere. Rows per stem (a stem covers its
inflections: `مسیولیت‌ها`, `تاثیرگذار`, `مسایلی`):

| Wrong stem | Rows | Occurrences |
|---|---|---|
| `تاثیر` → `تأثیر` | 6,651 | 13,889 |
| `موثر` → `مؤثر` | 6,433 | 13,817 |
| `مسایل` → `مسائل` | 2,912 | 4,828 |
| `مسیله` → `مسئله` | 2,792 | 4,893 |
| `تامین` → `تأمین` | 2,462 | 5,550 |
| `مسیولیت` → `مسئولیت` | 2,298 | 4,069 |
| `مسیول` → `مسئول` | 913 | 1,347 |
| `موسسه` → `مؤسسه` (optional) | 814 | 1,293 |
| `جزیی` → `جزئی` (optional) | 1,106 | 1,520 |
| `مولفه` → `مؤلفه` | 348 | 750 |

A zero-count for `ئ` across 135 MB of Persian is not a style preference; it is the
character map.

### 5.3 Why it was invisible to the gates

`language_validation.min_fa_arabic_ratio: 0.25` only asks whether the target looks
Persian. A Persian text written with seatless hamza is still 100% Persian by every
script and language check the pipeline has. There is nothing in
`source_gate.py`, `preprocess_translations.py` or the approver that inspects
orthography.

### 5.4 The fix

Two parts, because the bug both keeps producing damage and has already produced
it.

**Stop the fold.** The four hamza-carrier entries are gone from
`PERSIAN_CHAR_MAP`; `normalize_text` now keeps whatever seat the text carries.
The Arabic-vs-Persian letter folds stay (`ي→ی`, `ى→ی`, `ك→ک`, `ة→ه`, `ٱ→ا`), and
so does the Arabic-Indic digit mapping.

Stored content hashes are unaffected: `normalize_for_hash` shares the map, but
every hash the pipeline persists (`Chunk.source_hash`, the catalog `src_key`) is
computed over the **source** column, and no instance has a Persian source
(`ru`, `zh`, `fr`, `en` → `fa` only). The pinned-hash guard in
`tests/test_catalog_identity.py` is untouched and still passes.

**Repair what was already folded.** The fold is many-to-one — `ئ` and `ى` both
became `ی`, `ؤ` became `و`, `أ` and `إ` both became `ا` — so no character map can
reverse it. The repair is a word list, applied on word prefixes so inflections
follow their stem, with a left boundary that excludes Persian letters *and* the
ZWNJ:

| Table | Content | Rows it would repair |
|---|---|---|
| `PERSIAN_HAMZA_REPAIRS` | the eight reported pairs | 13,355 (50.5%) |
| `+ PERSIAN_HAMZA_REPAIRS_OPTIONAL` | plus `موسسه`, `رییس`, `جزیی`, `مامور`, `مولف`, `مومن` | 14,142 (53.5%) |

The optional group is separate on purpose: those seatless spellings are also
accepted in Persian, so rewriting them is a judgement call rather than a repair.
They are reported, not applied.

The matcher lives in `preprocess_translations.find_persian_hamza_omissions` and
is shared by the repair tool and the quality audit, so the two can never disagree
about what counts as damaged. Both use it with the optional group included, which
is why the audit reports 14,142 rows.

`scripts/repair_persian_hamza.py` is the **planner**: it reads an export, computes
the repaired text, and writes `repair_report.md` + `repair_plan.json` (per-row
edit list). It never rewrites the input — the CSV is opened read-only and its
SHA-256 is recomputed and compared at the end of the pass. There is no `--apply`
flag yet; applying the plan is a separate, reviewed step.

### 5.5 Dry-run result on the damaged export

```bash
.venv-local/bin/python scripts/repair_persian_hamza.py zh_papers_clean_translations.csv
```

- rows in file: 26,428; rows that would change: **13,355** (50.5%)
- word replacements: **49,143**
- field split: `fa` only; `en` untouched
- input SHA-256 before and after: identical (`8a4125…16f7d`)

With `--include-optional`: 14,142 rows and 53,094 replacements. Not applied
yet — 50% of the corpus changing in one pass is a decision, not a bug fix.

## 6. Gate coverage gaps

Where each defect should have been stopped, and why it was not.

| # | Issue | Owning gate today | Why it passed |
|---|---|---|---|
| 1 | `ocr_corruption` | `source_gate.glyph_explosion_ratio` | only repeated glyphs; U+FFFD / C1 / private-use unchecked |
| 2 | `truncated_sentence` | — | no completeness check exists |
| 3 | `intra_word_linebreak` | `preprocess.normalize_text` | preserves line breaks by design |
| 4 | `running_header_footer` | `boilerplate_filter` | marker list is en/ru/fr-centric; page numbers only when alone |
| 5 | `publication_metadata` | `artifact_filter` (counts), `boilerplate_filter` (dominance) | ISBN/ISSN/classification missing; a metadata *line* never dominates |
| 6 | `author_info` | `artifact_filter.reject_affiliation_like` | keyword list has no CJK entries |
| 7 | `reference_list` | `reference_filter` ✅ | works; only boundary-split fragments survive |
| 8 | `broken_table` | `artifact_filter.reject_table_like` | requires pipe/tab markup, which PDF tables lack |
| 9 | `figure_table_caption` | — | no caption rule |
| 10 | `too_short` | `length_filter` (chars=1), `short_text_policy` (words) | word floors do not work for CJK |
| 11 | `too_long_multi_topic` | `length_filter` (char cap) | a cap cannot see topics |
| 12 | `wrong_source_language` | `foreign_language_filter` | kana-only rule with a 20% share floor; no Thai/Hangul/Cyrillic rule for `zh` |
| 13 | `persian_hamza_omission` | `language_validation` | orthography is never inspected |

Per [CONVENTIONS.md](../CONVENTIONS.md), pre-translation rejection rules belong to
`source_gate` / the approver, while post-processing belongs to
`preprocess_translations`. Issues 2, 3, 11 are chunking/preprocessing concerns;
1, 4, 12 are source-rejection concerns; 5, 6, 8, 9, 10 are line-level cleaning;
7 already works; 13 is a normalization bug.

## 7. Re-running and reusing the audit

Deterministic only (fast, no network):

```bash
.venv-local/bin/python scripts/audit_translation_quality.py \
  zh_papers_clean_translations.csv --source-language zh \
  --out-dir scripts/out/quality_audit/zh_clean
```

With the judge, on the rows the detectors flagged (`--llm-mode` defaults to `off`,
so the judge is always opt-in):

```bash
.venv-local/bin/python scripts/audit_translation_quality.py \
  zh_papers_clean_translations.csv --source-language zh \
  --llm-mode candidates \
  --llm-config local_deepseek --model /models/deep \
  --workers 8 --thinking off \
  --out-dir scripts/out/quality_audit/zh_clean_llm
```

Notes on the judge:

- `local_deepseek` in `config.yaml` points at `http://127.0.0.1:40004/v1`; the
  prod vLLM serves the model as `/models/deep`.
- `--thinking off` sends `chat_template_kwargs.enable_thinking=false`. Without it
  a hybrid reasoning model can spend the whole completion cap on hidden
  reasoning and return empty content (`finish_reason=length`); `--judge-max-tokens`
  raises the cap instead.
- Verdicts resume from `quality_audit_llm.jsonl`; delete that file to re-judge.
- `--llm-mode all` judges clean rows as well, which is the mode to use when the
  detectors are suspected of missing a class of defect.
- `--sample N`, `--limit N` and `--ids-file FILE` narrow the run for a quick look.

The flagged CSV is intentionally shaped for the next step: one row per input row,
one `0`/`1` column per issue id, so a filter can be written as
`drop rows where publication_metadata or broken_table or too_short` once each
issue's precision has been calibrated on a judged sample.

Useful one-liners over the output:

```bash
# how many rows carry each issue
jq -r '.issues | to_entries[] | "\(.value.rows)\t\(.key)"' \
  scripts/out/quality_audit/zh_clean/quality_audit_summary.json | sort -rn

# every distinct wrong→right hamza form the audit saw
jq -r '.hamza_top_forms[] | @tsv' \
  scripts/out/quality_audit/zh_clean/quality_audit_summary.json
```

## 8. Limits

- The detectors are heuristics. They are calibrated on this corpus (500-row
  sample, then eyeballing the smallest and largest per-issue counts), but
  `truncated_sentence` at 52% and `intra_word_linebreak` at 78% are measuring
  "chunk boundaries and line wraps are wrong", which is a real property of the
  export; they are not claims that 52% of rows are unusable.
- Counts are row-level and issues overlap heavily: a single bad row can carry
  corruption, a header, a caption and a hamza slip. The 4.2% clean figure is
  therefore the fraction of rows with *no* detector hit, not an estimate of
  training value.
- The LLM judge was smoke-tested on 300 rows (25 judged); on those it confirmed
  62 detector hits and added 18 issues the detectors had not raised. It is not a
  ground-truth oracle and was not run over the full corpus in this review.
- Issue 7 is reported at 74 rows and that is accurate; the existing
  `reference_filter` does its job.
- The report measures the *cleaned* export. The 2,353 rows the cleaning step
  already removed were not re-examined here.

## 9. Status and next step

Fixed so far:

1. `PERSIAN_CHAR_MAP` (§5) — the four hamza folds are gone, the repair table and
   the dry-run planner exist, and the audit's 14,142-row count is unchanged
   because the export itself has not been rewritten. Applying the repair is the
   pending decision.

Still to fix, in this order:

2. Paragraph reflow in `normalize_text` (§4.3) — join hard-wrapped lines, which
   also drops most of §4.2 and §4.4.
3. The gate additions tracked in §6, one issue at a time.
