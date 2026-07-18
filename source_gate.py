"""Deterministic EN-only source gate.

Single source of truth for the source-side reject rules that can be decided from
the English text alone, BEFORE any translation or approval LLM call. Shared by:

- `worker_approver.py`  — reject junk chunks pre-translation (skip the LLM call).
- `dryrun_source_gate.py` — measure the gate against the full preprocess pass.

These are the high-precision subset of `preprocess_translations.py`'s filters
whose signal lives in the source and whose false-positive risk on real prose is
low. FA-dependent rules (person-name, source-copy, pair consistency, language-fa,
dedup-by-pair) deliberately stay in the post-translation pass.

Thresholds come from the same config paths as `preprocess_translations.yaml`, so
gate decisions line up with the downstream pass.
"""

import re

import preprocess_translations as pp
from math_protection import is_formula_only

# Rules this gate can decide from the English source alone.
GATE_REASONS = (
    "too_many_dois",
    "too_many_urls",
    "too_many_emails",
    "digit_dominated",
    "reference_like",
    "affiliation_like",
    "table_like",
    "markup_like",
    "short_boilerplate_only",
    "low_english_latin_signal",
    "ngram_repetition",
    "repeated_character_run",
    "math_only",
)


def en_is_short(en, cfg):
    """Approximate short-text detection from the source alone.

    The real pipeline uses is_short_pair(en, fa); pre-translation there is no fa,
    so a row is "short" when the English is short. Treating more rows as short
    selects the more lenient thresholds, which lowers false positives.
    """
    return pp.word_count(en) <= int(
        pp.cfg_get(cfg, "filters.short_text_policy.max_en_words", 3)
    )


def source_gate_reason(en, cfg, *, math_protection_enabled=False):
    """EN-only deterministic gate. Returns a rejection reason or None (pass).

    Order roughly mirrors `preprocess_translations.py` so reason attribution is
    comparable. Pure function, no I/O, no dedup state.
    """
    if en is None:
        return None
    short = en_is_short(en, cfg)

    if pp.is_enabled(cfg, "filters.math_policy") and pp.cfg_get(
        cfg, "filters.math_policy.reject_math_only", True
    ):
        min_prose_words = int(
            pp.cfg_get(cfg, "filters.math_policy.min_prose_words", 3)
        )
        if math_protection_enabled:
            # The enabled feature owns literal-TeX discovery, including
            # confidently delimited malformed TeX. Keep the legacy parser path
            # below for disabled rollbacks.
            if is_formula_only(en, min_prose_words):
                return "math_only"
        else:
            spans, parse_status = pp.parse_math_spans(en)
            if (
                parse_status == "parsed"
                and spans
                and pp.prose_word_count(en) < min_prose_words
            ):
                return "math_only"

    # --- artifact filters, source side only ---
    if pp.cfg_get(cfg, "filters.artifact_filter.enabled", True):
        if pp.count_pattern(pp.DOI_RE, en) > int(
            pp.cfg_get(cfg, "filters.artifact_filter.max_doi_count", 1)
        ):
            return "too_many_dois"
        if pp.count_pattern(pp.URL_RE, en) > int(
            pp.cfg_get(cfg, "filters.artifact_filter.max_url_count", 2)
        ):
            return "too_many_urls"
        if pp.count_pattern(pp.EMAIL_RE, en) > int(
            pp.cfg_get(cfg, "filters.artifact_filter.max_email_count", 1)
        ):
            return "too_many_emails"

        # Digit-ratio: carve out SHORT source. Short numeric strings are almost
        # always unit/measurement terms ("50mm", "1.5 kV") whose Persian target
        # adds the alphabetic content that keeps the pair valid downstream. We
        # cannot see that target pre-translation, so applying the digit rule to
        # short source produced ~all of this gate's false positives. Real
        # digit-dominated junk is long tables, which remain caught.
        if not short and pp.digit_ratio(en) > float(
            pp.cfg_get(cfg, "filters.artifact_filter.max_digit_ratio", 0.45)
        ):
            return "digit_dominated"

        if pp.cfg_get(cfg, "filters.artifact_filter.reject_reference_like", True):
            lower = en.casefold()
            reference_hits = len(
                re.findall(r"\[[0-9,\s-]+\]|\([A-Z][A-Za-z-]+,\s*\d{4}\)", en)
            )
            if lower.startswith(("references", "bibliography")) or reference_hits >= 3:
                return "reference_like"

        if pp.cfg_get(cfg, "filters.artifact_filter.reject_affiliation_like", True):
            lower_words = set(pp.token_words(en))
            keywords = set(
                pp.cfg_get(cfg, "filters.artifact_filter.affiliation_keywords", [])
            )
            if len(lower_words & keywords) >= 2 and pp.word_count(en) <= 30:
                return "affiliation_like"

        if pp.cfg_get(cfg, "filters.artifact_filter.reject_table_like", True):
            lines = [line for line in en.splitlines() if line.strip()]
            if lines:
                table_lines = sum(
                    1 for line in lines if pp.TABLE_SEPARATORS_RE.search(line)
                )
                if table_lines / len(lines) > 0.50:
                    return "table_like"

        if pp.cfg_get(cfg, "filters.artifact_filter.reject_mostly_markup", True):
            # Preprocess counts markup on en+fa; en-only is a subset (safe).
            if len(pp.MARKUP_RE.findall(en)) >= 3:
                return "markup_like"

    # --- short-text boilerplate, source side ---
    if short and pp.cfg_get(cfg, "filters.short_text_policy.enabled", True) and pp.cfg_get(
        cfg, "filters.short_text_policy.reject_boilerplate_only", True
    ):
        boilerplate = {
            pp.normalize_for_hash(term)
            for term in pp.cfg_get(cfg, "filters.artifact_filter.boilerplate_terms", [])
        }
        if pp.normalize_for_hash(en) in boilerplate:
            return "short_boilerplate_only"

    # --- language signal, source side only ---
    if pp.is_enabled(cfg, "filters.language_validation"):
        min_en = float(
            pp.cfg_get(
                cfg,
                "filters.language_validation.short_text_min_en_latin_ratio"
                if short
                else "filters.language_validation.min_en_latin_ratio",
                0.20 if short else 0.30,
            )
        )
        if pp.char_ratio(pp.LATIN_RE, en) < min_en:
            return "low_english_latin_signal"

    # --- repetition, source side only ---
    if pp.is_enabled(cfg, "filters.repetition_filter"):
        max_run = int(pp.cfg_get(cfg, "filters.repetition_filter.max_repeated_char_run", 8))
        if re.search(pp.REPEATED_CHAR_RE_TEMPLATE.format(min_run=max_run), en):
            return "repeated_character_run"
        ngram_size = int(pp.cfg_get(cfg, "filters.repetition_filter.ngram_size", 4))
        min_tokens = int(
            pp.cfg_get(cfg, "filters.repetition_filter.min_tokens_for_ngram_check", 12)
        )
        max_ngram = float(
            pp.cfg_get(cfg, "filters.repetition_filter.max_ngram_repetition_ratio", 0.35)
        )
        if pp.ngram_repetition_ratio(en, ngram_size, min_tokens) > max_ngram:
            return "ngram_repetition"

    return None


def en_dedup_hash(en):
    """Normalized hash of the English source for cross-shard dedup."""
    return pp.stable_hash(pp.normalize_for_hash(en or ""))
