# Quality review — `zh_papers` cleaned translations (2026-12-16)

Review of the Chinese-papers export that the `zh_papers_pipeline` instance
serves. Every measured number below comes from
[`scripts/audit_translation_quality.py`](../scripts/audit_translation_quality.py),
which only opens its input for reading.

The review answers three questions for each of the 13 reported defects: how
often it occurs, where it comes from, and why the existing ingestion gates let
it through. Eight of them have since been fixed and the export regenerated; those
sections say so inline and record the swap (§5.6, §8.4, §9.6, §10.5, §11.5).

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

That is the snapshot the review was taken on. It has since been regenerated
from the untouched raw export: the hamza fix (§5.6), the reflow (§8.4), the
furniture drop (§9.6), the caption drop and the thin-source drop (§10.5), and
the table-only drop (§11.5). What is served now is the file in §11.5.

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
stage 1 flagged to a judge model that reports any of the audited issues with a field,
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

Four ids were added while fixing, because a fix has a shape of its own that is
narrower than the defect: `furniture_dominated` (a row that is nothing but page
furniture, §9), `caption_only` (a row that is nothing but figure/table captions),
`short_pair` (a source too thin to teach) and `table_only` (a source that is
nothing but flattened cells, §11). Each is measured like the rest; the broad
detectors they narrow stay in the report.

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

Fix: **done**, see §8. Joining the lines that do not end a sentence and keeping
the breaks that carry structure takes the count from 20,511 to 9,459, and the
remaining flags are 85% lists and tables (§8.3).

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

With `--include-optional`: 14,142 rows and 53,094 replacements.

The planner was **not** used to rewrite the served file: the correct repair is to
regenerate from the undamaged raw export, which §5.6 records. The planner stays
as the safety net for a file whose raw source is gone.


### 5.6 The regeneration that was applied

The repair table is the safety net; the real fix is that `normalize_text` no
longer folds the four carriers, so re-running the cleaning step from the
untouched raw export produces correct text by construction. That is what was
done, because the raw `final_translations.csv` is undamaged: it holds 19,908
rows with `ئ/ؤ/أ` and zero rows containing `تاثیر`, `موثر`, `مسایل` or
`مسیله`.

| Step | Result |
|---|---|
| Backup on the instance | `backup/2026-12-16T161239Z_pre_hamza_regen/` (371 MB: both CSVs, the YAML, the old `preprocess_translations.py`, `config.yaml`, a `chunks` snapshot, `SHA256SUMS`) |
| Deployed code | branch HEAD (`823ef6e`) via `./deploy.sh --clean --dir …/zh_papers_pipeline`; `config.yaml` untouched |
| Cleaning run on the instance | ~2 min, 25,730 rows |
| New `preprocessed_translations.csv` | SHA-256 `bdb6551ddf71361b93519153116831eaec976658924b3f1c324581dfaaf3bedf`, 134,793,001 bytes |
| Old served file | SHA-256 `8a4125…16f7d`, 26,428 rows — kept in the backup dir |

Ordering note, so the two deltas are not confused with each other:

- **28,781 → 25,730 rows**: 3,051 rows were dropped by the gate, up from 2,353,
  because the newer `main` also carries the reference-heading regexes for
  French diacritics and `bibliographie`/`références`. Those rows are genuinely
  reference lists.
- **26,428 → 25,730 rows**: the old served file was assembled from more than one
  cleaning run, so its per-run dedup never saw the duplicates across runs. It
  held exactly **698 duplicate `(en, fa)` pairs** under different ids. Dropping
  them was the approved decision, and it is why the new file is smaller than
  the old one even though the gate itself rejects more.

Every surviving row was checked before the swap:

- 25,730 rows, and `en` is byte-identical to the backup row with the same `id`
  for all 25,730;
- `fa` is byte-identical for 7,271 rows and identical modulo the restored hamza
  carrier for the rest; 18,459 rows regained carriers;
- zero rows carry `تاثیر`, `موثر`, `مسایل` or `مسیله`;
- the audit's `persian_hamza_omission` count on the new file is **0**.

The swap was a `mv` inside the instance directory, with the old file left in the
backup dir and the rollback line appended to `notes.txt`.

## 6. Why each defect survives the pipeline

The question in the brief was not "which rule is missing" but "why does the bad
row reach the training set". Answering it needs the order of the pipeline,
because a rule can only see what exists when it runs.

### 6.1 What each stage can see

| # | Stage | Code | Fields it sees | Kills rows? |
|---|---|---|---|---|
| 1 | chunking | `translate_text.split_into_chunks`, `_split_paragraph_zh` | `en` only | no |
| 2 | source gate | `worker_approver.approve_pending_chunks` → `source_gate.source_gate_reason` | `en` only | yes |
| 3 | approval LLM (optional) | same worker | `en` only | yes |
| 4 | translation | worker, `chunks.fa_text` | `en` → writes `fa` | no |
| 5 | offline cleaning | `preprocess_translations.normalize_text` | each field separately | reformats |
| 6 | offline filters | `preprocess_translations.FILTERS` (9 rules) | `en` + `fa` | yes |
| 7 | dedup | `dedup_reason` | `en`+`fa` hash | yes |
| 8 | audit | `scripts/audit_translation_quality.py` | both | measurement only |

Three structural facts explain most of the list below.

- **The target does not exist at approval time.** Stages 2–3 run before stage 4,
  so no rule that needs `fa` can fire there. Every defect that lives in the
  target — the hamza fold, target-side line breaks, a Persian caption — is
  invisible until the offline step, which is the only stage that sees both
  fields. This is the whole of issue 13 and half of issues 3, 5, 8, 9.
- **The offline filters are shared with the `en`/`ru` pipelines.** Their
  thresholds and keyword lists are English-centric: word counts assume spaces,
  table markup assumes `|` or tabs, affiliation keywords assume `Department of
  …`. A Chinese chunk defeats all three.
- **Several rules are dominance-based.** A rule fires only when the offending
  material is more than half of the chunk. That is right for boilerplate and
  wrong for page furniture, which is 1–3 lines inside a 2,000-character chunk
  and can never dominate.

### 6.2 Per issue

**1. `ocr_corruption` (848 rows).** The gate's extraction check is
`glyph_explosion_ratio` — the share of non-blank lines that are a single
character, rejected above 0.5. Symbol-soup blocks pass it because their lines
carry several glyphs each; `too_many_control_chars` only counts C0 (`CORRUPT_C0_RE`),
so C1 controls and the private-use glyphs a Symbol font leaves behind are not
counted at all; `repeated_character_run` needs eight identical characters in a
row, so `n n n n P r x x` is under it. The core of the class is untranslatable
material in the source, so this is a gate fix, not a cleaning fix. Measured
precision 0.38 (§7): a third of the flags are real, the rest are formulas and
transliterated names, so a new rule must be narrow.

**2. `truncated_sentence` (13,750 rows).** Nothing in the pipeline looks at a
chunk's edges. Stage 1 splits on paragraph breaks and, for an over-long Chinese
paragraph, slices contiguously at `max_chars`; stage 2 sees each chunk in
isolation and has no neighbour text, so a half sentence is a perfectly ordinary
chunk. The audit decides this issue by comparing adjacent chunks
(`prev_chunk_ends_open`, `next_chunk_continues`) — evidence the gate never has.
Fixing it means re-joining at chunk level, which changes ids; that is a
re-ingest decision, not a filter.

**3. `intra_word_linebreak` (20,559 rows).** `normalize_text` keeps the PDF's line
structure on purpose (`text = "\n".join(cleaned_lines)`), and no filter joins
lines afterwards, so the hard wrap of the PDF is reproduced verbatim in the CSV.
With 0.44 precision the extra information in §7 matters: the detector calls any
mid-sentence break a defect, and in a Chinese PDF most mid-sentence breaks are
extraction noise but not all — the fix is to reflow, which is lossless, not to
drop.

