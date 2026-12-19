# OCR text vs digital text: chunks and translation readiness

Run date: 2026-12-19. Branch `feat/zh-papers-quality-audit`. Harness:
[`scripts/ocr_vs_digital_chunks.py`](../scripts/ocr_vs_digital_chunks.py).

## 1. Question

The zh_papers pipeline reads a PDF's embedded text layer first and only sends
the document to dots.ocr when that layer is missing or unusable. The quality
review on 2026-12-16 fixed the deterministic filters on that path, but it left
one question open: for a document that has a usable text layer, what would the
same document produce if it had arrived as a scan?

This run answers that on three random documents. Both arms go through the same
cleaner, the same reflow and the same splitter, so the difference is the
extraction engine, not the cleanup. The comparison measures:

- how many characters survive cleaning;
- how many chunks the splitter produces and how large they are;
- how many chunks the source gate keeps;
- how the judge scores the resulting chunks as standalone translation input.

## 2. Corpus

Selection frame: 486 Chinese documents with 6–20 pages and a normal text layer,
random sample of 3 with seed `20261219`. The PDFs were copied from the instance
to `/tmp/opencode/zhp_ocr_experiment/pdf/` and never modified.

| Document | Domain | Pages | Content |
|---|---|---|---|
| `dqkx.2022.292_W4400092262.pdf` | Interdisciplinary | 17 | 地球科学: 海洋沉积物碳循环过程数值模型的研究进展 |
| `iclec.20240103_W4404164193.pdf` | Energy | 14 | 国际中文教育通讯: WPS AI 在国际中文教学中的应用与弊端 |
| `7012d16b9dc04cb68f0d8ba8bd6ebbdb.pdf` | 航空航天 | 11 | 应用力学学报: 基于深度学习的风力机叶片气动优化方法研究 |

The frame count comes from the earlier instance scan; this report records it as
the selection frame rather than as a new census.

## 3. Method

### 3.1 The two arms

- **digital**: `pymupdf` `page.get_text("text")`, one string per page. This is
  the ingester's `plain` backend shape (`extractors.extract_plain` without block
  offsets).
- **ocr**: dots.ocr over the rendered pages, through the instance service
  (`127.0.0.1:50005`, reached through an SSH tunnel on `127.0.0.1:15005`). This
  is the production `ocr_client.ocr_pdf` call with `include_images=false`.

Page strings are joined with a blank line. Page boundaries are the only
blank-line boundaries added by the harness; no paragraph is promoted, and the
splitter receives the same text shape the plain extraction path hands it.

### 3.2 The shared cleaner

Both arms run the exact same line-based rules. The rules use no bbox or layout
metadata, because the OCR text has none and because cleaning each arm with a
different, layout-aware rule set would make the comparison circular.

Dropped as furniture or noise:

- page numbers and roman page numbers, including `第 N 页` forms;
- running headers repeated on at least 40% of pages (minimum 3 pages);
- mastheads, volume/issue/year lines, DOI, article numbers, funding and date
  metadata, bare URLs and emails;
- author and affiliation lines;
- figure and table captions (label plus caption, not prose that mentions a
  figure);
- reference headings and reference entries;
- table rows and blocks: `|`/tab-shaped rows, cell-per-line blank-line blocks
  with a majority of lines shorter than 12 characters, and runs of short
  numeric lines;
- symbol-only lines (`%`, units, punctuation) shorter than 40 characters with
  no Han and no Latin letters.

Kept and normalized:

- blank-line paragraph boundaries (a blank line inside a wrapped paragraph is
  collapsed only when the previous line is unfinished and the next line
  continues it);
- Markdown heading hashes and `<sup>`/`<sub>` tags from the OCR layout prompt
  are removed; the text inside them stays;
- HTML tables from the OCR arm are removed as furniture, matching the table
  removal on the digital arm;
- English words emitted one per line by some text layers are joined back into
  sentences before reflow.

Reflow is `preprocess_translations.reflow_line_breaks` with the production
config. Chunking is `translate_text.split_into_chunks` at `max_chars=4000` with
`source_language="zh"`.

### 3.3 Source gate

Every chunk goes through `source_gate.source_gate_reason` with
`preprocess_translations.yaml` filters, math protection on, and
`source_language="zh"` injected. Without that injection the gate rejects
Chinese chunks as `low_english_latin_signal`, which is a harness artefact, not
a document property.

### 3.4 Judge

