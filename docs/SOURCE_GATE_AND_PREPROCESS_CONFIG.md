# Source gate and preprocess configuration reference

`source_gate.py` rejects clearly unsuitable English chunks before translation.
It reads shared thresholds from `preprocess_translations.yaml`.
`ARCHITECTURE.md` §19 explains the standards-specific rules, but this document is
the complete operator reference.

## Where the rules run

| Stage | Input | What happens | Result |
|---|---|---|---|
| Ingest packing | Markdown blocks | The ingester consults the gate as a packing hint. | Junk is isolated, never dropped. |
| Approval source gate | English only | `worker_approver.py` runs it before the approval LLM. | The first matching rule rejects the chunk. No LLM or translation call is made. |
| Optional LLM approval | English only | It runs only after the gate passes. | It may reject ambiguous content. |
| Postprocess | English and Persian pair | `preprocess_translations.py` cleans and checks completed translations. | A row passes only when every enabled check passes. |

The deterministic gate is controlled by
`config.yaml` → `translate.approval.source_gate.enabled`. It loads the file at
`translate.approval.source_gate.config`. The downstream cleaner reads the file at
`translate.postprocess.preprocess_config`. Both currently use
`preprocess_translations.yaml`.

Set a rule's `enabled` value to `false` to skip it. A source-gate decision returns
only one reason: the first matching rule in the order below.

## Source-gate rules

The gate reads English only. It does not use Persian-dependent checks, pair ratios,
or deduplication.

URL, DOI and email ceilings are **pair** ceilings: an artifact kept verbatim in
the Persian target appears once on each side, so the source may carry at most
half the configured value. A chunk that is both reference-like and over one of
those ceilings is reported as `reference_like`, because the reference rule is
evaluated first.

