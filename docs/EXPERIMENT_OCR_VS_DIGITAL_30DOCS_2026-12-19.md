# OCR versus digital text: 30 documents

**Date:** 2026-12-19
**Status:** measurement complete; no pipeline change
**Related:** `EXPERIMENT_OCR_VS_DIGITAL_2026-12-19.md` (3-document run),
`QUALITY_REVIEW_ZH_PAPERS_2026-12-16.md` (the 13 findings)

## 1. Question

The 3-document run found OCR text cleaner on two documents and tied on the
third, but the aggregate advantage came from one dense file. This run asks the
same question on a random 30-document sample, with the added per-document view
that the small sample could not support:

- does OCR carry less of the 13 audited defects than the digital layer, on a
  sample large enough to see the distribution?
- does the shared cleaner remove that difference, as it did on the first
  sample?
- which defects remain on each side after cleaning?

## 2. Sample

Selection frame: every `documents` row with `status = COMPLETED` and
`page_count` between 6 and 20 — **467 documents** in the instance database at
run time. The earlier report recorded 486 for the same query; the difference is
real (the table moved) and 467 is the frame this run actually sampled.

Draw: `random.seed(20261220)`, `random.sample` over the frame sorted by
`rel_path`, 30 documents. That is an independent draw from the 3-document run.

| Property | Value |
|---|---|
| Documents | 30 |
| Pages | 337 (mean 11.2, range 6–20) |
| Domains | Energy 14, Interdisciplinary 11, Aerospace 4, Computer Science 1 |
| PDFs copied to | `/tmp/opencode/zhp_ocr_experiment/pdf30/` |
| Selection list | `/tmp/opencode/zhp_ocr_experiment/selection30.txt` |

The domain mix is the frame's own skew, not a stratified choice. A stratified
draw would be the right instrument for estimating a corpus-wide rate; this run
is about whether the arm ordering holds outside one document.

## 3. Method

Identical to the 3-document run, which this report does not restate in full:

- **digital** arm: `pymupdf` page text, the ingester's `plain` shape;
- **ocr** arm: dots.ocr through the instance service (`127.0.0.1:50005`,
  SSH tunnel), `include_images=false`;
- both arms: same line-based cleaner, same reflow, same 4,000-character
  `split_into_chunks`, same `source_gate_reason` with `source_language=zh`
  injected;
- 13-finding pass: `scripts/audit_ocr_vs_digital_issues.py`, the shipped audit
  detectors, chunk passed as both `en` and `fa`, `source`/`pair` hits only.

Two changes from the 3-document run:

1. **No judge.** The question here is which defects each arm carries, and that
   is deterministic. A judge pass over ~1,100 chunks would add hours and cost
   and would answer the 3-document report's question again, not this one.
2. **Per-document exposure.** Added to the script as `--per-doc`, because the
   small sample showed that a char-weighted total can be one file's total.

Exposure is characters in flagged chunks divided by the arm's total characters.
The per-document table averages documents instead of characters, so a long
document does not dominate it. Both are reported.

## 4. Results

### 4.1 Raw text, before the cleaner

Digital 702 chunks / 599,739 chars; OCR 1,168 chunks / 642,576 chars.

| Issue | digital | OCR | digital rows | OCR rows | docs (digital/OCR) | lower |
|---|---|---|---|---|---|---|
| `ocr_corruption` | 0.028 | 0.012 | 0.011 | 0.003 | 4/30 vs 3/30 | OCR |
| `truncated_sentence` | 0.534 | 0.432 | 0.410 | 0.417 | 27/30 vs 29/30 | OCR |
| `intra_word_linebreak` | 0.961 | 0.600 | 0.709 | 0.314 | 30/30 vs 30/30 | OCR |
| `running_header_footer` | 0.789 | 0.589 | 0.504 | 0.307 | 30/30 vs 28/30 | OCR |
| `publication_metadata` | 0.228 | 0.200 | 0.113 | 0.229 | 24/30 vs 25/30 | OCR |
| `author_info` | 0.124 | 0.102 | 0.054 | 0.037 | 24/30 vs 23/30 | OCR |
| `reference_list` | 0.056 | 0.006 | 0.020 | 0.002 | 14/30 vs 2/30 | OCR |
| `broken_table` | 0.109 | 0.004 | 0.073 | 0.002 | 18/30 vs 2/30 | OCR |
| `figure_table_caption` | 0.173 | 0.172 | 0.118 | 0.077 | 17/30 vs 17/30 | OCR |
| `too_short` | 0.001 | 0.000 | 0.077 | 0.011 | 13/30 vs 7/30 | OCR |
| `too_long_multi_topic` | 0.278 | 0.020 | 0.134 | 0.007 | 23/30 vs 7/30 | OCR |
| `wrong_source_language` | 0.328 | 0.392 | 0.181 | 0.414 | 28/30 vs 29/30 | digital |
| **sum** | **3.608** | **2.528** | | | | |