Model: `deepseek-4.1-flash` through the local gateway
(`http://127.0.0.1:33000/v1`, eight workers). The judge sees each chunk alone
and answers whether it is clean, translation-ready, free of furniture and
corruption, made of complete sentences, and gives a 1–5 score. All 120 chunks
were judged, including the ten the gate rejected, so the judge rates what the
arm produced, not only what the gate passed.

### 3.5 Metrics

- **overlap**: share of the digital arm's 12-character shingles that also occur
  in the OCR text (after whitespace and punctuation removal). It measures
  containment of digital content in OCR text, not correctness in either
  direction.
- chunk size: median and P90 characters, chunks under 100 and under 200
  characters, chunks at the 4,000-character cap;
- gate pass rate and reject reasons;
- judge rates and mean score.

## 4. Results

### 4.1 Per document

| Document | Arm | Raw chars | Cleaned | Paragraphs | Chunks | Gate pass | Median | P90 | At cap | Ends at sentence | Judge clean | Judge mean |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| dqkx (17p) | digital | 42,563 | 20,502 | 4 | 8 | 7 | 3,352 | 3,980 | 2 | 5/8 | 3/8 | 2.38 |
| dqkx (17p) | ocr | 46,736 | 23,525 | 32 | 32 | 29 | 590 | 985 | 0 | 27/32 | 26/32 | 3.97 |
| iclec (14p) | digital | 9,186 | 7,333 | 23 | 23 | 21 | 341 | 512 | 0 | 17/23 | 21/23 | 4.39 |
| iclec (14p) | ocr | 10,314 | 9,032 | 10 | 10 | 10 | 761 | 1,971 | 0 | 8/10 | 10/10 | 4.30 |
| 7012 (11p) | digital | 23,425 | 10,604 | 21 | 22 | 20 | 259 | 607 | 1 | 17/22 | 14/22 | 3.36 |
| 7012 (11p) | ocr | 23,081 | 9,391 | 25 | 25 | 23 | 329 | 823 | 0 | 22/25 | 21/25 | 4.00 |

Overlap of digital content in OCR text: dqkx **0.873**, iclec **0.987**, 7012
**0.698**. The 7012 figure is the lowest because its text layer emits many
English words one per line, and the OCR reading order around figures and the
two-column layout differs; it is not by itself evidence that OCR lost content.

### 4.2 Totals

| Arm | Chunks | Gate pass | Pass rate | Median chars | Chunks <100 | Chunks at cap |
|---|---|---|---|---|---|---|
| digital | 53 | 48 | 0.906 | 341 | 7 | 3 |
| ocr | 67 | 62 | 0.925 | 590 | 5 | 0 |

No chunk on either arm contained U+FFFD, private-use characters, a duplicate
of another chunk, or tripped the harness's table/furniture heuristics.

Gate rejects:

- digital: 4 × `low_english_latin_signal` (English titles/abstracts), 1 ×
  `affiliation_like`;
- ocr: 4 × `low_english_latin_signal` (English titles/abstracts and one
  formula-only chunk), 1 × `markup_like` (a paragraph carrying `$$…$$` math).

### 4.3 Judge

All chunks, both arms:

| Arm | Judged | Clean | Translation-ready | Furniture | Corruption | Complete sentences | Mean score |
|---|---|---|---|---|---|---|---|
| digital | 53 | 38 (0.72) | 37 (0.70) | 13 | 7 | 36 (0.68) | 3.66 |
| ocr | 67 | 57 (0.85) | 57 (0.85) | 10 | 5 | 56 (0.84) | 4.03 |

Restricted to chunks the gate passed:

| Arm | Judged | Clean | Ready | Mean score |
|---|---|---|---|---|
| digital | 48 | 36 (0.75) | 36 (0.75) | 3.79 |
| ocr | 62 | 56 (0.90) | 56 (0.90) | 4.16 |

Gate-rejected chunks scored 2.40 mean on both arms (digital 2/5 clean, OCR
1/5), so the gate was catching dirt on both paths, not distorting the
comparison.

### 4.4 What separates the arms

**dqkx is the clearest digital failure.** Its text layer has few blank lines,
and the paragraph joiner merged page after page until the document became four
paragraphs. Two of the eight resulting chunks hit the 4,000-character cap, and
the splitter cut them mid-clause; only five of eight end at sentence
punctuation. The judge gave the digital arm 2.38, with verdicts such as "smashed
words, broken formulas, and truncated sentences". The OCR arm produced 32
layout blocks, kept 29 of 32 through the gate, and scored 3.97.

