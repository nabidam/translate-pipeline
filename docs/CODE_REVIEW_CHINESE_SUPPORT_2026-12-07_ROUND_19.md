# Code review: Chinese (zh→fa) pipeline support — round 19

**Disposition: Still not ready for an unattended Chinese academic corpus run.**
The Round 18 fixes are present and their regression tests pass, but the Round 18
URL fix reopens the same failure it was meant to close. A URL followed directly
by ASCII punctuation now absorbs the adjacent Chinese clause, and a reply that
copies that text byte-for-byte is stored as `DONE` and kept by both cleaners.

Reviewed `feat/chinese-support` at `442510c` plus the working-tree changes
below. The tree is post-Round-18: every source file listed here was modified
after the Round 18 report was written.

| File | Reviewed blob | File | Reviewed blob |
|---|---|---|---|
| `preprocess_translations.py` | `e3cbb4cc6a` | `preprocess_translations.yaml` | `afd7d4e7a2` |
| `pdf_ingester.py` | `7d5cf1c9c9` | `extractors.py` | `c83d804ad2` |
| `chunk_cache.py` | `627a04b4dd` | `source_gate.py` | `57272bdced` |
| `worker_approver.py` | `e6732a460e` | `regate_approved_chunks.py` | `327068affd` |
| `reapprove_rejected_chunks.py` | `b685d809ed` | `README.md` | `971ccdb195` |
| `tests/test_chinese_ingestion.py` | `9a0e55b1d5` | `tests/test_source_math_gate.py` | `66ef28ff8b` |