| Order | Reason | YAML controls | Simple meaning | How it is applied |
|---:|---|---|---|---|
| 1 | `extraction_exploded` | `filters.extraction_integrity_filter`: `enabled`, `min_lines`, `max_single_char_line_ratio` | The extractor made one normal character per line. | Reject with at least 4 non-empty lines when one-character lines are at least 50%. |
| 2 | `math_only` | `filters.math_policy`: `enabled`, `reject_math_only`, `min_prose_words` | The chunk is a formula with too little prose. | Reject detected math when fewer than 3 prose words remain. Math with explanatory prose passes. |
| 3 | `too_many_dois` | `filters.artifact_filter`: `enabled`, `max_doi_count` | There are too many DOI references. | Reject when English has more than `max_doi_count // 2` DOIs (1 at the default 2). |
| 4 | `too_many_urls` | `filters.artifact_filter`: `enabled`, `max_url_count` | There are too many web links. | Reject when English has more than `max_url_count // 2` URLs (1 at the default 2). |
| 5 | `too_many_emails` | `filters.artifact_filter`: `enabled`, `max_email_count` | There are too many email addresses. | Reject when English has more than `max_email_count // 2` emails (1 at the default 2). |
| 6 | `digit_dominated` | `filters.artifact_filter`: `enabled`, `max_digit_ratio` | Most visible characters are digits. | Reject a non-short chunk when its digit share is over 0.45. Short text is exempt so measurements such as `50 mm` survive. |
| 7 | `reference_like` | `filters.reference_filter`: `enabled`, `min_reference_entries`, `min_entry_density_per_1k`, `heading_only_max_words` | The chunk is a bibliography. | Reject a bare `references`/`bibliography` heading of 3 words or fewer, or at least 3 reference entries reaching 6 entries per 1000 characters. An entry is `[12] A. Author` or a line starting `Surname, I.` — a citation *mentioned* in a sentence is not an entry. |
| 8 | `affiliation_like` | `filters.artifact_filter`: `enabled`, `reject_affiliation_like`, `affiliation_keywords` | The chunk looks like an author affiliation. | Reject a chunk of 30 words or fewer with at least 2 configured affiliation words. |
| 9 | `table_like` | `filters.artifact_filter`: `enabled`, `reject_table_like` | The chunk is mostly table formatting. | Reject when over half of non-empty lines contain pipes, large spacing gaps, or repeated tabs. |
| 10 | `markup_like` | `filters.artifact_filter`: `enabled`, `reject_mostly_markup` | The chunk is mostly HTML or XML tags. | Reject when English contains at least 3 markup tags. |
| 11 | `boilerplate` | `filters.boilerplate_filter`: `enabled`, `min_marker_lines`, `min_boilerplate_line_ratio`, `markers` | The chunk is mostly publisher or legal boilerplate. | Reject when marker lines meet both limits: at least 1 line and at least 50% of non-empty lines. |
| 12 | `toc_index` | `filters.toc_index_filter`: `enabled`, `min_lines`, `min_index_line_ratio` | The chunk is a table of contents or index. | Reject when it has at least 4 non-empty lines and at least 60% look like `title ... 12` or `term, 12`. |
| 13 | `short_boilerplate_only` | `filters.short_text_policy`: `enabled`, `max_en_words`, `reject_boilerplate_only`; `filters.artifact_filter.boilerplate_terms` | A short chunk is only a configured heading. | A chunk is short at 3 English words or fewer. Reject it when normalized English exactly matches a boilerplate term. |
| 14 | `low_english_latin_signal` | `filters.language_validation`: `enabled`, `min_en_latin_ratio`, `short_text_min_en_latin_ratio` | The text has too little Latin script to be English prose. | Reject below 0.30 Latin share, or below 0.20 for short text. |
| 15 | `non_english_language` | `filters.foreign_language_filter`: `enabled`, `min_words`, `min_confidence`, `languages` | The source is confidently another language. | For at least 5 words, lingua compares the configured languages. Reject non-English at confidence 0.65 or above. English must be in the list. If lingua is unavailable or the list is invalid, this rule is skipped and a warning is logged. |
| 16 | `repeated_character_run` | `filters.repetition_filter`: `enabled`, `max_repeated_char_run` | A character repeats many times. | Reject a run of the same character at least 8 characters long. |
| 17 | `ngram_repetition` | `filters.repetition_filter`: `enabled`, `ngram_size`, `min_tokens_for_ngram_check`, `max_ngram_repetition_ratio` | The same phrase repeats too much. | With at least 12 tokens, reject when repeated 4-word sequences exceed 0.35 of all 4-word sequences. |
| 18 | `furniture_dominated` | `filters.furniture_dominated`: `enabled`, `max_share`, `max_content_chars`, `max_content_line_chars` | The chunk is page furniture with no content line left. | Reject when furniture lines are at least `max_share` of the characters, the remaining content is under `max_content_chars`, it opens no sentence, and no content line is longer than `max_content_line_chars` (0 at the default, so only a chunk with no content line at all). The gate has no document context, so it cannot see a line repeat across chunks; that only makes it stricter than postprocess. |
| 19 | `caption_only` | `filters.caption_only`: `enabled`, `max_chars` | The chunk is only figure or table captions. | Reject when every line opens with a caption marker (`图4`, `表 2`, `Fig. 3`, `Table 1`), the source is at most `max_chars`, and no line ends a sentence. |
| 20 | `short_pair` | `filters.short_pair`: `enabled`, `min_source_chars` | The source is too thin to teach a translation. | Reject when the source has fewer than `min_source_chars` non-space characters and no line ends a sentence. Characters, not words: one Chinese clause is one whitespace token. |
| 21 | `table_only` | `filters.table_only`: `enabled`, `min_cell_lines`, `min_cell_share` | The source is a flattened table and nothing else. | Reject when at most-16-character, digit-heavy lines that are not captions and not sentence-final reach `min_cell_lines` and `min_cell_share`, no line reads as prose, caption, heading, subfigure or path label, and no line is long or sentence-final. |
| 22 | `publication_metadata` | `filters.publication_metadata`: `enabled`, `max_chars`, `min_metadata_lines`, `min_metadata_share`, `max_content_line_chars` | The chunk is a publication masthead. | Reject when the source is at most `max_chars`, at least `min_metadata_lines` DOI/ISSN/ISBN/copyright/date/volume lines hold at least `min_metadata_share` of the characters, no author or affiliation line is present, and no other line ends a sentence or exceeds `max_content_line_chars` (a title keeps the chunk). |
| 23 | `author_info` | `filters.author_info`: `enabled`, `max_chars`, `min_author_lines`, `min_author_share` | The chunk is an author block. | Reject when the source is at most `max_chars`, at least `min_author_lines` author lines hold at least `min_author_share` of the characters, and at least one of them is author-specific (a contact, a correspondence or biography marker, or an affiliation carrying a postal code). No sentence veto: Chinese biographies end sentences. |

## `preprocess_translations.yaml` configuration

The source gate reads only the source-side settings above. It does **not** normalize
the chunk before checking it. Normalization and Persian-side checks run after
translation.