**4. `running_header_footer` (9,663 rows).** `boilerplate_filter` is a
dominance rule over an en/ru/fr marker list (`min_boilerplate_line_ratio: 0.5`),
and the marker list has no CJK or Thai entries. A journal name, a volume line
and a page number are three lines in a two-thousand-character chunk: 10–20% of
lines, far under 50%. Precision 0.94 makes this the single best deterministic
fix in the list.

**5. `publication_metadata` (5,608 rows).** `artifact_filter` counts DOIs, URLs,
e-mails and control characters against per-chunk ceilings of 2, 2, 2 and 50. An
ISSN, an ISBN, a 中图分类号, a copyright line and a received/accepted date pair
are unknown to every list in the config, and one metadata line cannot dominate.
Precision 1.00 on 50 samples: every flag was right.

**6. `author_info` (1,370 rows).** `affiliation_keywords` is
`department, university, institute, school, college, hospital, laboratory,
centre …`. The Chinese forms (单位, 大学, 学院, 研究所) match none of them, and
the rule needs two keyword hits inside 30 words. E-mails are caught only above
the artifact ceiling of 2; ORCID and 作者简介 are unknown. The 162 target-side
flags come from names transliterated into Persian, which no source-side rule can
see.

**7. `reference_list` (74 rows).** `reject_references` works — it is
density-based (`min_entry_density_per_1k: 6.0`, `min_reference_entries: 3`). The
74 survivors are boundary fragments: a chunk that starts in the middle of the
list holds one or two entries and never reaches the density floor. This is the
one issue where the existing gate is not the problem.

**8. `broken_table` (1,717 rows).** `reject_table_like` requires
`TABLE_SEPARATORS_RE` (`|` or tab) on more than half of the lines. A PDF table
extracted as text has no separators — it is one cell per line — so the ratio is
0. `digit_ratio > 0.45` catches numeric tables but not text-heavy ones, and it
is skipped for short sources by design. On the target side, cells are translated
as prose, so the Persian column looks like a normal (if odd) paragraph.

**9. `figure_table_caption` (3,471 rows).** No rule exists at any stage. A
caption is short, alphabetic and often sits at the head or tail of a body chunk,
so length, alpha-ratio and artifact rules all pass it. Precision 0.36 means 64%
of the flags are a caption *inside* a body chunk, and the judged sample refused
them: the row is a usable pair and the caption is only noise. The fix that
survived is the opposite of stripping — drop the row that is caption and nothing
else (§10.1).

**10. `too_short` (1,761 rows).** `length_filter.min_en_chars` is 1, and
`reject_short_text` never rejects a pair for being short: `max_en_words: 3` only
decides *which* short pairs get the extra tests (numeric-only, punctuation-only,
boilerplate, person-name, alpha ratio). A five-character caption pair such as
`شکل ۵. تلهٔ موش` is alphabetic, not boilerplate, and survives. Word counts are
also meaningless for Chinese, where a whole clause is one whitespace token.

**11. `too_long_multi_topic` (4,116 rows).** `length_filter.max_en_chars: 8000`
against a chunker cap of about 2,000 characters means the ceiling never binds,
and no rule can see a topic change. Precision 0.10 changes the verdict on this
issue: nine of ten flagged rows are long but single-topic, so adding a rule here
would cost more than it gains. The audit should keep reporting it as a
"chunking smell", not as a defect to filter.

**12. `wrong_source_language` (560 rows).** For a `zh` pipeline the only script
tests are `language_validation.min_source_han_ratio: 0.3` and the kana test
(`zh_min_kana_count: 10`, `zh_min_kana_share: 0.2`). Lingua then runs over a
string that is 90% Han and answers Chinese, which is allowed. Thai, Lao, Hangul
and Cyrillic get no rule at all. Precision 0.04 says the label is wrong for
almost every flagged row: the source *is* Chinese, and what sits inside it is a
Thai or English masthead — issue 4 wearing a different name. The right fix is
the header rule from issue 4, plus a narrow "foreign script share" threshold,
not a language classifier.

**13. `persian_hamza_omission` (14,142 rows).** Covered in §5. One line of
`PERSIAN_CHAR_MAP` in the offline normalizer folded `ئ/ؤ/أ` onto `ی/و/ا`, and
nothing downstream inspects Persian orthography: `language_validation` checks the
Arabic *script* ratio (0.25), which a seatless word satisfies. Because the fold
happens in stage 5, the database and the raw export were never damaged; only the
served CSV was. Fixed and regenerated (§5.6).

### 6.3 The gap table

Kept as the short form, since §6.2 is the argument and this is the summary.

| # | Issue | Owning rule today | Why it passed |
|---|---|---|---|
| 1 | `ocr_corruption` | `source_gate.glyph_explosion_ratio` | only single-char lines; C1 / private-use / U+FFFD unchecked |
| 2 | `truncated_sentence` | — | no completeness check, and no chunk sees its neighbour |
| 3 | `intra_word_linebreak` | `preprocess.normalize_text` | preserves line breaks by design |
| 4 | `running_header_footer` | `boilerplate_filter` | marker list is en/ru/fr; dominance floor 0.5 unreachable for 3 lines |
| 5 | `publication_metadata` | `artifact_filter` (counts) | ISSN/ISBN/classification missing; one line cannot dominate |
| 6 | `author_info` | `artifact_filter.reject_affiliation_like` | keyword list has no CJK entries |
| 7 | `reference_list` | `reference_filter` ✅ | works; only boundary-split fragments survive |
| 8 | `broken_table` | `artifact_filter.reject_table_like` | needs pipe/tab markup, which PDF tables lack |
| 9 | `figure_table_caption` | — | no caption rule anywhere |
| 10 | `too_short` | `length_filter` (chars=1), `short_text_policy` | the short policy never rejects for shortness |
| 11 | `too_long_multi_topic` | `length_filter` (8000) | a ceiling cannot see topics; and 90% of flags are false positives |
| 12 | `wrong_source_language` | `foreign_language_filter` | kana-only for `zh`; Han dominance makes Lingua answer Chinese |
| 13 | `persian_hamza_omission` | `language_validation` | orthography is never inspected |

Per [CONVENTIONS.md](../CONVENTIONS.md), pre-translation rejection belongs to
`source_gate` / the approver, post-processing to `preprocess_translations`.
Issues 2, 3, 11 are chunking concerns; 1, 4, 12 are source rejection;
5, 6, 8, 9, 10 are line-level cleaning; 7 already works; 13 was a normalizer bug
and is fixed.

## 7. How often each detector is wrong

The counts in §3 say how many rows a rule flags. They do not say how many of
those flags are right, and a rule that over-fires is as expensive as a defect —
it drops good pairs. So each detector was sampled and judged.

```bash
.venv-local/bin/python scripts/measure_detector_precision.py \
  preprocessed_translations.csv \
  --audit-dir scripts/out/quality_audit/after_hamza \
  --per-issue 50 --workers 10
```