Char-weighted sum of exposure: digital **3.608**, OCR **2.528** — OCR is 30%
lower. OCR is lower on 11 of the 12 source-side issues; digital is lower only on
`wrong_source_language`, and that one is close (0.328 vs 0.392).

Per document: **OCR lower on 28 of 30**. Mean difference (digital − OCR) 1.089,
median 1.259, range −0.883 to 2.356. A two-sided sign test on 28/2 gives
p < 0.001. 27 of 30 documents favour OCR by more than 0.2 exposure; on the two
that favour digital the margin is under 0.9.

The raw gap is what a corpus without normalization looks like: the digital layer
keeps hard line breaks (`intra_word_linebreak` 0.961), page headers and footers
(`running_header_footer` 0.789), and pipe-table/reference scaffolding
(`broken_table` 0.109 vs 0.004, `reference_list` 0.056 vs 0.006). dots.ocr emits
prose blocks, so it does not carry those.

This is the comparison that matches production today: `pdf_ingester` calls
`split_into_chunks` directly and never reflows. On that path OCR is the cleaner
input by a wide and consistent margin.

### 4.2 Cleaned text, the comparison that matters for the plan

Digital 375 chunks / 407,002 chars; OCR 786 chunks / 395,976 chars.

| Issue | digital | OCR | digital rows | OCR rows | docs (digital/OCR) | lower |
|---|---|---|---|---|---|---|
| `ocr_corruption` | 0.042 | 0.003 | 0.016 | 0.001 | 2/30 vs 1/30 | OCR |
| `truncated_sentence` | 0.258 | 0.256 | 0.181 | 0.299 | 20/30 vs 26/30 | OCR |
| `intra_word_linebreak` | 0.121 | 0.172 | 0.088 | 0.090 | 16/30 vs 25/30 | digital |
| `running_header_footer` | 0.011 | 0.016 | 0.005 | 0.008 | 1/30 vs 1/30 | digital |
| `publication_metadata` | 0.014 | 0.092 | 0.013 | 0.179 | 3/30 vs 7/30 | digital |
| `author_info` | 0.039 | 0.018 | 0.019 | 0.005 | 7/30 vs 4/30 | OCR |
| `reference_list` | 0.000 | 0.000 | 0.000 | 0.000 | 0/30 vs 0/30 | tie |
| `broken_table` | 0.003 | 0.000 | 0.003 | 0.000 | 1/30 vs 0/30 | OCR |
| `figure_table_caption` | 0.060 | 0.026 | 0.032 | 0.014 | 9/30 vs 8/30 | OCR |
| `too_short` | 0.000 | 0.000 | 0.021 | 0.015 | 5/30 vs 8/30 | digital |
| `too_long_multi_topic` | 0.355 | 0.164 | 0.147 | 0.041 | 20/30 vs 18/30 | OCR |
| `wrong_source_language` | 0.193 | 0.237 | 0.109 | 0.267 | 22/30 vs 26/30 | digital |
| **sum** | **1.095** | **0.985** | | | | |

Char-weighted sum: digital **1.095**, OCR **0.985** — OCR 10% lower, down from
30%. Per document: **OCR lower on 18 of 30**, digital on 12. Mean difference
0.156, median 0.118. The sign test gives p = 0.36, i.e. the ordering is no
longer distinguishable from a coin flip at this sample size.