| YAML path | Current value | Used by | Simple meaning |
|---|---|---|---|
| `version` | `"0.1"` | Metadata | Configuration version label. |
| `input.fail_key` | `"__TRANSLATION_FAILED__"` | Postprocess | Reject a row containing this failure marker. |
| `input.require_valid_id` | `false` | Postprocess | Do not require the three-part pipeline ID format. |
| `input.default_domain` | `"unknown"` | Postprocess | Use this domain when input has none. |
| `output.directory`, `prefix`, `report_prefix`, `timestamp_format` | `.`, `preprocessed_translations`, `preprocess_report`, `%Y%m%d_%H%M%S` | Postprocess CLI | Name and place the cleaned CSV and its report. |
| `logging.progress.*` | enabled; 10,000 rows; 4 refreshes/sec; persistent; top 5 reasons | Postprocess CLI | Control progress output only. |
| `normalization.unicode.*` | enabled; `NFKC`; normalize Persian and invisible characters | Postprocess | Make Unicode and Persian characters consistent. |
| `normalization.whitespace.*` | enabled; collapse spaces; 1 blank line; strip lines | Postprocess | Make spacing and lines consistent. |
| `filters.required_fields` | enabled | Postprocess | Require ID, English, Persian, and domain values. |
| `filters.artifact_filter.*` | enabled; URL 2, email 1, DOI 2, digit ratio 0.45; reference, affiliation, table, markup checks enabled | Both | Reject technical debris. Postprocess uses both sides; the gate uses English and exempts short text from digit rejection. |
| `filters.language_validation.*` | enabled; EN 0.30 / short 0.20; FA 0.25 / short 0.20; swap check enabled | Both, partly | The gate checks English Latin signal. Postprocess also checks Persian script and language swaps. |
| `filters.foreign_language_filter.*` | enabled; 5 words; 0.65 confidence; English, French, German, Spanish, Italian | Gate only | Detect a non-English Latin-script source with lingua. |
| `filters.boilerplate_filter.*` | enabled; 1 line; 0.50 share; configured markers | Gate only | Reject a chunk dominated by legal or publisher marker lines. |
| `filters.extraction_integrity_filter.*` | enabled; 4 lines; 0.50 share | Gate only | Reject glyph-exploded extraction as a per-chunk backstop. |
| `filters.toc_index_filter.*` | enabled; 4 lines; 0.60 share | Gate only | Reject a chunk dominated by TOC or index lines. |
| `filters.length_filter.*` | enabled; EN 1–8,000 chars; FA 1–10,000 chars | Postprocess | Reject empty, too-short, or too-long completed pairs. |
| `filters.short_text_policy.*` | enabled; EN ≤3 words; FA ≤5 words; numeric, punctuation, boilerplate checks on; person-name check off; alpha ratio 0.50 | Both, partly | Apply extra short-text checks. The gate uses short boilerplate only; postprocess uses every listed check. |
| `filters.repetition_filter.*` | enabled; char run 8; duplicate lines 0.85; lines ≥3 words and ≥12 chars; 4-gram 0.35; 12 tokens | Both, partly | Detect damaged or repeated text. The gate checks English character runs and n-grams; postprocess also checks duplicate lines in both languages. |
| `filters.math_policy.*` | enabled; reject math-only; 3 prose words; exact spans required | Both | Keep math with prose. Reject formula-only text. Postprocess also rejects changed parsed TeX spans. |
| `filters.pair_consistency.*` | enabled; normal FA/EN 0.20–4.00; short 0.05–8.00; source copy 1.00 | Postprocess | Check that Persian has a plausible length and is not overly copied from English. |
| `deduplication.*` | enabled; by ID, exact pair, normalized pair | Postprocess | Keep only the first equivalent completed row. |

## Postprocess-only rules

The source gate cannot run these checks because they need a completed pair:
missing fields and failure markers; Persian-script signal; language swaps; length
limits; short numeric, punctuation, name, and low-letter cases; duplicate prose
lines; changed parsed math spans; pair length mismatch; source copied to target;
and deduplication.

Rules 18–23 are the export cleaner's own predicates, called from the gate as
well. They run last, so a chunk they reject had already passed every rule above
— the chunk that used to be approved, translated and dropped after the call was
paid for. The two stages read the same config block, so one `enabled` switch
turns a rule off in both places and they cannot disagree about a shape. The
`furniture_dominated` band is the exception: postprocess also knows which lines
repeat across the document, the gate is a pure per-chunk function by design, so
at the gate the rule sees less and can only reject a subset of what export
rejects.

## Safe tuning

1. Change one threshold or marker list in `preprocess_translations.yaml`.
2. Run a gate or postprocess analysis on representative documents.
3. Read rejected samples before deploying a stricter value.
4. Keep reason names stable because audits use them.

The gate is intentionally conservative. Uncertain content passes to optional
semantic approval or translation rather than being silently discarded.