**iclec is the case where digital is already good.** The digital arm produced
23 short chunks, 21 of them gate-clean, and the judge preferred it slightly
(4.39 vs 4.30). The OCR arm packed the same article into 10 larger blocks, all
clean. More chunks did not mean better chunks here; the digital arm's paragraph
breaks were already close to the article's.

**7012 sits in between.** The digital text layer wraps one English word per
line and mixes figure captions into prose. The shared cleaner joined the
word-per-line runs and removed the captions, but 8 of 22 digital chunks are
under 200 characters, one hits the cap, and the judge marked 8 of 22 dirty;
mean 3.36. The OCR arm yielded 25 chunks, 23 gate-clean and 21 judge-clean,
mean 4.00. OCR still wins, but less decisively than on dqkx.

**Cost.** dots.ocr took 139 s, 56 s and 99 s for the three documents (42 pages),
about 7 s per page. The digital arm took 0.1 s per document. That is the price
of the quality gap, and it is the reason the production pipeline does not use
OCR on documents that already have a usable layer.

### 4.5 Against the 13 Chinese-data findings

The judge answers "is this good translation input". The audit that started this
work answers a different question: which of the 13 known Chinese-data defects
does the text carry. That comparison is deterministic, so it can be re-run
without paying for a judge, and it is the one that matters for ingestion —
every one of these defects survived into the shipped corpus before it was
filtered.

Method: `scripts/audit_ocr_vs_digital_issues.py` runs the shipped detectors
from `scripts/audit_translation_quality.py` over every chunk of both arms. The
chunk is passed as both `en` and `fa` (there is no translation in this
experiment), and only `source`/`pair` hits are counted, so no target-only issue
can be invented. `persian_hamza_omission` is therefore not evaluated. Two views:

- **raw** — page text joined and split at 4,000 characters with no cleaner.
  This is what ingestion receives today, because `pdf_ingester` calls
  `split_into_chunks` directly and never runs `reflow_line_breaks`.
- **clean** — the same shared cleaner and reflow the experiment applied.

Exposure is the share of characters sitting in chunks that carry the issue. It
is used instead of the row rate because the arms produce very different chunk
counts (the 7012 digital layer alone splits into 1,208 word-per-line chunks),
and a row rate would reward whichever arm produced more fragments. The
detectors are not independent: one chunk can carry several, so the exposure
column sums to more than 1 and is an index, not a share of the corpus.

**Raw**

| Issue | digital | OCR | digital rows | OCR rows | lower |
|---|---|---|---|---|---|
| `ocr_corruption` | 0.001 | 0.000 | 0.025 | 0.000 | OCR |
| `truncated_sentence` | 0.701 | 0.340 | 0.072 | 0.500 | OCR |
| `intra_word_linebreak` | 0.842 | 0.537 | 0.062 | 0.265 | OCR |
| `running_header_footer` | 0.611 | 0.255 | 0.022 | 0.114 | OCR |
| `publication_metadata` | 0.233 | 0.155 | 0.008 | 0.349 | OCR |
| `author_info` | 0.024 | 0.066 | 0.002 | 0.036 | digital |
| `reference_list` | 0.042 | 0.000 | 0.001 | 0.000 | OCR |
| `broken_table` | 0.049 | 0.025 | 0.004 | 0.006 | OCR |
| `figure_table_caption` | 0.255 | 0.370 | 0.042 | 0.199 | digital |
| `too_short` | 0.103 | 0.000 | 0.879 | 0.000 | OCR |
| `too_long_multi_topic` | 0.125 | 0.053 | 0.003 | 0.018 | OCR |
| `wrong_source_language` | 0.403 | 0.428 | 0.766 | 0.470 | digital |
| **sum** | **3.390** | **2.231** | | | |

OCR carries less of 9 of 12 source-side issues; digital less of 3.

**Clean**

