# Code review: Chinese (zh→fa) pipeline support — round 21

**Disposition: PASS.** The Round 20 Medium finding is fixed: the source gate and
the post-translation cleaner now agree on URL, DOI and email ceilings, so a pair
the cleaner would discard is rejected before submission. The Round 20 Low
finding is a documented, accepted trade-off. No blocking finding was found.

Two documentation drifts introduced by the Round 20 commit are corrected in this
round, and one non-blocking reason-label difference is recorded below. The tree
is clean and the suite is green.

Reviewed `feat/chinese-support` at `a784ec6` (the Round 20 fix) and the
documentation touched by this round.

| File | Reviewed blob | File | Reviewed blob |
|---|---|---|---|
| `source_gate.py` | `6a3adffbcd` | `preprocess_translations.py` | `61dbcc6750` |
| `preprocess_translations.yaml` | `afd7d4e7a2` | `tests/test_source_math_gate.py` | `3f30070330` |
| `tests/test_chinese_ingestion.py` | `ae3f681256` | `README.md` | `971ccdb195` |

## Round 20 Medium — fixed

[`source_pair_allowance()`](../source_gate.py) returns `max(0, pair_limit // 2)`
and is used for URLs, DOIs and emails. The cleaner
[`reject_artifacts()`](../preprocess_translations.py) counts the combined
`en + "\n" + fa` pair. When the target preserves every source artifact, the gate
accepts exactly when the cleaner accepts:

| Pair limit | Source allowance | Source count | Gate | Cleaner (`2n`) |
|---:|---:|---:|---|---|
| 0 | 0 | 0 | pass | pass |
| 1 | 0 | 0 | pass | pass |
| 1 | 0 | 1 | reject | reject (2 > 1) |
| 2 | 1 | 1 | pass | pass (2 ≤ 2) |
| 2 | 1 | 2 | reject | reject (4 > 2) |
| 3 | 1 | 1 | pass | pass (2 ≤ 3) |
| 3 | 1 | 2 | reject | reject (4 > 3) |
| 4 | 2 | 2 | pass | pass (4 ≤ 4) |
| 4 | 2 | 3 | reject | reject (6 > 4) |

Exhaustive check over `pair_limit` 0–4 and source counts 0–6 found **no**
gate/cleaner disagreement when the target preserves the artifacts.

**Reproduction (default YAML, defaults 2):**

```
2 URLs kept : gate too_many_urls   cleaner too_many_urls
1 URL  kept : gate None            cleaner None
2 DOIs kept : gate too_many_dois   cleaner too_many_dois
1 DOI  kept : gate None            cleaner None
2 emails    : gate too_many_emails cleaner too_many_emails
1 email     : gate None            cleaner None
```

The Round 20 change also fixed a latent default bug: with a config that omitted
the keys, the cleaner's fallbacks were email 1 and DOI 1, so any single email or
DOI pair (`2 > 1`) was discarded after payment. Both modules now fall back to 2,
matching `preprocess_translations.yaml`.

## Round 20 Low — accepted

The fail-closed `max_target_han_span` bound is unchanged. Re-checked on the
current tree: a URL followed by ASCII `,`/`;` and a copied Han clause returns
`residual_han_in_target`; the space and full-width variants are also rejected;
the short IRI controls remain accepted. Percent-encoding a preserved literal
would re-hide the absorbed clause and reopen Round 19, so keeping the bound is
the correct fail-closed choice until a corpus can size the false-positive rate.

## Documentation corrected in this round

The Round 20 commit tightened the source ceilings without updating the
operator-facing text:

- [`docs/SOURCE_GATE_AND_PREPROCESS_CONFIG.md`](SOURCE_GATE_AND_PREPROCESS_CONFIG.md)
  still said "more than 2 DOIs/URLs"; the gate now rejects more than
  `max_doi_count // 2` / `max_url_count // 2` (1 at the default 2). The table now
  states the pair-ceiling rule and that `reference_like` is evaluated before the
  URL/DOI/email ceilings.
- [`preprocess_translations.yaml`](../preprocess_translations.yaml) commented only
  on email and DOI. It now says all three are pair ceilings and that the source
  allows half the configured count.

No behaviour changed; only comments and documentation.

## Non-blocking notes

1. **Reason label on a rejected bibliography.** A reference-like chunk with two
   URLs is rejected by the gate as `reference_like` but by the cleaner as
   `too_many_urls`, because `reject_artifacts()` still runs before
   `reject_references()` in the cleaner's `FILTERS` tuple. Both reject; the gate
   rejects before payment, so there is no paid discard and no data change — only
   the recorded drop reason differs. Confirmed with a three-entry bibliography
   carrying three links.
2. **Two-link data-availability statements** are now rejected before payment
   rather than after. This is the documented Round 20 trade-off, not a new
   finding. If the corpus shows these are common, raise `max_url_count` /
   `max_doi_count` to 4 (source allowance 2) and keep the same matrix.
3. **Target-side extra links** (1 source link, 2 in the target) can still be
   rejected after payment. A source-side gate cannot see the target; this is
   inherent, not a regression.

## Verification

- `UV_PROJECT_ENVIRONMENT=/tmp/opencode/qp-venv uv run --frozen pytest -q`
  → **768 passed, 8 skipped**.
- `tests/test_chinese_ingestion.py` → **192 passed**;
  `tests/test_source_math_gate.py` → **17 passed**.
- `git status --short` is clean after the round's documentation commit.
