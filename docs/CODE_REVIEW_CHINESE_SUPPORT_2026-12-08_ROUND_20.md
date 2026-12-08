# Code review: Chinese (zh→fa) pipeline support — round 20

**Disposition: Round 19's High finding is fixed; still not ready for an
unattended corpus run until the remaining cost/false-rejection cases are
measured.** The URL/Han bound behaves as designed, and the Round 19 regression
tests pass. One Medium accounting bug remains: the source gate and the
post-translation artifact filter disagree about how many URLs/DOIs a pair may
carry, so two-link chunks are approved, translated (paid), then discarded.

Reviewed `feat/chinese-support` at `442510c` plus the working-tree changes
below. `preprocess_translations.py` and `tests/test_chinese_ingestion.py` are
the post-Round-19 fix; the other blobs are unchanged since Round 19.

| File | Reviewed blob | File | Reviewed blob |
|---|---|---|---|
| `preprocess_translations.py` | `08d507351f` | `preprocess_translations.yaml` | `afd7d4e7a2` |
| `pdf_ingester.py` | `7d5cf1c9c9` | `extractors.py` | `c83d804ad2` |
| `chunk_cache.py` | `627a04b4dd` | `source_gate.py` | `57272bdced` |
| `worker_approver.py` | `e6732a460e` | `regate_approved_chunks.py` | `327068affd` |
| `reapprove_rejected_chunks.py` | `b685d809ed` | `README.md` | `971ccdb195` |
| `tests/test_chinese_ingestion.py` | `ae3f681256` | `tests/test_source_math_gate.py` | `66ef28ff8b` |