| Issue | digital | OCR | digital rows | OCR rows | lower |
|---|---|---|---|---|---|
| `ocr_corruption` | 0.000 | 0.000 | 0.000 | 0.000 | tie |
| `truncated_sentence` | 0.364 | 0.251 | 0.264 | 0.164 | OCR |
| `intra_word_linebreak` | 0.231 | 0.296 | 0.226 | 0.254 | digital |
| `running_header_footer` | 0.127 | 0.000 | 0.057 | 0.000 | OCR |
| `publication_metadata` | 0.000 | 0.000 | 0.000 | 0.000 | tie |
| `author_info` | 0.014 | 0.000 | 0.019 | 0.000 | OCR |
| `reference_list` | 0.000 | 0.000 | 0.000 | 0.000 | tie |
| `broken_table` | 0.000 | 0.000 | 0.000 | 0.000 | tie |
| `figure_table_caption` | 0.217 | 0.104 | 0.075 | 0.075 | OCR |
| `too_short` | 0.000 | 0.000 | 0.019 | 0.000 | OCR |
| `too_long_multi_topic` | 0.000 | 0.125 | 0.000 | 0.045 | digital |
| `wrong_source_language` | 0.040 | 0.073 | 0.075 | 0.045 | digital |
| **sum** | **0.993** | **0.848** | | | |

After the cleaner: OCR lower on 5, digital lower on 3, 4 ties. The narrow
furniture/caption/short-pair/table ids are zero on both arms, which is expected
— the cleaner removes exactly what those four ids measure.

**The aggregate hides the per-document result.** Summed exposure per document:

| Document | Raw digital | Raw OCR | Clean digital | Clean OCR |
|---|---|---|---|---|
| dqkx (17p) | 4.447 | **2.014** | 1.272 | **0.905** |
| iclec (14p) | **1.502** | 2.007 | **0.244** | 0.610 |
| 7012 (11p) | **1.954** | 2.767 | 0.970 | **0.935** |

OCR's raw advantage is one document. On iclec and 7012 the digital arm has the
lower defect exposure. And the judge and the detectors disagree on 7012: the
judge scored OCR higher (4.00 vs 3.36) while the detectors penalize it, because
dots.ocr copies the running header into 18 of its 28 chunks (`running_header_footer`
0.867) and keeps page furniture the digital word-per-line layer had broken up.
The judge reads through repeated headers; the detectors do not.

**Reading each side's defects:**

- Digital's exposure is structural: `intra_word_linebreak` 0.842 and
  `truncated_sentence` 0.701 on dqkx are reflow and chunk-boundary artifacts,
  `too_short` 0.879 (row rate) is the word-per-line layer, and
  `publication_metadata` 0.233 is page furniture. These are exactly the defects
  the shipped cleaner and filters now fix, which is why the clean view drops
  digital's sum from 3.390 to 0.993.
- OCR's exposure is different in kind: repeated headers/footers, caption and
  author blocks merged into prose, and denser `truncated_sentence` on dqkx
  (0.340) from losing paragraph ends. A cleaner helps less, because the text was
  never line-wrapped in the first place.
- `wrong_source_language` is near a tie on characters (0.403 vs 0.428 raw) and
  the row rate is misleading: it fires when fewer than 30% of letters are Han
  on a chunk of at least 100 letters, so small Latin-heavy chunks (math,
  references, English abstracts) trip it. Digital's 1,208 tiny chunks inflate
  the row rate. Both arms carry the same foreign-language material; neither
  extractor removes it.

**Verdict.** OCR has the cleaner data in aggregate — 34% lower summed defect
exposure before the cleaner, 15% after — but the margin is one document wide and
it reverses on two of three. Neither raw arm is clean. The cleaner is a bigger
lever than the extractor: it removes 71% of digital's exposure and 62% of OCR's,
while the extractor choice moves the clean sum by 0.145. That is the reason
the plan is a per-document OCR trigger for structurally bad digital text, not
an OCR migration, and the reason the paragraph-structure signal comes first.

A 30-document follow-up (`EXPERIMENT_OCR_VS_DIGITAL_30DOCS_2026-12-19.md`)
confirms the ordering on a random sample: OCR is lower on 28 of 30 documents
before the cleaner (p < 0.001), but the cleaned difference is inside detector
noise (18 of 30, p = 0.36) and flips to digital once the reporting-only
`too_long_multi_topic` detector is excluded.

## 5. Limitations

- Three documents is a demonstration, not a distribution. The per-document
  results differ enough that a single mean would hide the shape of the result.
- The cleaner was developed while looking at these three documents. The rules
  are line-based and were kept general, but the table, heading and word-per-line
  fixes were prompted by these files, so a larger sample could still find a
  case where they over- or under-clean.