The cleaner removes most of the digital arm's raw exposure (3.608 → 1.095, −70%)
and less of OCR's (2.528 → 0.985, −61%), which is the expected shape: the
cleaner's rules are about line breaks and page furniture, and the digital layer
is where those live.

### 4.3 Sensitivity: the clean gap rests on one reporting-only detector

`too_long_multi_topic` contributes 0.355 of digital's 1.095 and 0.164 of OCR's
0.985, and its detector was measured at 0.10 precision in the audit — it is
reporting-only by decision, never a filter. Removing it flips the clean result:

| Basis | digital | OCR | delta | documents OCR lower |
|---|---|---|---|---|
| raw, all 12 issues | 3.446 | 2.357 | +1.089 | 28/30 |
| raw, excluding `too_long_multi_topic` | 3.165 | 2.339 | +0.826 | 27/30 |
| raw, excluding both reporting-only | 2.903 | 2.012 | +0.891 | 28/30 |
| clean, all 12 issues | 0.997 | 0.841 | +0.156 | 18/30 |
| clean, excluding `too_long_multi_topic` | 0.625 | 0.670 | −0.044 | 15/30 |
| clean, excluding both reporting-only | 0.476 | 0.501 | −0.025 | 16/30 |

(Per-document mean exposure, not char-weighted; the two reporting-only issues
are `too_long_multi_topic` and `wrong_source_language`.)

The raw verdict survives every exclusion. The clean verdict does not: once the
unreliable detector is out, digital is marginally lower and the per-document
split is 15/15. Whatever advantage OCR has after cleaning is inside the noise of
these detectors.

### 4.4 Gate and chunk shape

| Arm | Chunks | Gate pass | Median chars | P10 | P90 | Chunks <200 | At cap |
|---|---|---|---|---|---|---|---|
| digital | 375 | 326 (0.869) | 934 | 43 | 2,190 | 102 | 12 |
| OCR | 786 | 571 (0.726) | 223 | 157 | 1,390 | 250 | 1 |

OCR is rejected more often, and almost all of the difference is
`low_english_latin_signal`: 199 rejects on the OCR arm against 37 on digital.
That rule fires on Latin-heavy chunks (equations, references, English
abstracts); OCR produces more small blocks and therefore more of them. It is
the gate working, but it is also more dropped content and more chunks that need
review.

OCR also produces **twice as many chunks** (786 vs 375) at half the median size.
For a translation pipeline that is a real cost: prompt overhead and minimum
billing are per chunk.

OCR time: 3,892 s for 337 pages, about 11.5 s/page including service queueing.
Digital: about 1 s for all 30 documents.

## 5. Per document

