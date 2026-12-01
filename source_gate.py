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

import logging
import re
import threading

import preprocess_translations as pp
from math_protection import is_formula_only

logger = logging.getLogger("source_gate")

# lingua is an optional dependency. When it is not installed the
# foreign_language_filter rule silently disables itself (see _get_detector), so
# the gate still runs with all its script-ratio-based rules.
try:
    from lingua import Language, LanguageDetectorBuilder

    _LINGUA_IMPORT_ERROR = None
except Exception as _e:  # pragma: no cover - exercised only without the dep
    Language = None
    LanguageDetectorBuilder = None
    _LINGUA_IMPORT_ERROR = _e

# Rules this gate can decide from the English source alone.
GATE_REASONS = (
    "too_many_dois",
    "too_many_urls",
    "too_many_emails",
    "too_many_control_chars",
    "digit_dominated",
    "reference_like",
    "affiliation_like",
    "table_like",
    "markup_like",
    "short_boilerplate_only",
    "low_english_latin_signal",
    "non_english_language",
    "boilerplate",
    "toc_index",
    "ngram_repetition",
    "repeated_character_run",
    "math_only",
    "extraction_exploded",
)

# TOC / back-of-book index line: dotted leaders to a page number
# ("Nominal risk coefficients . . . . 177") or a trailing "term, 41".
# Chinese/Japanese TOCs use a "..." / "……" leader before the page number.
_TOC_INDEX_LINE_RE = re.compile(
    r"(?:\.\s*){2,}\s*\d+\s*$|(?:…\s*){2,}\s*\d+\s*$|,\s*\d+\s*$"
)



def _boilerplate_line_ratio(en, markers):
    """(marker_line_ratio, marker_line_count) for lowercase publisher/legal
    markers. Line-based so a stray copyright line inside real prose stays a small
    fraction (prose survives) while a pure stamp block scores ~1.0."""
    lines = [ln for ln in en.splitlines() if ln.strip()]
    if not lines:
        return 0.0, 0
    hits = sum(1 for ln in lines if any(m in ln.casefold() for m in markers))
    return hits / len(lines), hits


def _index_line_ratio(en):
    """(index_line_ratio, non_empty_line_count) for TOC/index detection."""
    lines = [ln.strip() for ln in en.splitlines() if ln.strip()]
    if not lines:
        return 0.0, 0
    hits = sum(1 for ln in lines if _TOC_INDEX_LINE_RE.search(ln))
    return hits / len(lines), len(lines)

# Built-once lingua detectors, keyed by the configured language set. Detection is
# thread-safe; only construction is guarded (the approver runs the gate across a
# thread pool).
_DETECTOR_LOCK = threading.Lock()
_DETECTOR_CACHE = {}
_LINGUA_WARNED = False


def _warn_once(msg, *args):
    global _LINGUA_WARNED
    if not _LINGUA_WARNED:
        logger.warning(msg, *args)
        _LINGUA_WARNED = True


def _get_detector(language_names):
    """Build (once) and cache a lingua detector for ``language_names``.

    Returns None — disabling the foreign-language rule — when lingua is
    unavailable, the config lists an unknown language, or the set is unusable
    (needs >=2 languages including English). Never raises.
    """
    if LanguageDetectorBuilder is None:
        _warn_once(
            "foreign_language_filter enabled but lingua-language-detector is not "
            "importable (%s); rule skipped",
            _LINGUA_IMPORT_ERROR,
        )
        return None

    key = tuple(sorted(str(n).strip().upper() for n in language_names))
    detector = _DETECTOR_CACHE.get(key)
    if detector is not None:
        return detector

    with _DETECTOR_LOCK:
        detector = _DETECTOR_CACHE.get(key)
        if detector is not None:
            return detector
        try:
            langs = [getattr(Language, name) for name in key]
        except AttributeError as e:
            _warn_once("Unknown lingua language in config: %s; rule skipped", e)
            return None
        if len(langs) < 2 or Language.ENGLISH not in langs:
            _warn_once(
                "foreign_language_filter needs >=2 languages including English; "
                "rule skipped"
            )
            return None
        detector = (
            LanguageDetectorBuilder.from_languages(*langs)
            .with_preloaded_language_models()
            .build()
        )
        _DETECTOR_CACHE[key] = detector
        return detector