- The judge is one model (`deepseek-4.1-flash`), not a human panel, and it
  scored every chunk including gate rejects. Its rates are useful for ranking
  the arms, not as absolute quality.
- Overlap is a containment measure, not an accuracy measure. It cannot tell
  whether OCR added text that was not in the PDF.
- Tables and figure captions are removed on both arms, so this comparison says
  nothing about who extracts tables better.
- The OCR arm's Markdown headings, `<sup>/<sub>` tags and HTML tables were
  normalized before cleaning. That is a harness rule, and a production OCR path
  would need the same normalization before chunking.
- One run, no repeated OCR passes. dots.ocr output can vary with rendering and
  service version.
- The raw view in §4.5 joins pages and splits at the cap; production ingestion
  also runs `_split_with_sections` for reference/foreign-abstract sections and
  passes `block_starts`. That difference is small here (none of these three
  documents has a detected reference section) but the raw numbers are an
  approximation of production chunking, not a byte-for-byte replay.
- The 13 detectors were calibrated on exported rows, not on extraction output.
  They measure structure and furniture well; they are weaker at recognition
  errors, which is why `ocr_corruption` barely moves while the judge found 5
  corrupt OCR chunks.

## 6. Conclusion

On this sample, OCR text produced cleaner translation input than the embedded
text layer on two of three documents, and tied on the third. The gain is
largest exactly where the digital layer is weakest: dense Chinese pages with
no paragraph breaks, where reflow collapses a whole document into a few
multi-thousand-character paragraphs and the splitter has to cut them at the
cap. OCR's layout blocks keep paragraph-sized units, which is what the splitter
and the translator want.

The 13-detector comparison in §4.5 sharpens this. OCR carries less defect
exposure in aggregate, but the advantage is one document (dqkx) wide and the
digital arm is cleaner on the other two. What is unambiguous is that both raw
arms carry defects, and that the cleaner is the bigger lever: it takes digital
from 3.390 to 0.993 summed exposure and OCR from 2.231 to 0.848, moving the gap
from 1.159 to 0.145. So the ordering of the work is structural normalization
first, per-document OCR trigger second.

The result does not justify switching the pipeline to OCR by default. The
digital arm was already gate-clean on 48 of 53 chunks and judge-clean on 36 of
48 gate-passed chunks, at under a second per document against several minutes
for OCR. It does justify two follow-ups, both separate from this report:

1. use a paragraph-structure signal on the digital path (block or line-gap
   information) before declaring a dense document clean, instead of letting
   reflow produce cap-hitting paragraphs; and
2. treat a digital document whose cleaned text collapses to very few
   paragraphs per page as a candidate for OCR, not as a success.

## 7. Reproduction

```bash
KEY=$(ssh hrms@hrms-wsl 'grep -E "^LOCAL_DEEPSEEK_API_KEY=" \
  /mnt/g/Translator/projects/abaspour_test/zh_books_pipeline/.env | cut -d= -f2-')
OPENAI_API_KEY_1="$KEY" .venv-local/bin/python scripts/ocr_vs_digital_chunks.py \
  --pdfs /tmp/opencode/zhp_ocr_experiment/pdf/Interdisciplinary/dqkx.2022.292_W4400092262.pdf \
         /tmp/opencode/zhp_ocr_experiment/pdf/Energy/iclec.20240103_W4404164193.pdf \
         /tmp/opencode/zhp_ocr_experiment/pdf/航空航天/7012d16b9dc04cb68f0d8ba8bd6ebbdb.pdf \
  --out-dir scripts/out/ocr_vs_digital/run_20261219 \
  --base-url http://127.0.0.1:15005 \
  --selection "random seed 20261219 from 486 six-to-twenty-page Chinese documents with a normal text layer" \
  --judge --judge-per-doc 50 \
  --judge-model deepseek-4.1-flash --judge-base-url http://127.0.0.1:33000/v1
```

Raw artifacts (`chunks.jsonl`, `judge.jsonl`, per-document page caches) are
under `scripts/out/ocr_vs_digital/run_20261219/`, which is gitignored; the
summary is `summary.md` in the same directory. The three OCR arms are cached
there, so the judge can be re-run with `--reuse-extraction --judge` without
calling dots.ocr again.

The 13-finding comparison is a separate, judge-free pass over the same run:

```bash
.venv-local/bin/python scripts/audit_ocr_vs_digital_issues.py \
  --run-dir scripts/out/ocr_vs_digital/run_20261219
```