| Severity | Confirmed finding |
|---|---|
| Medium | [URL/DOI limits count source and target differently](#1-urldoi-limits-count-source-and-target-differently) |
| Low | [Long Chinese IRI paths are rejected after the translation is paid for](#2-long-chinese-iri-paths-are-rejected-after-the-translation-is-paid-for) |

## 1. URL/DOI limits count source and target differently

The [source gate](../source_gate.py#L292-L305) counts only the English side.
[`reject_artifacts()`](../preprocess_translations.py#L672-L691) counts
`en + "\n" + fa`. Emails already account for this: the gate divides the limit
by two (`max_email // 2`), so one email pair survives and two source emails are
rejected before payment. URLs and DOIs were not divided, so a source with **two**
distinct URLs or DOIs passes the gate (count is not `> 2`) and then fails
post-translation because the duplicated pair counts four.

The config even documents the intent for emails: "An email or DOI retained
verbatim in Persian appears once in each side of the pair." DOIs are named in
that comment, but their source limit was not halved.

**Reproduction:** use `ZH_PROSE`, append two links (or two DOIs), and return a
Persian target that keeps both.

| Pair | Source gate | Post-translation |
|---|---|---|
| 1 URL, kept | pass | **accepted** |
| 2 URLs, kept | pass | rejected `too_many_urls` |
| 1 DOI, kept | pass | **accepted** |
| 2 DOIs, kept | pass | rejected `too_many_dois` |
| 1 email, kept | pass | accepted |
| 2 emails, kept | rejected `too_many_emails` | — |

**Confirmed:** the two URL/DOI cases pass `source_gate_reason(en, cfg)` and are
rejected by `reject_artifacts()` on the finished pair — the same order the
daemon uses, so the Batch translation is already submitted/paid before the
discard. The email control is rejected by the gate before submission. A
data-availability sentence naming a data repository and a code repository is
ordinary academic content, so this is a paid false rejection, not a leak.

**Suggested fix:** mirror the email rule in the gate:
`source_max = max_count // 2 if max_count > 1 else max_count` for
`too_many_urls` and `too_many_dois`. If two links per source chunk should be
allowed, raise the pair totals to 4 and halve to 2, and say so in the YAML
comment. Add a test that a two-link source and its kept target agree between the
gate and the cleaner.

## 2. Long Chinese IRI paths are rejected after the translation is paid for

The Round 19 fix bounds the URL exemption at
[`max_target_han_span`](../preprocess_translations.py#L589-L599) and adds a
direct [target-URL scan](../preprocess_translations.py#L1307-L1311). That
closes the copied-clause hole, but it also rejects a genuine Chinese URL whose
path has more than 12 Han characters even when the model preserves it exactly.
The source gate cannot see this (the source URL is a valid literal), so the
chunk is translated before the postprocess rejects it.

**Reproduction:** the same 20-Han-character path the Round 19 report used is
rejected whether the target copies it byte-for-byte or changes one character;
percent-encoding the path passes. The short controls
(`https://data.example.org/试验记录` and
`https://data.example.org/archive,新闻;2021.html`) are still accepted by
[`test_bounded_chinese_iri_path_is_preserved_when_copied`](../tests/test_chinese_ingestion.py#L2426-L2440).

**Confirmed:** `pytest -q tests/test_chinese_ingestion.py` is **192 passed**;
the URL tests pin the boundary. No local corpus
(`/mnt/c/paper/chinese/downloads` still absent) to size how often real Chinese
journals use long Han paths.

**Suggested fix (only if the corpus shows long paths):** add a source-side
`url_han_prose` check that rejects an absorbed URL clause before payment, and
raise `max_target_han_span` only as far as the measured corpus needs. Without
that measurement, keep the fail-closed bound.

## Verification

- Round 19 repros re-run on the current tree: ASCII `,`/`;` no-space copied
  clauses are rejected `residual_han_in_target`; space and full-width controls
  rejected; the two bounded IRI controls accepted.
- `UV_PROJECT_ENVIRONMENT=/tmp/opencode/qp-venv uv run --frozen pytest -q`
  → **754 passed, 8 skipped** (192 Chinese ingestion cases).
- The Round 19 added tests were reviewed: they reject the unbounded URL cases,
  keep the legitimate short paths, and do not weaken the existing full-width
  URL-trailer test (`archive,新闻;2021.html` remains one URL).
- The Medium finding above is not zh-specific: both checks are
  language-agnostic, so the same two-link pair is approved and then rejected in
  the en/ru pipelines with the same YAML.
- Ruff 0.17.6 on the modified files still reports style-only diagnostics; no
  new correctness signal from the fix.

## Resolution (working tree, 2026-12-08)

Both findings are addressed in the working tree; nothing is committed or
pushed.

- **Medium.** `source_gate.source_pair_allowance(limit)` (`max(0, limit // 2)`)
  now derives the source ceiling for URLs, DOIs and emails from the pair limit
  that [`reject_artifacts()`](../preprocess_translations.py) applies to
  `en + "\n" + fa`. The gate and the cleaner agree on the 0/1/2-artifact cases:
  two URLs or two DOIs are rejected `too_many_urls` / `too_many_dois` before
  submission, and one is accepted by both. A bibliography is still attributed
  `reference_like` because the reference rule is evaluated before the artifact
  ceilings, so its link count cannot mask it.
  `preprocess_translations.DEFAULT_MAX_{URL,EMAIL,DOI}_COUNT = 2` are the
  fallback in both modules and match `preprocess_translations.yaml`; the cleaner
  previously defaulted email/doi to 1 while the gate used 2.
  [`tests/test_source_math_gate.py`](../tests/test_source_math_gate.py) adds 14
  cases: the allowance boundaries `(0,0)(1,0)(2,1)(3,1)(4,2)` and a 3×3
  gate-vs-cleaner agreement matrix for URL, DOI and email.
- **Low.** Kept the fail-closed `max_target_han_span` bound. RFC 3987 permits
  raw Unicode IRIs, but percent-encoding a preserved literal in the postprocess
  would re-hide an absorbed Han clause and reopen Round 19. A genuine long Han
  path and a copied clause after ASCII `,`/`;` are lexically identical
  (`_URL_BODY` accepts both), and `archive,新闻;2021.html` must stay one URL.
  With no corpus to measure real long-path frequency, raising the bound would
  invent a number.

**Verification:** `pytest -q` → **768 passed, 8 skipped** (192 Chinese ingestion
cases, 17 source-gate cases). A copied ASCII `,`/`;` clause still returns
`residual_han_in_target`; the space and full-width controls are rejected; the
short IRI controls remain accepted. The trade-off is explicit: a legitimate
chunk carrying two source links is now rejected before payment rather than
after.