| Severity | Confirmed finding |
|---|---|
| High | [URL body absorbs Han prose after ASCII punctuation](#1-url-body-absorbs-han-prose-after-ascii-punctuation) |

## 1. URL body absorbs Han prose after ASCII punctuation

[`_URL_BODY`](../preprocess_translations.py#L187-L192) is
`[\w.~:/?#@!$&'*+,;=%\-]*`. Python `\w` matches Han, so a URL followed
*without whitespace* by any of these characters and then a Chinese clause is
matched as one URL token. [`_normalize_pair_parts()`](../preprocess_translations.py#L421-L440)
only peels back the **full-width** delimiters in
[`_URL_WIDTH_FOLD_DELIMITERS`](../preprocess_translations.py#L193), and
[`_separate_url_delimiter()`](../preprocess_translations.py#L787-L790) uses the
same set. The ASCII forms are never split off.

When the source and the target carry the same token, the
[preserved-literal exemption](../preprocess_translations.py#L601-L615) blanks
the whole URL-plus-clause in `_zh_prose`. The
[residual-Han gate](../preprocess_translations.py#L1283-L1310) therefore cannot
see the copied Chinese. This is the Round 18 §4 reproduction A, now passing
instead of being rejected.

**Reproduction A (Round 18 case):** Include the following in a Chinese
paragraph and copy it byte-for-byte into the Persian reply.

```text
https://data.example.org/archive,国家能源局区域可再生能源电力消纳监测平台
```

**Confirmed:** the composite this time is accepted end-to-end.

| Source / target after the URL | Result |
|---|---|
| `,国家能源局区域可再生能源电力消纳监测平台` (no space) | **accepted** `(1, {})` |
| `, 国家能源局区域可再生能源电力消纳监测平台` (space) | rejected `residual_han_in_target` |
| `，国家能源局区域可再生能源电力消纳监测平台` (full width) | rejected `residual_han_in_target` |
| no URL, same clause | rejected `residual_han_in_target` |

- `_INLINE_URL_RE.findall` returns the **entire** 20-Han-character clause as
  part of the URL. The configured `max_target_han_span` is 12.
- `canonicalize_row` reduces the source prose to `本研究比较三种模型。平台见  。`
  and the target prose to `… نشانی  。`; the clause disappears from both
  sides of `_zh_prose`.
- All ten filters pass. The same delimiter behavior holds for every ASCII
  punctuation character in `_URL_BODY`: `, ; : ? & ! / . - #` all swallow a
  following Han run when no space separates them.

**Regression note:** the committed `442510c` pattern omitted commas and
semicolons, so the Round 18 case was rejected (fail-closed). The new wider
pattern fails open on the exact case the Round 18 report used as its proof.
The checked-in
[`test_newspaper_url_stops_before_fullwidth_prose_delimiters`](../tests/test_chinese_ingestion.py#L2383-L2397)
asserts that ASCII `,`/`;` stay *inside* a URL (`archive,新闻;2021.html`) and
that full-width `，；（）` end it; it has no case where ASCII punctuation is
followed by a Chinese clause, so the fail-open path is unpinned.

**Suggested fix:** A delimiter-only split is not safe: the checked-in
[`test_newspaper_url_stops_before_fullwidth_prose_delimiters`](../tests/test_chinese_ingestion.py#L2383-L2397)
requires `www.example.org/archive,新闻;2021.html` to stay one URL, and that is
syntactically indistinguishable from a comma followed by prose. Bound the
exemption instead: when a preserved URL literal carries a Han run longer than
`max_target_han_span`/`max_target_han_name_chars`, stop treating the literal as
translated-free and let the residual-Han check see that run (failing closed for
unusually long Han paths). Add ASCII-comma/semicolon variants to the existing
parameterized URL-trailer test so the boundary is pinned.

## Round 18 follow-up and verification

- Replayed the Round 18 cases on the current tree: width-folded TeX now reports
  `math_spans_changed`; the acronym-hidden Han case now reports
  `residual_han_in_target`; `archive(新闻).html` in the online-newspaper
  bibliography now counts three entries and is rejected; the running header
  with `第12卷 47` and the spaced appendix heading behave as fixed. The
  empty-`split_sections` re-gate case is covered by
  [`load_gate_chunks()`](../source_gate.py#L199-L237), which now scans
  uncovered adjacent chunks unconditionally.
- The new URL finding above is a regression of Round 18 §4 reproduction A, not
  a new failure mode.
- `UV_PROJECT_ENVIRONMENT=/tmp/opencode/qp-venv uv run --frozen pytest -q`
  → **748 passed, 8 skipped** (186 Chinese ingestion cases). The repository
  `.venv/bin/python` symlink points at a missing `/home/dev/...` interpreter,
  so a fresh environment was used.
- Ruff 0.17.6 on the modified Python files reports 27 style-only diagnostics
  (line length, `SIM102`, import order, one pre-existing `S110`). The project
  pins no Ruff version, so this is not a new-code correctness signal.
- `/mnt/c/paper/chinese/downloads` is still unavailable. The probes establish
  the failure mode; its prevalence in the live corpus is unmeasured.

## Resolution (working tree, 2026-12-07)

The High finding is fixed in the working tree; nothing is committed.

- `preprocess_translations.py`: a preserved URL literal is now exempted from
  `_zh_prose` only while its total Han count is within
  `filters.language_validation.max_target_han_span` (default 12). A longer Han
  run stays in `_zh_prose`, and `_zh_target_has_residual_han()` also scans
  inline URL matches directly, so a run split by `&`/`#` cannot hide.
- `tests/test_chinese_ingestion.py`: added ASCII `,`/`;` no-space regression
  cases, the space/full-width controls, and a bounded-IRI-path control; the old
  "preserved long Chinese URL" expectation now asserts rejection
  (`test_postprocess_rejects_unbounded_chinese_url_paths`).
- Delimiter handling is unchanged, so `archive,新闻;2021.html` still parses as
  one URL and is accepted when copied.
- `pytest -q`: **754 passed, 8 skipped** (was 748).

**Fail-closed trade-off:** a real Chinese URL whose path carries more than 12
Han characters is now rejected even when copied correctly. No corpus is
available locally to size that false-positive rate; lower the impact by raising
`max_target_han_span` only if the corpus shows legitimate long paths.