def glyph_explosion_ratio(text):
    """Share of non-empty lines holding exactly one character.

    PyMuPDF `get_text("text")` on a PDF whose text layer places glyphs as
    individual spans emits one character per line ("S\\nt\\na\\nte"). Measured on
    production standards this ratio is 0.910-0.993, while documents that extract
    correctly sit at 0.00-0.19 — a wide, unambiguous separation.
    """
    lines = [line.strip() for line in (text or "").splitlines()]
    lines = [line for line in lines if line]
    if not lines:
        return 0.0
    return sum(1 for line in lines if len(line) == 1) / len(lines)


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

    # --- extraction integrity (glyph explosion) ---
    # Runs FIRST: shredded text is an extraction failure, not content, and it
    # defeats every other rule here (it is valid Latin script, tokenizes into
    # word-ish pieces, and lingua reads it as English). Dominance-based, so an
    # equation laid out one symbol per line beside prose is kept.
    if pp.is_enabled(cfg, "filters.extraction_integrity_filter"):
        lines = [line for line in (line.strip() for line in en.splitlines()) if line]
        if len(lines) >= int(
            pp.cfg_get(cfg, "filters.extraction_integrity_filter.min_lines", 4)
        ) and glyph_explosion_ratio(en) >= float(
            pp.cfg_get(
                cfg,
                "filters.extraction_integrity_filter.max_single_char_line_ratio",
                0.5,
            )
        ):
            return "extraction_exploded"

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
        max_email = int(pp.cfg_get(cfg, "filters.artifact_filter.max_email_count", 2))
        source_max_email = max_email // 2 if max_email > 1 else max_email
        if pp.count_pattern(pp.EMAIL_RE, en) > source_max_email:
            return "too_many_emails"

        max_c0 = int(
            pp.cfg_get(cfg, "filters.artifact_filter.max_c0_control_count", 50)
        )
        if max_c0 > 0 and len(pp.CORRUPT_C0_RE.findall(en)) >= max_c0:
            return "too_many_control_chars"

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

    # --- bibliography / reference list ---
    # Dominance-based, like the boilerplate and TOC rules. The question is not
    # "does this text cite things?" -- review prose cites in every paragraph --
    # but "IS this text a reference list?". Measured on the PDG Electroweak
    # review: body prose scores 0-1 bibliography entries per chunk, the
    # reference section 33-38. An absolute count of citations cannot separate
    # those (it rejected 45 of 64 chunks, of which 13 were the bibliography);
    # entry density can. Shared with the post-translation pass, one rule.
    reference_reason = pp.reject_references({"en": en}, cfg)
    if reference_reason:
        return reference_reason

    # --- publisher / legal boilerplate (standards) ---
    # Standards carry per-page license & copyright stamps ("COPYRIGHT PROTECTED
    # DOCUMENT", "All rights reserved", "iTeh STANDARD PREVIEW"). Reject only when
    # such lines DOMINATE the chunk, so a Foreword/scope paragraph that merely
    # contains one "© ISO 2009" line is kept (dominance, not a naive substring
    # drop). Config-driven markers + ratio.
    if pp.is_enabled(cfg, "filters.boilerplate_filter"):
        markers = [
            str(m).casefold()
            for m in pp.cfg_get(cfg, "filters.boilerplate_filter.markers", [])
        ]
        if markers:
            ratio, hits = _boilerplate_line_ratio(en, markers)
            if hits >= int(
                pp.cfg_get(cfg, "filters.boilerplate_filter.min_marker_lines", 1)
            ) and ratio >= float(
                pp.cfg_get(
                    cfg, "filters.boilerplate_filter.min_boilerplate_line_ratio", 0.5
                )
            ):
                return "boilerplate"

    # --- table-of-contents / back-of-book index ---
    # Navigation, not translatable prose: lines of "term/title ... <page>".
    # Dominance-based so a definition paragraph with one "(see item 10-5.1)"
    # reference is not mistaken for an index.
    if pp.is_enabled(cfg, "filters.toc_index_filter"):
        min_lines = int(pp.cfg_get(cfg, "filters.toc_index_filter.min_lines", 4))
        ratio, nlines = _index_line_ratio(en)
        if nlines >= min_lines and ratio >= float(
            pp.cfg_get(cfg, "filters.toc_index_filter.min_index_line_ratio", 0.6)
        ):
            return "toc_index"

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
        if not pp.source_script_ok(en, cfg):
            return "low_english_latin_signal"

    # --- foreign-language (non-English) source, lingua ---
    # Bilingual standards (ISO/IEC ship en-fr / en-de) defeat the Latin-ratio
    # check above: French and German are Latin-script, so their alphabet ratio
    # is high. lingua classifies the actual language and rejects chunks whose
    # dominant language is confidently not English. Guarded to longer chunks so
    # short headings / symbol strings (which lingua guesses poorly) are left to
    # the other rules. Optional dependency: the rule self-disables if absent.
    if pp.is_enabled(cfg, "filters.foreign_language_filter"):
        min_words = int(
            pp.cfg_get(cfg, "filters.foreign_language_filter.min_words", 5)
        )
        if pp.word_count(en) >= min_words:
            languages = pp.cfg_get(
                cfg,
                "filters.foreign_language_filter.languages",
                ["English", "French", "German", "Spanish", "Italian"],
            )
            detector = _get_detector(languages)
            if detector is not None:
                min_conf = float(
                    pp.cfg_get(
                        cfg, "filters.foreign_language_filter.min_confidence", 0.65
                    )
                )
                allowed_names = [
                    str(name).strip().upper()
                    for name in pp.cfg_get(
                        cfg, "filters.foreign_language_filter.allowed", ["English"]
                    )
                ]
                allowed_langs = {
                    getattr(Language, name)
                    for name in allowed_names
                    if hasattr(Language, name)
                }
                src_lang = str(
                    pp.cfg_get(cfg, "source_language", "")
                    or pp.cfg_get(cfg, "filters.language_validation.source_language", "")
                    or pp.cfg_get(cfg, "translate.source_language", "")
                ).strip().lower()

                if src_lang in ("ru", "russian"):
                    allowed_langs = {Language.RUSSIAN}
                elif src_lang in ("zh", "chinese", "zho", "cmn", "中文"):
                    # lingua mislabels Chinese chunks that quote Japanese or
                    # carry a Latin abstract as Japanese. Japanese documents are
                    # quarantined at document level by kana share instead, so the
                    # chunk gate must not second-guess it here.
                    allowed_langs = {Language.CHINESE, Language.JAPANESE}
                elif src_lang in ("en", "english"):
                    allowed_langs = {Language.ENGLISH}
                elif not allowed_langs:
                    allowed_langs = {Language.ENGLISH}

                ranked = detector.compute_language_confidence_values(en)
                if (
                    ranked
                    and ranked[0].language not in allowed_langs
                    and ranked[0].value >= min_conf
                ):
                    return "non_english_language"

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
