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

## 6. Conclusion

On this sample, OCR text produced cleaner translation input than the embedded
text layer on two of three documents, and tied on the third. The gain is
largest exactly where the digital layer is weakest: dense Chinese pages with
no paragraph breaks, where reflow collapses a whole document into a few
multi-thousand-character paragraphs and the splitter has to cut them at the
cap. OCR's layout blocks keep paragraph-sized units, which is what the splitter
and the translator want.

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