| Document | Pages | Raw digital | Raw OCR | Clean digital | Clean OCR | lower (raw / clean) |
|---|---|---|---|---|---|---|
| `amag.v1i1.37_W4382655801` | 18 | 2.73 | 1.99 | 0.66 | 0.69 | OCR / digital |
| `dqkx.2022.173_W4400091913` | 10 | 4.24 | 1.88 | 0.84 | 0.87 | OCR / digital |
| `jrs.20232618_W4392860301` | 19 | 4.51 | 2.53 | 1.67 | 1.82 | OCR / digital |
| `jrs.20243510_W4399783874` | 14 | 4.45 | 3.03 | 1.48 | 1.32 | OCR / OCR |
| `0002002706_W7207756753` | 20 | 1.28 | 1.60 | 0.10 | 0.18 | digital / digital |
| `W7215210720_W7215210720` | 18 | 2.95 | 2.71 | 0.36 | 0.30 | OCR / OCR |
| `W7215240939_W7215240939` | 17 | 3.57 | 2.25 | 1.00 | 1.46 | OCR / digital |
| `W7215361489_W7215361489` | 15 | 2.51 | 2.33 | 0.28 | 0.44 | OCR / digital |
| `W7215630079_W7215630079` | 18 | 3.63 | 2.63 | 1.13 | 0.83 | OCR / OCR |
| `as.v7i5.2512_W7216344927` | 6 | 3.50 | 3.22 | 1.40 | 0.83 | OCR / OCR |
| `er.v7i10.5525_W7216431568` | 6 | 4.06 | 2.43 | 0.75 | 0.31 | OCR / OCR |
| `jem.v1n1.0159_W4404084307` | 6 | 3.85 | 2.67 | 0.96 | 0.71 | OCR / OCR |
| `jer.v2n4.0156_W4405216609` | 6 | 3.33 | 1.17 | 1.14 | 0.28 | OCR / OCR |
| `jer.v2n4.0201_W4405196699` | 6 | 3.49 | 2.45 | 1.60 | 1.73 | OCR / digital |
| `jscs.v4i5.13990_W7223475594` | 6 | 4.32 | 2.72 | 1.61 | 1.46 | OCR / OCR |
| `062641zhpxns_W4396521625` | 7 | 3.61 | 2.27 | 0.51 | 1.32 | OCR / digital |
| `W7144804527_W7144804527` | 7 | 2.58 | 1.38 | 0.44 | 0.17 | OCR / OCR |
| `W7144833269_W7144833269` | 15 | 1.34 | 2.22 | 0.01 | 0.01 | digital / OCR |
| `dqkx.2022.383_W4319083007` | 12 | 4.62 | 3.11 | 2.24 | 1.12 | OCR / OCR |
| `dqkx.2022.461_W4322099703` | 13 | 4.06 | 1.90 | 1.23 | 0.68 | OCR / OCR |
| `jer.v2n4.0122_W4405215361` | 7 | 3.55 | 1.93 | 0.99 | 1.08 | OCR / digital |
| `jerp.2022.2.6_W4287009092` | 6 | 1.53 | 1.21 | 0.08 | 0.23 | OCR / digital |
| `jig.210330_W4403245515` | 16 | 3.58 | 2.99 | 2.00 | 1.92 | OCR / OCR |
| `jlis.v1i1.707_W7225628038` | 13 | 3.24 | 1.25 | 0.90 | 0.31 | OCR / OCR |
| `jscs.v4i1.11444_W4396925204` | 6 | 3.43 | 1.99 | 1.09 | 0.63 | OCR / OCR |
| `tasr.2022.2.1_W4308437958` | 9 | 2.42 | 0.97 | 0.47 | 0.25 | OCR / OCR |
| `431c2eae294a4be99abcd7eb96adfdf7` | 13 | 3.71 | 3.28 | 0.99 | 1.53 | OCR / digital |
| `563686058f544db5a085d863aa6a6225` | 6 | 4.97 | 4.26 | 1.06 | 1.14 | OCR / digital |
| `e451f5902f434bb0a86b64e6c6efe7df` | 9 | 4.70 | 3.34 | 1.54 | 1.14 | OCR / OCR |
| `ab8f45824d164352b5a53eaebb680c23` | 13 | 3.63 | 3.00 | 1.39 | 0.48 | OCR / OCR |

The only document where digital wins in both views is `0002002706`: its digital
side is already clean after the cleaner (0.098 exposure) and dots.ocr repeats a
page header into 20 of its 25 blocks (`running_header_footer` 0.819 raw), which
survives cleaning as the remaining OCR exposure. `W7144833269` is a raw-only win
that reverses after cleaning (digital 0.011 vs OCR 0.009): its OCR output repeats
a header almost everywhere (`running_header_footer` 0.976) and truncates most
blocks (`truncated_sentence` 0.859), and the cleaner removes both.

This is the same pattern as iclec in the 3-document run, and it is the reason a
per-document trigger is the right shape rather than a corpus-wide switch.

## 6. What this changes

1. **The raw finding is now solid.** OCR is the cleaner raw text on 28 of 30
   documents, and the deficit it fixes is the one the audit measured in the
   shipped corpus: hard line breaks inside words and running headers/footers,
   both present in all 30 digital arms here.
2. **Normalization, not the extractor, is the decision.** Applying the cleaner
   takes the difference from 1.089 to 0.156 mean per-document exposure, and to
   zero once the reporting-only detector is excluded. Shipping reflow and the
   furniture/caption/table rules to the digital path captures most of what OCR
   offers.