The sample is drawn from the rows that detector flagged, round-robin between the
source and the target column so a lopsided field split cannot dominate it, with
a fixed seed. The judge gets one claim per row ("is this specific defect true
for this row?"), the detector's own evidence, and both fields with the judged
one marked. Precision is the share of flags the judge confirmed; the interval is
Wilson, which is honest at these sample sizes.

Measured on the regenerated file (25,730 rows), 50 samples per issue:

| Issue | Sampled | Confirmed | Precision | 95% CI | Verdict |
|---|---|---|---|---|---|
| `publication_metadata` | 50 | 50 | 1.00 | 0.93–1.00 | act on every flag |
| `author_info` | 49 | 47 | 0.96 | 0.86–0.99 | act on every flag |
| `running_header_footer` | 50 | 47 | 0.94 | 0.84–0.98 | act on every flag |
| `too_short` | 50 | 37 | 0.74 | 0.60–0.84 | act, but check boundary rows |
| `truncated_sentence` | 50 | 30 | 0.60 | 0.46–0.72 | act only after reflow |
| `broken_table` | 50 | 23 | 0.46 | 0.33–0.60 | rule needs a tighter shape |
| `table_only` (narrow rule) | 11 | 11 | 1.00 | 0.74–1.00 | ship; see §11 |
| `intra_word_linebreak` | 50 | 22 | 0.44 | 0.31–0.58 | reflow, do not drop |
| `ocr_corruption` | 50 | 19 | 0.38 | 0.26–0.52 | narrow rule, source side |
| `figure_table_caption` | 50 | 18 | 0.36 | 0.24–0.50 | strip the line, do not drop the row |
| `reference_list` | 40 | 13 | 0.33 | 0.20–0.48 | fragment problem; leave the filter alone |
| `too_long_multi_topic` | 50 | 5 | 0.10 | 0.04–0.21 | do not filter |
| `wrong_source_language` | 50 | 2 | 0.04 | 0.01–0.14 | relabel as header/footer |
| `persian_hamza_omission` | 0 | — | — | — | 0 flags after the fix |

What this changes:

- **Three rules are trustworthy as they are.** `publication_metadata`,
  `author_info` and `running_header_footer` can be converted into drops without
  a second opinion, which also means the Persian-side halves of those issues are
  safe to treat with the same confidence.
- **Two "defects" should not become filters.** `too_long_multi_topic` and
  `wrong_source_language` are mostly measuring something else — a long single
  topic, and a foreign masthead inside Chinese prose. Filtering on them would
  cost 90%+ good rows. The masthead case is issue 4 and gets fixed there.
- **The two biggest counts are reformatting problems, not drop problems.**
  `intra_word_linebreak` (20,511) and `truncated_sentence` (13,675) at 0.44/0.60
  precision must be fixed by joining lines and re-splitting chunks, not by
  deleting rows: a drop list built on either would throw away roughly half true
  and half false positives, i.e. tens of thousands of usable pairs.
- **`broken_table` at 0.46 became a narrower drop, not a detector.** Preserving
  pipe/tab tables lifted the broad rule to 0.70; the shipped `table_only` band
  measured **1.00 (11/11)** — §11.
- **`ocr_corruption` at 0.38 had no narrow band.** Restricting it to lost
  glyphs outside Thai text scored 0.06; its true flags are Thai mastheads (§12).
- **Issue 12 stays reporting-only.** A Thai-share rule reached 0.85 at 0.25 and
  0.47 at 0.35 because the judge flips on the same masthead rows (§12).
- **The two 0.36/0.74 rules became narrow drops, not detectors.** Both were
  re-shaped until the judged sample agreed, and the shape is far narrower than
  the detector: a caption and nothing else (1.00), and a source under ten
  characters with no sentence in it (1.00) — §10.
- **High precision on a defect does not make a whole-row drop safe.** Those
  three rules are precise about the *presence* of furniture; that says nothing
  about whether the row is worth keeping. Measured on the population the rule
  would act on, the answer changed three times — see §9.3.

Method limits that matter for reading the table:

- One judge, one prompt, `temperature 0` and `thinking=off`. A first run with a
  weaker prompt (which let the judge pivot to the *other* field) moved several
  issues by 10–30 points, so the prompt is part of the measurement; both
  versions and their outputs are in `scripts/out/quality_audit/after_hamza/`
  (`precision_r1`, `precision_r2`).
- 24 samples across the eight highest-impact issues were hand-read against the
  judge. The judge was right on 22. The two disagreements were both label
  mismatches, not reading errors: a Thai masthead called `ocr_corruption`
  (that is issue 4's defect, the judge accepted the detector's label), and a
  table fragment appended to prose called single-topic.
- The judge is the same model family used to build the corpus, so it is not an
  independent oracle; it is a second reader with a narrower question.
- Prevalences in the table are not the corpus rates in §3: a flag confirmed at
  0.94 precision in a 50-row sample still leaves an interval, and the samples
  are per-issue, not stratified by domain.

## 8. Issue 3 in depth: the reflow

Every defect in §4.3 traces to one decision: `normalize_text` reproduces the
PDF's line structure verbatim (`text = "\n".join(cleaned_lines)`). A PDF column
is about 35 Chinese characters wide, so the extractor writes a line break every
35 characters whether or not the sentence ended. That is why 20,511 rows carried
a break inside a sentence, and it is also why chunks look cut: a chunk edge that
lands on a hard wrap reads as a truncated sentence.

Deleting those rows would have thrown away most of the corpus. The break is
layout, so the fix is to join it back.

### 8.1 What the reflow joins

`preprocess_translations.reflow_line_breaks` runs on each prose gap after
normalization (never across a math span or a URL: those are copied byte for
byte, and a multi-line equation must stay identical or `math_metadata` rejects
the row). It joins `prev` + `nxt` when the break is a wrap:

- `prev` does not end with sentence punctuation — and `，`/`,` deliberately do
  not count, because a Chinese clause that ends in a comma continues;
- `prev` is at least `min_line_chars` (12) long, so a fragment is not treated as
  prose;
- the join separator follows the writing system: nothing for Chinese, Japanese,
  Korean and Thai; a space for Latin and Persian; a restored ZWNJ for the
  Persian particles `می`/`نمی`; dehyphenation for a Latin or Cyrillic word broken
  at the line end.

### 8.2 What it refuses to join

Joining a heading, a list item or a table row into the prose would be worse than
the defect. A break is kept when either side is structural:

| Kept break | Test |
|---|---|
| blank line | block separator, kept as-is |
| heading | `2.3 …`, `第2章`, or a line of ≤20 chars starting with a section number (`5 结语`) |
| list item | `•`, `1.`, `(1)`, `①`, `一、`, `۱.` |
| caption | `图9 …`, `Table 2 …`, `شکل ۵ …` |
| page number / rule | `- 54 -`, `( 681 ) 139`, `─ ─` |
| page furniture | ISSN/ISBN/DOI/©/收稿日期/第7卷第5期/Vol. 7 No. 2 |
| author block | a line ending in a six-digit postal code, an e-mail |
| formula | a line of operators/digits only, or any line with `$` |
| table | any line with `|` or a tab, and any block of 4+ lines where more than 40% are shorter than `min_line_chars` (one cell per line) |

The `$` and `|` guards exist because of what they broke when they were missing:
joining lines around an unpaired `$` changed which spans the math pass saw (13
rows), and joining a line that carries `|` handed the marker to the merged line
and changed what `reject_table_like` counted (4 rows).

One regression got through those guards and is fixed in the filter, not the
reflow: `||x||` norm bars satisfy `TABLE_SEPARATORS_RE`, so once the join put
several norms on one line, prose about normed spaces crossed the 50% share rule
and four rows were dropped as `table_like`. `TABLE_MATH_BARS_RE` now removes bar
pairs with no whitespace inside them before counting; a real table cell has
spaces around its bar, so the only row still rejected is a genuine table.

### 8.3 Measured effect

Cleaning the raw 28,781-row export twice with the reflow on and off, then
auditing both outputs:

| Issue | Before | After | Change |
|---|---|---|---|
| `intra_word_linebreak` | 20,511 | 9,462 | **−11,049 (−54%)** |
| `running_header_footer` | 9,634 | 8,605 | −1,029 |
| `truncated_sentence` | 13,675 | 13,815 | +140 |
| `ocr_corruption` | 830 | 859 | +29 |
| `publication_metadata` | 5,095 | 5,144 | +49 |
| `author_info` | 1,368 | 1,426 | +58 |
| `broken_table` | 1,716 | 1,782 | +66 |
| everything else | — | — | ±1 |
| **rows clean under all 13** | **1,346** | **3,558** | **×2.6** |

The small increases are the same rows seen from a different angle, not new
damage: once a header, a caption or an author block is glued to the body, the
detectors that look at a chunk's last line find it more often. Two of them are
worth naming because they were real regressions during development and are
guarded now — page footers (`( 681 ) 139`, `1197`) took `truncated_sentence`
from +140 to +1,019 before the furniture rule covered them.

What the remaining 9,462 `intra_word_linebreak` flags are: a sample of 40 judged
at precision **0.15**. They are lists and tables the guards deliberately left
alone (punctuation inventories, name registers, chronicle entries with one record
per line), i.e. the detector is now counting structure as a defect. That is the
measured reason not to build a drop rule on this issue.

Reflow also fixes a gate false negative: seven rows were rejected as
`residual_han_in_target` because a preserved proper name was split across a
source line break and therefore could not be found in the source. After the join
the name is attested, the row is accepted, and it is a good pair.

Gate interactions, measured over all 28,781 raw rows by comparing the first
rejection reason with and without reflow: 23 rows newly rejected (22 reference
lists whose entries only reach the entry-density floor once each entry is one
line, and one formula table that the join flattened into a single line), 8 newly
accepted (the seven names above and one repeated-line table), 6 reclassified
between two equally valid reasons. Nothing else moved. The 22 reference drops
are the detector working for the first time: a reference entry split across two
lines read as prose, so the entry-density rule could not see it.

### 8.4 The regeneration that was applied

The reflow rewrites the text of every row, so it was applied the same way as the
hamza fix: back up the served file, deploy, re-run the offline cleaning from the
undamaged raw export, verify, swap.

| Step | Result |
|---|---|
| Backup on the instance | `backup/2026-12-16T171536Z_pre_reflow/` (served CSV, the old `preprocess_translations.py` and `.yaml`, `config.yaml`, `SHA256SUMS`, `notes.txt` with the rollback line) |
| Deployed code | branch HEAD (`6950f0e`) via `./deploy.sh --clean --dir …/zh_papers_pipeline`; `config.yaml` untouched, `preprocess_translations.yaml` now carries `normalization.reflow` |
| Cleaning run on the instance | 2m10s, 25,715 rows |
| New `preprocessed_translations.csv` | SHA-256 `fbf89d8877e2a68c38bf66e0adb43cf83cff4ee648e0dffa4b5e3531bfab1486`, 134,396,786 bytes |
| Old served file | SHA-256 `bdb6551d…3bedf`, 25,730 rows — kept in the backup dir |
| `db_writes` | none; the served CSV is what the app reads |

Two independent runs of the same commit — one locally, one on the instance from
the instance's own copy of the raw export — produced **byte-identical** files
(same SHA-256), so the reflow has no hidden dependence on machine, locale or
dict order.

25,730 → 25,715 rows, and the 15-row delta is fully accounted for:

| Change | Rows | Why |
|---|---|---|
| newly rejected as `reference_like` | 22 | a reference entry split across two lines read as prose, so the entry-density floor could not see it; joined, it can |
| newly rejected as `non_english_language` | 1 | a formula table the join flattened into one line, which Lingua then reads as symbol soup |
| newly accepted | 8 | 7 rows whose preserved Chinese name was split across a source wrap, 1 repeated-line table |

Every surviving row was checked before the swap: `en` and `fa` are identical to
the backup row with the same `id` after stripping whitespace for 51,272 of
51,414 fields; the 142 that differ are 141 dehyphenations of a word broken at
the line end and 1 restored ZWNJ in `می`; there are no other byte differences.
Zero rows carry a hamza omission, zero ids are duplicated, no `fa` is empty.

## 9. Issues 4, 5 and 6 in depth: page furniture

`running_header_footer`, `publication_metadata` and `author_info` are three
detectors looking at one thing: the furniture of a journal page. A chunk from a
PDF article carries the running head (`水电科技·2024 第7卷 第5期`), the printed
page number (`( 717 ) 175`), the classification block (`中图分类号:TM615`,
`文献标识码:A`), the DOI/ISSN/ISBN/© line, and the author's biography with
affiliation and postal code.

The all-or-nothing decision was to reject a row whose source is mostly that
furniture. It is a rejection and not an edit, because `en` and `fa` are wrapped
independently: cutting a masthead line out of the source and leaving its Persian
translation in place would put the pair out of step, which is a worse defect
than the one being fixed.

### 9.1 What counts as a furniture line

| Kind | Test | Why it is furniture |
|---|---|---|
| `metadata` | DOI/ISSN/ISBN/©/Copyright/中图分类号/文章编号/收稿日期/第N卷/第N期, line ≤120 chars, no sentence end | the classification or citation block |
| `author` | a line starting with `作者简介`/`通讯作者`/`作者单位`, an e-mail or ORCID line, an affiliation with a six-digit postal code, or an affiliation-only line ≤40 chars | the author block |
| `page` | a rule line anywhere; a bare number or `( 717 ) 175` **only at the first or last line** | a bare number mid-chunk is a table cell or equation value — issue 8, not this |
| `repeated` | the line recurs in ≥2 chunks of the same document (≥10% of a long document's chunks) | a running head repeats on every page; prose does not, since row-level dedup already removed genuine repeats |

The repetition index is built once from the raw export before the cleaning loop
(2,196 documents, 6,416 repeated keys), keyed with the same normalization the row
check uses.

### 9.2 Why not cut the lines out and keep the row

Because the two fields are not line-aligned. `en` is reflowed Chinese and `fa` is
Persian prose of a different length; removing a line from one side leaves a
sentence in the other with nothing to translate from. Only a whole-row decision
keeps the pair coherent, which is why the fix is a filter.

### 9.3 Three thresholds, measured, and only the third survives

The first version dropped anything with `furniture_share ≥ 0.5` and `content ≤
600` chars: 2,331 rows on the 25,715-row population the rule acts on (9% of it),
3,512 on the raw export including rows the gate rejects anyway. Judged on 40 of
them it scored **precision 0.35**. The judge's objections were consistent and
correct:

- "the chunk includes a real article title, author names and affiliation" — a
  title page is mostly masthead, but the title is document content;
- "a substantive narrative passage about a historical event" — the 道光 record
  rows, where the *repeated* line is narrative prose the document itself repeats.

Adding the "rest is thin" shape (every content line a fragment ≤20 chars, none
ending a sentence) cut it to 1,335 rows and raised precision to **0.57**; the
same two objections came back, because a short Chinese title is 20 characters and
reads exactly like a label.

The band the judged sample agrees on is: **no content line at all**. A chunk that
is only classification codes, or only a masthead, or only a page number has
nothing to translate. That is `max_content_line_chars: 0`, 720 rows on the
pre-filter population, **precision 1.00 (40/40, 95% CI 0.91–1.00)**.

All three counts are on the same 25,715-row population:

| Variant | Rows | Precision | Rejected because |
|---|---|---|---|
| share ≥0.5, content ≤600 | 2,331 | 0.35 | rejects title pages |
| + all content lines are fragments ≤20 chars | 1,335 | 0.57 | rejects short titles |
| **+ no content line at all** | **720** | **1.00** | keeps every row with any content |

### 9.4 Measured effect

Cleaning the 28,781-row raw export with the rule on and off, compared field by
field: **725 rows removed, 0 added, and all 49,980 fields of the 24,990
surviving rows byte-identical**. The change is purely a removal.

| Issue | Before | After |
|---|---|---|
| `publication_metadata` | 5,144 | 4,691 |
| `running_header_footer` | 8,605 | 8,406 |
| `too_short` | 1,276 | 1,028 |
| `truncated_sentence` | 13,815 | 13,464 |
| `author_info` | 1,426 | 1,396 |
| `intra_word_linebreak` | 9,462 | 9,434 |
| everything else | — | ±8 |
| **rows** | **25,715** | **24,990** |
| rows clean under all 14 | 3,542 | 3,542 |

The clean-row count does not move because the rule only removes rows: the 725
that leave were all flagged, so the surviving set has the same number of clean
rows over a smaller corpus.

Residual `furniture_dominated` in the output: **7 rows**. The cleaner builds its
repetition index over the raw export (which still contains rows the gate later
rejects); the audit builds it over the surviving file, so the two do not see the
same repetition sets. On the population both can see — the 25,715 rows the
cleaning without the rule keeps — the two agree on **718 of 725** rows.

### 9.5 What this does not fix, and why

- **A title page stays.** Masthead, title, three authors, one affiliation: the
  judge counts the title as content, and dropping it costs a usable pair. It
  still carries issues 4 and 6.
- **An author biography at the end of a real chunk stays** (`author_info` 1,396
  rows, down only 30). Cutting it out is the line-level edit this section rejects,
  and dropping the row would discard the article text above it.
- **Repeated narrative stays.** The 道光 rows where the repeated line is prose
  are the document's own repetition; the judge read them as content and the
  evidence agrees.
- The remaining 4,691 `publication_metadata` and 8,406 `running_header_footer`
  rows need either a per-field strip that keeps the pair aligned, or chunk-level
  metadata parsing, neither of which is a deterministic one-liner.

### 9.6 The regeneration that was applied

Backed up, deployed, re-run on the instance from its own copy of the raw export,
verified, swapped — the same sequence as §8.4.

| Step | Result |
|---|---|
| Backup on the instance | `backup/2026-12-16T181808Z_pre_furniture/` (served CSV and `notes.txt` with the rollback line) |
| Deployed code | `6f8f70f` via `./deploy.sh --clean --dir …/zh_papers_pipeline`; `config.yaml` untouched, `preprocess_translations.yaml` now carries `filters.furniture_dominated` |
| Cleaning run on the instance | 2m23s, 24,990 rows |
| New `preprocessed_translations.csv` | SHA-256 `cba39add8d5f9af4f1fa86bed153e82ff61face2d1fed114c3d9e9bd99a5766d`, 134,215,566 bytes |
| Old served file | SHA-256 `fbf89d88…b1486`, 25,715 rows — kept in the backup dir |
| `db_writes` | none |

The local run and the instance run produced byte-identical files, so the
repetition index has no dependence on machine or read order. Before the swap:
duplicate ids 0, empty `en` 0, empty `fa` 0, control characters 0. 725 rows
removed, 0 added, and every field of every surviving row is byte-identical to
the old file.

## 10. Issues 9 and 10 in depth: captions and fragments

Both detectors were good at finding something and unclear about what to do with
it: `figure_table_caption` at 0.36 and `too_short` at 0.74. Neither could become
a drop at the shape it was written in. Both fixes are narrow whole-row drops,
re-shaped until a judged sample agreed, and the shape is much narrower than the
detector.

### 10.1 Issue 9: a caption and nothing else

The detector flags 3,459 rows. A judged sample of 50 confirmed 18: **precision
0.36**, and the objection was the same in almost every case — the chunk has a
caption line, but it also has the body text the caption belongs to. A caption
inside a paragraph is noise, not a broken pair.

The obvious fix, stripping the caption line, fails for the reason §9.2 gives:
`en` and `fa` are wrapped independently, so cutting the caption out of the
source leaves its Persian rendering behind. And it would be aimed at the wrong
64% of the flags.

What survived is the opposite: reject the row where the source is caption and
nothing else.

| Condition | Value |
|---|---|
| every source line opens with `图/圖/図/表/Fig/Table/Tab` + a number | required |
| total source characters | ≤160 |
| a line ending a sentence (`。！？`) | never this defect |

Measured: **335 rows, precision 1.00 (40/40, 95% CI 0.91–1.00)**. The `表`
marker is not in the existing figure detector, which deliberately reports `表`
mentions inside prose; this rule needed it.

### 10.2 Issue 10: a source too thin to teach

`too_short` flags 1,028 rows on the served file (1,761 before the furniture
drop) at precision 0.74. The root cause is arithmetic: the pipeline's floor is
`short_text_policy.max_en_words: 3`, and a Chinese clause is one whitespace
token, so a whole sentence counts as one word. Chinese has to be measured in
characters.

The first attempt used the character floor from §4.10, twenty characters. That
flags 1,362 rows and judged **0.75** — the same score as the word floor, because
the shape is wrong rather than the unit. The judge's rejects at that band were
consistent:

- a complete clause: "教学案例不是标准答案" (10 characters, subject + negation +
  predicate);
- a narrative line with names and a date, from the 道光 records;
- a full heading phrase, e.g. "1. 职场不文明行为与员工工作-家庭冲突";
- a descriptive caption, e.g. "表2 模型分类结果及数据的实际分布".

Ten characters is where the sample turns over. Below it every row was a label, a
unit, a table header, a name with its comma or a bare number; at ten and above
they were phrases and clauses worth keeping.

| Band | Rows | Precision |
|---|---|---|
| source words ≤3 (the existing rule) | 1,028 | 0.74 |
| source <20 characters | 1,362 | 0.75 |
| **source <10 characters, no sentence end** | **653** | **1.00 (40/40, CI 0.91–1.00)** |

### 10.3 Measured effect

Two regenerations, each its own swap so the effect stays attributable. Caption
first, so a one-line caption row is reported by the more specific rule.

| Issue | Served | + caption | + short pair |
|---|---|---|---|
| `figure_table_caption` | 3,459 | 3,124 | 3,119 |
| `too_short` | 1,028 | 877 | 277 |
| `caption_only` | 335 | 0 | 0 |
| `short_pair` | 653 | 600 | 0 |
| `ocr_corruption` | 851 | 851 | 792 |
| `truncated_sentence` | 13,464 | 13,331 | 13,303 |
| `running_header_footer` | 8,406 | 8,408 | 8,394 |
| `publication_metadata` | 4,691 | 4,691 | 4,690 |
| `author_info` | 1,396 | 1,396 | 1,396 |
| `intra_word_linebreak` | 9,434 | 9,434 | 9,434 |
| `broken_table` | 1,782 | 1,782 | 1,782 |
| `reference_list` | 73 | 73 | 73 |
| `too_long_multi_topic` | 4,117 | 4,117 | 4,117 |
| `wrong_source_language` | 560 | 559 | 556 |
| `furniture_dominated` | 7 | 7 | 12 |
| **rows** | **24,990** | **24,655** | **24,055** |
| rows clean under all 16 | 3,542 | 3,577 | 3,569 |

Row deltas: 335 for the caption rule, 600 for the short-pair rule, 0 added
either time; all 49,310 and 48,110 fields of the survivors were byte-identical
to the file before each swap. The short-pair rule fires 812 times inside the
cleaner but removes 600 rows: dropping one row of a duplicate pair makes its
twin acceptable, so `duplicate_exact_pair` falls from 285 to 87. The 60-row
`ocr_corruption` drop in the same swap is ordering — a short garbled line is
reported as `short_pair` now that the rule sits before language validation.

The clean-row count barely moves because these are removals: 935 rows leave and
the rows that remain were already counted as clean or not.

### 10.4 What this does not fix, and why

- **A caption inside a body chunk stays** (3,119 `figure_table_caption` rows).
  Removing it needs the `fa` side to drop the same sentence, i.e. a matching
  rule on both fields plus an agreement check, and a caption is a whole line in
  one field but a clause inside a paragraph in the other. Not a deterministic
  one-liner, and the body is the pair.
- **A 10–19 character heading or title stays.** The judged sample called those
  usable content; the boundary is a label, not a length. The 277 remaining
  `too_short` rows are mostly exactly that: 10–19 character headings, titles and
  table cells (`额定蒸发量 / t/h / 220`). Twelve of them are under ten characters
  and survive because they end a sentence.
- **Target-side shortness is a different defect.** A long source with a short
  Persian rendering is a truncation or a failed translation, which issue 2 and
  the truncated-sentence work cover; a character floor on the source cannot see
  it.

### 10.5 The two regenerations that were applied

| Step | Caption (issue 9) | Short pair (issue 10) |
|---|---|---|
| Backup on the instance | `backup/2026-12-16T185703Z_pre_caption/` | `backup/2026-12-16T185956Z_pre_short_pair/` |
| Deployed code | `f6b7f96` | same commit |
| Cleaning run on the instance | 2m24s, 24,655 rows | 2m23s, 24,055 rows |
| New file | `d9ae1d5c…76a4`, 134,147,692 bytes | `3dc2a86f…361f`, 134,086,332 bytes |
| Old served file | `cba39add…766d`, 24,990 rows | `d9ae1d5c…76a4`, 24,655 rows |
| `db_writes` | none | none |

Both instance runs were byte-identical to the local run of the same commit, and
both files passed the structural check before the swap: duplicate ids 0, empty
`en` 0, empty `fa` 0, control characters 0. Rollback for either is a single `cp`
from its backup directory, and the `notes.txt` there says which file.

## 11. Issue 8 in depth: flattened tables

`broken_table` says "table content that lost its row/column structure". On the
served file before this fix it flagged 1,298 rows, and a judged sample put its
precision at **0.70 (28/40)**. The false positives were not random:

- a preserved markdown table in the target field (`| a | b |`, columns intact);
- running prose with table values embedded in the sentences;
- a Persian interview Q&A and a formula-heavy article.

The first was a bug in the rule: a pipe/tab table whose rows all have the same
width of at least three columns did not lose its structure. `_preserved_table`
now exempts it, which alone removed 478 flags (1,776 → 1,298 on this file).

The rest are the same shape as issues 9 and 10: a table grid *inside* a chunk
that also has prose. That chunk is still a usable pair, and cutting the grid out
would desynchronise `en` and `fa`. What is not usable is a source that has no
prose line at all — only cells.

### 11.1 What counts as a table-only source

The shipped `table_only` rule needs all of:

- at least three lines;
- no prose line (§11.2);
- at least five cell lines, where a cell is at most 16 characters, at least
  0.35 digits, not a caption and not sentence-final;
- those cells are at least 55% of the lines;
- no line over 40 characters and no line ending in `。！？；`.

The cell test is the audit's existing one. The prose veto is what the measured
samples added.

### 11.2 The prose veto, and why it is wider than "ends a sentence"

The first table-only band measured **0.68 (27/40)**. Its veto only rejected a
line longer than 40 characters or one ending in terminal punctuation, and the
false positives were exactly the lines that slip through that:

- 10–37 character sentence fragments: `,则三个主成分可依次写`,
  `员工正念与员工情感联结策略并入一个因子; 配`;
- figure captions: `图4 悬臂板颤振响应与模拟响应对比`;
- numbered headings: `4.3进一步分析`;
- subfigure labels: `(a) 最小支撑半径`;
- path-diagram labels: `神经质(妻)→妻子支持→婚姻质量(妻)`.

So a source line is now prose when it matches a figure/table caption, a
numbered heading, a subfigure label or a path arrow; otherwise, when it carries
an eight-character Han run, it is prose if it is at least 12 characters or
contains inner punctuation. A short cell label is none of those. With the veto
the rule measured **1.00 (11/11)**.

Two caveats, recorded rather than smoothed over:

- **The judge is not stable on the boundary.** `264:21` (axis ticks plus `(a)` /
  `(b)` subfigure labels) and the three `2655:*` path rows were confirmed on the
  first fresh run and refuted on the next. The veto treats both shapes as prose,
  so they are not shipped; a later judge could disagree again.
- **The shipped band is small.** It removes 11 rows. That is the honest size of
  the unambiguous subset: the broad detector's other flags are grids embedded in
  prose, which this rule deliberately keeps.

### 11.3 Measured effect

Regenerating the raw export with the rule and auditing the result:

| Metric | Before | After |
|---|---|---|
| Rows | 24,055 | **24,044** |
| `broken_table` | 1,298 | 1,287 |
| `table_only` (shipped band) | 11 | **0** |
| All-detectors-clean | 3,263 | 3,263 |
| Survivor `en`/`fa` changed | — | **0** |

The 11 removed ids are `31:17`, `44:34`, `1494:18`, `1529:44`, `1529:60`,
`2238:15`, `2443:23`, `2600:217`, `469:38`, `528:44`, `964:32` — all confirmed
by the judge. Nothing else changed: every surviving row is byte-identical, so
the only difference between the two served files is those 11 rows.

The clean count does not move because all 11 rows were flagged; the corpus gets
smaller, not cleaner under the broad detector.

### 11.4 What this does not fix, and why

- **1,287 `broken_table` remain.** These are grids inside chunks that also have
  prose. Dropping them would throw away the prose; cutting the grid out is the
  line-level edit §9.2 rejects.
- **The reflow cannot put them back together.** `reflow_line_breaks` refuses to
  join numeric-heavy prose because it reads it as a table block. That is a known
  interaction, not a bug this rule can fix; it is also why prose-with-formulas
  rows still appear in `broken_table` false positives.
- **A preserved table is not a defect.** Uniform pipe/tab rows with at least
  three columns stay. They are a usable table, and the judge called every
  target-side markdown table it saw a false positive.
- **Fix plan residue.** A real table parser, or a chunker that keeps table cells
  out of prose chunks, needs a re-ingest. This rule only removes the rows where
  the source is already nothing else.

### 11.5 The regeneration that was applied

Backed up, deployed, re-run on the instance from its own copy of the raw export,
verified, swapped — the same sequence as §9.6.

| Step | Result |
|---|---|
| Backup on the instance | `backup/2026-12-17T123129Z_pre_table_only/` (served CSV, code, both YAMLs, `SHA256SUMS`, `notes.txt` with the rollback line) |
| Deployed code | `9d1c9b1` (rule in `0b4ef8e`, then the deploy-port fix); `./deploy.sh --clean --dir …/zh_papers_pipeline`; `config.yaml` untouched |
| Cleaning run on the instance | 2m23s, 24,044 rows |
| New file | `6b333b7c…ded4`, 134,077,605 bytes |
| Old served file | `3dc2a86f…361f`, 24,055 rows |
| `db_writes` | none |

The instance run was byte-identical to the local run (`6b333b7c…ded4`) and
passed the structural check before the swap: duplicate ids 0, empty `en` 0,
empty `fa` 0, control characters 0. Rollback is a single `cp` from the backup
directory; its `notes.txt` names the file.

## 12. Issues 1 and 12: measured, not shipped

Neither issue produced a rule that a judged sample agreed on, so neither became
a filter. Both measurements were taken on the current 24,044-row file.

| Candidate | Rows | Judged | Precision |
|---|---|---|---|
| `ocr_corruption` (broad) | 792 | 40 | **0.38** (15/40) |
| Lost glyphs outside Thai text | 142 | 36 | **0.06** (2/36) |
| `wrong_source_language` (broad) | 556 | 40 | **0.10** (4/40) |
| Thai share ≥ 0.25 | 84 | 40 | **0.85** (34/40) |
| Thai share ≥ 0.35 | 32 | 32 | **0.47** (15/32) |

### 12.1 Issue 1: the true flags are Thai headers, not glyph damage

The broad detector's true rows are Thai journal headers where `U+FFFD` stands
for Thai glyphs the PDF font did not carry. That is the same Thai masthead shape
as issue 12, and the judge reads it as corruption or as a legitimate header
depending on the row.

Restricting the rule to replacement/private-use characters outside Thai text
made it much worse, not better: 0.06 (2/36). The flagged characters were
private-use boxes standing for Greek coefficient symbols in formulas, and
`U+FFFD` used as a formula placeholder. The two confirmed rows were `U+FFFD`
inside a formula and beside image captions; the other 34 were legitimate
symbols. There is no stable line between the two readings.

### 12.2 Issue 12: the judge flips on the same Thai header

A share floor of 0.25 took the broad 0.10 to 0.85: absolute character counts
were flagging a 33-character header and a 297-character quotation alike. But the
false positives sat at Thai shares of 0.26–0.32 and the true rows at 0.26–0.55,
so the share did not separate them.

Raising the floor to 0.35 removed every false positive in the first sample and
then measured **0.47 (15/32)** on the narrower population. The same rows flipped
verdict: `468:17` (Thai share 0.359) was confirmed at 0.25 and refuted at 0.35,
with the reason "journal masthead/citation header preceding the Chinese prose".
The judge applies a semantic rule — a masthead never counts — regardless of the
share in the prompt.

Kana was no better: one of four sampled kana rows was confirmed; the rest were
quoted Japanese work titles.

### 12.3 What would actually fix them

- **A repeated-header strip.** The Thai masthead is the same block on every
  chunk of its document, so the repetition index already sees it. Cutting it
  out is the line-level edit §9.2 rejects because `en` and `fa` are wrapped
  independently.
- **A re-ingest** that keeps mastheads out of content chunks, or drops pages
  whose content is a foreign-language header. That changes ids and orphans
  translations, the same constraint as issue 2's residual.
- Until then both stay reporting-only. Dropping a row with a Thai masthead and a
  Chinese body would discard the body; the masthead itself is a small part of
  the pair.

## 13. Re-running and reusing the audit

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

To measure whether a detector is worth turning into a drop rule (this is how
§7 was produced; it only reads the CSV, and resumes from `precision_rows.jsonl`):

```bash
.venv-local/bin/python scripts/measure_detector_precision.py \
  preprocessed_translations.csv \
  --audit-dir scripts/out/quality_audit/after_hamza \
  --per-issue 50 --workers 10 --out-dir scripts/out/quality_audit/precision
# narrower, and re-judging:
... --issues too_short,caption --per-issue 120 --fresh
```

Useful one-liners over the output:

```bash
# how many rows carry each issue
jq -r '.issues | to_entries[] | "\(.value.rows)\t\(.key)"' \
  scripts/out/quality_audit/zh_clean/quality_audit_summary.json | sort -rn

# every distinct wrong→right hamza form the audit saw
jq -r '.hamza_top_forms[] | @tsv' \
  scripts/out/quality_audit/zh_clean/quality_audit_summary.json
```

## 14. Limits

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
- The reflow (§8) joins prose, so a detector that reasons about a chunk's last
  line sees a different line than before. The two that moved are accounted for
  in §8.3; the rest are within ±1 row.
- The report measures the *cleaned* export. The 2,353 rows the cleaning step
  already removed were not re-examined here.

## 15. Status and next step

### Done in this review, before the roadmap

1. **Issue 13, hamza** — `PERSIAN_CHAR_MAP` no longer folds `ئ/ؤ/أ`; the export
   was regenerated from the untouched raw file and swapped in (§5.6). Audit
   count on the served CSV: 14,142 → **0**. The repair table, the matcher and the
   dry-run planner stay as the safety net for a file without a clean raw source.
2. **Detector precision measured** (§7), which changed the fix plan: three rules
   are safe to turn into drops, two should not be filtered at all, and the two
   largest counts need reflow rather than deletion.
3. **Issue 3, paragraph reflow** (§8) — `reflow_line_breaks` joins the PDF's hard
   wraps and refuses to join headings, list items, captions, page furniture,
   postal-code author blocks, formulas and table rows. Implemented with 22
   tests. Cleaning the raw export with it takes `intra_word_linebreak` from
   20,511 to 9,462 and raises the all-detectors-clean share from 1,346 rows to
   3,558. Regenerated and swapped in — see §8.4.
4. **Issues 4, 5 and 6, page furniture** (§9) — a row is rejected when its
   source is nothing but running heads, page numbers, classification codes or an
   author block. Three thresholds were measured and only the narrowest survives:
   0.35 and 0.57 precision for the wider shapes, **1.00 (40/40)** for "no content
   line at all". 725 rows removed, nothing else touched. Regenerated and
   swapped in — see §9.6.
5. **Issue 9, caption records** (§10.1) — a row whose source is nothing but
   figure/table captions is rejected. The detector's 0.36 precision is a flag
   for a caption *inside* body text, which stays; the narrow rule measured
   **1.00 (40/40)** and removes 335 rows (§10.5).
6. **Issue 10, thin sources** (§10.2) — the word floor cannot see Chinese, where
   a clause is one token, so the rule counts characters. Twenty characters still
   scored 0.75; ten scored **1.00 (40/40)** and removes 600 rows (§10.5).
7. **Issue 8, flattened tables** (§11) — a preserved pipe/tab table is no longer
   `broken_table`, and a source that is nothing but cells with no prose line is
   rejected. The broad rule measured 0.70; the narrowed rule **1.00 (11/11)**
   and removes 11 rows (§11.5).
8. **Issues 1 and 12 measured, not shipped** (§12) — no candidate band reached
   agreement. Lost glyphs outside Thai text scored 0.06; Thai share scored 0.85
   at 0.25 and 0.47 at 0.35 because the judge flips on the same masthead rows.
   Both stay reporting-only; a repeated-header strip or a re-ingest is the fix.

### Shipped after this review: the roadmap's phases 1–4

This review stopped at export-side cleaners. Four phases then moved the same
predicates **upstream** — ingestion and pre-translation — so the defects are
never translated at all. Roadmap and per-phase status:
[`ROADMAP_ZH_PAPERS_QUALITY_2026-12-19.md`](ROADMAP_ZH_PAPERS_QUALITY_2026-12-19.md).

| Phase | What shipped | Evidence |
|---|---|---|
| 1 | `normalize_document_text` — reflow plus page-furniture drop at ingestion, on both OCR arms, behind `source.normalize.enabled` (repo default **off**, enabled per instance). Two splitter bugs fixed: Latin fallback and the section split no longer cut inside a word | [canary](CANARY_ZH_PAPERS_NORMALIZE_2026-12-20.md) |
| 2 | Six narrow `source_gate` rules, one commit and one judged sample each; `publication_metadata` and `author_info` additionally became `filters.*`, which is what removes the rows the gate never saw | [gate rules](GATE_RULES_ZH_PAPERS_2026-12-20.md) |
| 3 | OCR `mode: risk` with `shadow`, a structural trigger and digital fallback; evaluated and **deliberately not shipped** | [experiment](EXPERIMENT_OCR_RISK_MODE_2026-12-20.md) |
| 4 | Rollout to `fr_papers`, `zh_papers`, `zh_books` and the corpus backfill, with a proven rollback per instance | [rollout](ROLLOUT_ZH_PAPERS_2026-12-20.md) |

The gate rules run after the existing 17, so no existing rejection changed
attribution. Judged precision on the gate's own flags (50 per rule, Wilson 95%):

| Rule | Flags | Chars | Precision |
|---|---:|---:|---|
| `furniture_dominated` | 547 | 0.023% | 0.960 (0.865–0.989) |
| `caption_only` | 651 | 0.065% | 1.000 (0.929–1.000) |
| `short_pair` | 1,109 | 0.017% | 1.000 (0.929–1.000) |
| `table_only` | 86 | 0.023% | 1.000 (0.929–1.000) |
| `publication_metadata` | 205 | 0.002% | 0.980 (0.895–0.996) |
| `author_info` | 58 | 0.013% | 1.000 (0.929–1.000) |

Cleaned digital gate pass 0.869 → 0.856; total character share 0.143%. The
served-corpus result of the backfills (rollout §9–§11):

| Issue | zh_papers before → after | zh_books before → after |
|---|---|---|
| `intra_word_linebreak` | 0.3919 → **0.2240** | 0.3448 → **0.3239** |
| `running_header_footer` | 0.3610 → **0.2502** | 0.2508 → **0.2210** |
| `publication_metadata` | 0.1951 → **0.0019** | 0.0022 → 0.0002 |
| `author_info` | 0.0581 → **0.0110** | 0.0024 → 0.0017 |
| `figure_table_caption` | 0.1296 → 0.1303 | 0.3161 → **0.3006** |
| `wrong_source_language` | 0.0231 → 0.0414 (+0.0183) | 0.0038 → 0.0039 |
| **13-issue sum** | **2.031 → 1.5354** | **1.5607 → 1.5118** |

`fr_papers` is the third round and was still translating at this writing; its
audit lands with the rest of Phase 5.

### Measured and not shipped

Every band below produced a number that failed the shipping bar, and each is
recorded so it is not re-proposed as new. Sources: §12 and §7 of this document,
gate rules §"measured and not shipped", risk-mode report §5.

| Candidate | Measured | Why it did not ship |
|---|---|---|
| `wrong_source_language` (broad) | 0.10 (4/40) | flag is a foreign masthead inside Chinese prose, i.e. issue 1 |
| Lost glyphs outside Thai | 0.06 (2/36) | flagged characters are legitimate Greek/PUA formula symbols |
| Thai share ≥ 0.25 / ≥ 0.35 | 0.85 / 0.47 | the judge flips on the same Thai masthead row between bands |
| `ocr_corruption` (broad) | 0.38 (15/40) | no narrow band separates damaged from legitimate symbols; `ocr_quality_gate` already covers OCR text |
| `too_long_multi_topic` | 0.10 | majority of flags are coherent long chunks |
| `figure_table_caption` (broad) | 0.36 | a caption *inside* body text is legitimate; only caption-only ships |
| `broken_table` (broad) | 0.70 | only the prose-free cell band reaches 1.00 |
| `short_pair` at 20 chars | 0.75 | the 10-character floor is the safe one |
| Furniture share 0.35 / 0.57 | 0.35 / 0.57 | only "no content line at all" reaches 1.00 |
| OCR `risk` band | precision 0.38, selects 43% | no band under 15% both separates and catches the worst digital decile |
| `truncated_sentence` as a filter | 0.60 | dropping mid-sentence chunks deletes content; a splitter problem |

The last row is the one that still shows up in every served audit at ≈ 0.60.
It is corpus-inherent (about a third of the chunks end mid-sentence in the
source PDF) and the phase-1 normalizer cannot fix it for documents that are
already translated.

### Order of the remaining work

| # | Work | Issues | Why this order |
|---|---|---|---|
| 1 | Audit and promote the `fr_papers` round | all | it is the last open Phase-4 item and it is running: ≈ 158k approved chunks left at ≈ 39/min |
| 2 | Per-language judged sample for `publication_metadata` / `author_info` | 4, 5, 6 | six instances (`books`, `quick`, `ru_papers`, `ru_books`, `stds`, `zh_papers_canary`) still run the old chain; C1 cannot reach them until the predicates are judged on their language |
| 3 | Sentence-aware split at ingestion | 2 residual, `truncated_sentence` | the only remaining large number (≈ 0.60) and the only fix that does not delete text; applies to new documents only, because a re-split changes ids and orphans translations |
| 4 | Foreign headers / lost glyphs | 1, 12 | still measured at 0.06–0.85 with no stable band (§12); needs a masthead strip that keeps `en`/`fa` in sync, or a re-ingest |
| 5 | OCR `risk` mode | — | closed as a negative result; re-open only with a structural trigger, not a threshold on today's metrics |

Completed items are in "Shipped after this review" above; the rejected bands are
in "Measured and not shipped" and must not be re-proposed without a new judged
sample. Every remaining step re-runs the cleaning on the raw export, the
17-detector audit and the precision harness on the affected issues, and is
compared against the previous served file (kept under `backup/`) before it
touches the served file.

The file `zh_papers_pipeline` serves as of 2026-12-22: **24,549 rows**,
SHA-256 `a5caa31d575297c1…` (`final_translations.csv` 25,327 rows,
`f8166289ae301f96…`), the output of its backfill round (§9 of the rollout
report). The round wrote straight to the served names, so there is no promote
to point at: the pre-backfill 24,044-row file and its DB dump are in
`backup/2026-12-20T110610Z_pre_backfill/`, and the last export-side swap is
still reversible with one `cp` from
`backup/2026-12-17T123129Z_pre_table_only/`.

## 16. A related artifact outside this corpus: `<mark>` markup

This is not one of the thirteen findings and it was not found in the `zh_papers`
data. It belongs here because it is the same failure mode as issues 4, 9 and 10 —
a rule rejecting prose that only *looks* like an artifact — and because it was
fixed the other way round: at extraction, not with another drop rule.

`pymupdf4llm` wraps text it reads as highlighted in `<mark>`, and struck text in
`~~`. Both are rendering artifacts. The source gate's `markup_like` rule counts
any three markup tags in a chunk and rejects it, so ordinary paragraphs that
happened to be highlighted were dropped. Measured on the production books
corpus (`ru_books_pipeline`, 542 PDFs): **10,678 chunks and about 2.5M
characters** discarded corpus-wide, including plain theorem statements. Inside
the 65 books whose retention regressed against the plain extractor, the
population is 1,539,636 characters across 6,466 chunks (238 characters each).
On Landau, `markup_like` went 1,070 → 0 rejects and approved characters
903,758 → 1,013,244 (+12.1%) for 21 extra requests.

The fix is `c6543cc`: `extractors.unwrap_sci_tags` now also strips `<mark>` and
doubled `~~`, alongside the `<sup>/<sub>/<u>` it already unwrapped. A single `~`
is kept because it is a real character in prose and maths (`~5`, `~=`), and
other markup still reaches the gate so `markup_like` keeps its purpose.

Scope: `zh_papers_pipeline` extracts with `plain` (fallback `pymupdf4llm`), so
the served file here was not affected, though a document that fell through the
fallback could have been. `ru_books_pipeline` runs `pymupdf4llm` as its primary
backend on `feat/ocr-ingest` @ `0d5cde0`, which predates `c6543cc`; its
`markup_like` losses continue until the instance is redeployed from `main`.

Unlike the rules in this review, this one was not validated with a judged
sample: the rule is not being weakened, the artifact is removed before the rule
sees it, and the four new tests pin exactly what is and is not stripped. If a
judged measurement is wanted, the right object is the post-fix `markup_like`
rejects, not the pre-fix population.

Re-checked on the local copy of the Landau book after the merge, with
`pymupdf4llm` 2.2 and `use_layout(False)`: 51,724 `<mark>` tags in the output;
chunks that would trip `markup_like` fall from **1,072 to 12** once
`unwrap_sci_tags` runs first (the 12 are chunks carrying other markup, which the
rule is meant to catch). The earlier measurement on the books branch saw
1,070 → 0 on the same title; the small difference is the local extractor
version, not the rule.

### Provenance: what came from `feat/books`

The fix and its tests are the only thing taken from the books measurement
branch, `feat/books` @ `d92066d` (Aug 3 2026, 19 commits over `main`, two of
them merges of `main` into the branch). That commit (`34bb2ce`) was
cherry-picked here as `c6543cc`; no other commit from the branch is in `main`.

Everything else on that branch was deliberately left there:

- the measurement tooling — `scripts/books_readiness_report.py`,
  `scripts/compare_books_backends.py`, `analysis/analyze_books.py`;
- the narrative — `analysis/BOOKS_REPORT.md`, where the 542-book corpus run,
  the per-book retention table and the backend comparison live;
- `ARCHITECTURE.md` §20 (books as a document class) and the generic
  `scripts/postprocess_file.py`;
- its `.gitignore` and `uv.lock` edits.

Two pieces of that branch were already superseded: `pymupdf4llm` is declared in
`pyproject.toml` on `main` through another route, and the dataset-catalog design
spec (`526f43c`) already exists at
`docs/superpowers/specs/2026-08-02-dataset-catalog-design.md`. The branch is
unmerged and kept in place; nothing was deleted.