3. **After cleaning, OCR is not better on this sample.** It is tied at best, at
   ~11.5 s/page against ~0.03 s/doc, twice the chunk count, and a lower gate
   pass rate. A corpus-wide OCR switch is not supported.
4. **The OCR case is structural, not typographic.** Its remaining weaknesses
   are page furniture (`publication_metadata` 0.092 vs 0.014), small blocks
   (`intra_word_linebreak` 0.172 vs 0.121), and boundary truncation
   (`truncated_sentence` row rate 0.299 vs 0.181). Those are fixable with the
   same furniture rules, not a reason to prefer digital.

The plan's ordering stands: ship the cleaner first, then use a
paragraph-structure signal to send only the structurally bad digital documents
to OCR.

## 7. Limitations

- 30 documents is better than 3, not a census. The clean-view difference is
  inside detector noise; the raw difference is not, but a corpus-wide rate
  estimate would need a stratified draw.
- The detectors were calibrated on exported rows. They measure structure and
  furniture well and recognition errors poorly: `ocr_corruption` moves by 0.03
  exposure between arms, and there is no judge here to check whether OCR's
  characters are right.
- No judge on this run means "cleaner" here means "fewer audited defects", not
  "better translation input". The 3-document run found the judge and the
  detectors disagreeing on 7012 (judge preferred OCR, detectors preferred
  digital because of repeated headers).
- The raw view joins pages and splits at 4,000 characters; production also runs
  `_split_with_sections`. That adds reference-section handling but no reflow, so
  the raw comparison holds; the exact chunk counts would differ.
- `low_english_latin_signal` rejects were not sampled. It is plausible that
  some OCR rejections are fragments the gate should keep (a short equation plus
  prose), which would make OCR's usable yield slightly better than 0.726.
- The cleaner is the experiment harness's, not production's. The whole plan
  depends on shipping it to the ingester; this run measures the harness version.

## 8. Reproduction

```bash
# selection (on the instance, against the instance database)
./.venv/bin/python - <<'PY'
import os, random
from sqlalchemy import create_engine, text
e = create_engine(os.environ["POSTGRES_URL"])
with e.connect() as c:
    rows = c.execute(text(
        "select rel_path, page_count, domain from documents "
        "where status='COMPLETED' and page_count between 6 and 20 "
        "order by rel_path")).all()
random.seed(20261220)
picked = sorted(random.sample(rows, 30))
with open("/tmp/zhp_sel30.tsv", "w") as fh:
    fh.write("".join(f"{p}\t{pg}\t{d}\n" for p, pg, d in picked))
PY

# digital pre-pass (fast; also proves every PDF extracts)
sed 's#^#/tmp/opencode/zhp_ocr_experiment/pdf30/#' \
  /tmp/opencode/zhp_ocr_experiment/selection30.txt \
  | xargs -d '\n' .venv-local/bin/python scripts/ocr_vs_digital_chunks.py \
      --out-dir scripts/out/ocr_vs_digital/run_20261220_30docs \
      --reuse-extraction --skip-ocr --selection "digital pre-pass" --pdfs

# OCR arm (resumable: per-document page caches are written as it goes)
sed 's#^#/tmp/opencode/zhp_ocr_experiment/pdf30/#' \
  /tmp/opencode/zhp_ocr_experiment/selection30.txt \
  | xargs -d '\n' .venv-local/bin/python scripts/ocr_vs_digital_chunks.py \
      --out-dir scripts/out/ocr_vs_digital/run_20261220_30docs \
      --reuse-extraction --base-url http://127.0.0.1:15005 \
      --selection "random seed 20261220 from 467 completed Chinese documents with 6-20 pages" \
      --pdfs

# 13-finding pass, both views and the per-document table
.venv-local/bin/python scripts/audit_ocr_vs_digital_issues.py \
  --run-dir scripts/out/ocr_vs_digital/run_20261220_30docs --per-doc
```

Raw artifacts are under `scripts/out/ocr_vs_digital/run_20261220_30docs/`
(gitignored): `summary.json`, `summary.md`, `chunks.jsonl`, and two
`<doc>.<arm>.pages.json` caches per document.
