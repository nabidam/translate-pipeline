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
from bisect import bisect_left

import preprocess_translations as pp
from chunk_cache import cache_path, load_chunk_cache
from math_protection import is_formula_only

logger = logging.getLogger("source_gate")

# lingua is an optional dependency. When it is not installed the
# gate still runs its script-based rules, including the Chinese kana check.
try:
    from lingua import Language, LanguageDetectorBuilder

    _LINGUA_IMPORT_ERROR = None
except Exception as _e:  # pragma: no cover - exercised only without the dep
    Language = None
    LanguageDetectorBuilder = None
    _LINGUA_IMPORT_ERROR = _e


def source_pair_allowance(pair_limit):
    """Max occurrences of one artifact allowed in the source text.

    ``reject_artifacts`` in ``preprocess_translations.py`` counts the combined
    ``en + "\\n" + fa`` pair. A link, DOI or email kept verbatim appears once on
    each side, so a source count of ``n`` becomes ``2n`` downstream. To avoid
    approving a chunk the cleaner would discard after payment, the source
    ceiling is ``pair_limit // 2``. A pair limit of 1 (or 0) allows none: one
    kept occurrence already makes the combined count 2 > 1.
    """
    return max(0, int(pair_limit) // 2)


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
    "caption_only",
    "short_pair",
    "table_only",
    "furniture_dominated",
    "publication_metadata",
    "author_info",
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

    Returns None, skipping Lingua detection, when the package is
    unavailable, the config lists an unknown language, or the set is unusable
    (needs >=2 languages including English). Never raises.
    """
    if LanguageDetectorBuilder is None:
        _warn_once(
            "foreign_language_filter enabled but lingua-language-detector is not "
            "importable (%s); Lingua detection skipped",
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
            _warn_once("Unknown lingua language in config: %s; detection skipped", e)
            return None
        if len(langs) < 2 or Language.ENGLISH not in langs:
            _warn_once(
                "foreign_language_filter needs >=2 languages including English; "
                "Lingua detection skipped"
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


# Characters whose repetition is legitimate text rather than extraction junk:
# whitespace, punctuation, table/rule characters and bullets. A run of a CJK
# ideograph (or any other content character) this long is a font/CMap artifact;
# keeping it makes the whole paragraph fail the repeated-character gate.
_GLYPH_RUN_SAFE_CHARS = frozenset(
    " \t\r\n\u3000"
    "-—_=_.·…、,，。;；:：!！?？'\"“”‘’"
    "()（）[]【】{}<>《》|/\\*#•●○◇◆★☆"
    "~`^&%$@+"
)


def strip_repeated_glyph_runs(text, min_run=8):
    """Drop extraction-junk runs of one content character from ``text``.

    Some PDFs map a running header/footer glyph to an arbitrary CJK/Unicode
    character repeated dozens of times (e.g. ``櫁櫁櫁…``). The text is otherwise
    fine, but the run makes the whole chunk fail the repeated-character gate,
    so a usable book loses nearly every paragraph. Punctuation/rule characters
    are left alone (dotted TOC leaders, table rules, ellipses), and runs are
    matched per line because ``.`` does not cross newlines.
    """
    if not text:
        return text
    try:
        min_run = int(min_run)
    except (TypeError, ValueError):
        min_run = 8
    if min_run < 2:
        raise ValueError("min_run must be at least 2")
    pattern = re.compile(rf"(.)\1{{{min_run - 1},}}")
    return pattern.sub(
        lambda match: (
            "" if match.group(1) not in _GLYPH_RUN_SAFE_CHARS else match.group(0)
        ),
        text,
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


def _cached_reference_chunks(
    texts: list[str], cfg: dict, first_chunk: int, stop_chunk: int,
) -> dict[int, str]:
    """Recover reference fragments in a contiguous range without split metadata."""
    if stop_chunk - first_chunk < 2:
        return {}
    uncovered = texts[first_chunk:stop_chunk]
    if not all(isinstance(text, str) for text in uncovered):
        return {}
    chunks = [text.strip() for text in uncovered]
    starts = []
    offset = 0
    for chunk in chunks:
        starts.append(offset)
        offset += len(chunk) + 2  # Unrecorded boundaries may be paragraph breaks.

    rejected = {}
    for start, stop in pp.reference_sections("\n\n".join(chunks), cfg):
        first = bisect_left(starts, start)
        # Only reject chunks wholly inside the run. A chunk that also
        # contains body prose needs re-ingestion to isolate the references.
        for index in range(first, bisect_left(starts, stop, lo=first)):
            if chunks[index] and starts[index] + len(chunks[index]) <= stop:
                rejected[first_chunk + index] = "reference_like"
    return rejected


def load_gate_chunks(chunks_dir, document_id: int, cfg: dict | None) -> tuple[list[str], dict[int, str]]:
    """Load source text and evaluate each split section once for this cache read.

    Re-check recorded sections against current filters, and check the gaps
    between them for reference runs that newly meet the current thresholds.
    """
    cached = load_chunk_cache(cache_path(chunks_dir, document_id)).get(str(document_id))
    if cached is None:
        return [], {}
    if cfg is None:
        return cached.texts, {}

    scan_references = pp.source_language_of(cfg) in pp.ZH_SOURCE_ALIASES and pp.is_enabled(
        cfg, "filters.reference_filter"
    )
    section_rejections: dict[int, str] = {}
    uncovered_start = 0
    for section in cached.split_sections or ():
        if scan_references:
            section_rejections.update(
                _cached_reference_chunks(cached.texts, cfg, uncovered_start, section.start)
            )
        row = {"en": "".join(cached.texts[section.start:section.stop])}
        reason = pp.reject_references(row, cfg) or pp.reject_foreign_language(
            row, cfg, default_languages=pp.SOURCE_GATE_FOREIGN_LANGUAGE_BASELINE
        )
        if reason:
            section_rejections.update(dict.fromkeys(section, reason))
        uncovered_start = section.stop
    if scan_references:
        section_rejections.update(
            _cached_reference_chunks(cached.texts, cfg, uncovered_start, len(cached.texts))
        )
    return cached.texts, section_rejections


def source_gate_reason(
    en, cfg, *, math_protection_enabled=False, section_reason=None
):
    """EN-only deterministic gate. Returns a rejection reason or None (pass).

    Order roughly mirrors `preprocess_translations.py` so reason attribution is
    comparable. Pure function, no I/O, no dedup state.
    """
    for reason in _gate_reasons(
        en, cfg,
        math_protection_enabled=math_protection_enabled,
        section_reason=section_reason,
    ):
        return reason
    return None


def source_gate_rule_hits(
    en, cfg, *, math_protection_enabled=False, section_reason=None
):
    """Every rule that matches, in gate order (empty when the chunk passes).

    The production gate stops at the first match, so `source_gate_reason` never
    exposes the other rules a chunk breaks. A judged precision sample has to
    start from the flags of one specific rule, and the character share a rule
    removes is its *first*-hit share. Both read this. Measurement only: the
    worker calls `source_gate_reason`.
    """
    hits: list[str] = []
    for reason in _gate_reasons(
        en, cfg,
        math_protection_enabled=math_protection_enabled,
        section_reason=section_reason,
    ):
        # A chunk can trip two artifact ceilings that both attribute to the
        # reference rule; production returns one reason, so the list must not
        # count the same rule twice.
        if reason not in hits:
            hits.append(reason)
    return hits


def _gate_reasons(en, cfg, *, math_protection_enabled=False, section_reason=None):
    """The gate's rules in order, yielding every match.

    A generator so `source_gate_reason` keeps today's short-circuit cost: it
    takes the first value and abandons the rest, skipping the language and
    repetition scans a passed chunk never needed.
    """
    if en is None:
        return
    if section_reason:
        yield section_reason
        return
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
            yield "extraction_exploded"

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
                yield "math_only"
        else:
            spans, parse_status = pp.parse_math_spans(en)
            if (
                parse_status == "parsed"
                and spans
                and pp.prose_word_count(en) < min_prose_words
            ):
                yield "math_only"

    # A reference list legitimately carries several links, and the postprocess
    # counts URLs/DOIs only in the surviving pair, so its combined count can
    # differ from the source. Decide the reference rule first so such a chunk is
    # attributed to reference_like rather than an artifact ceiling.
    reference_reason = pp.reject_references({"en": en}, cfg)

    # --- artifact filters, source side only ---
    if pp.cfg_get(cfg, "filters.artifact_filter.enabled", True):
        max_doi = int(
            pp.cfg_get(
                cfg,
                "filters.artifact_filter.max_doi_count",
                pp.DEFAULT_MAX_DOI_COUNT,
            )
        )
        if pp.count_pattern(pp.DOI_RE, en) > source_pair_allowance(max_doi):
            yield reference_reason or "too_many_dois"
        max_url = int(
            pp.cfg_get(
                cfg,
                "filters.artifact_filter.max_url_count",
                pp.DEFAULT_MAX_URL_COUNT,
            )
        )
        if pp.count_pattern(pp.URL_RE, en) > source_pair_allowance(max_url):
            yield reference_reason or "too_many_urls"
        max_email = int(
            pp.cfg_get(
                cfg,
                "filters.artifact_filter.max_email_count",
                pp.DEFAULT_MAX_EMAIL_COUNT,
            )
        )
        if pp.count_pattern(pp.EMAIL_RE, en) > source_pair_allowance(max_email):
            yield reference_reason or "too_many_emails"

        max_c0 = int(
            pp.cfg_get(cfg, "filters.artifact_filter.max_c0_control_count", 50)
        )
        if max_c0 > 0 and len(pp.CORRUPT_C0_RE.findall(en)) >= max_c0:
            yield "too_many_control_chars"

        # Digit-ratio: carve out SHORT source. Short numeric strings are almost
        # always unit/measurement terms ("50mm", "1.5 kV") whose Persian target
        # adds the alphabetic content that keeps the pair valid downstream. We
        # cannot see that target pre-translation, so applying the digit rule to
        # short source produced ~all of this gate's false positives. Real
        # digit-dominated junk is long tables, which remain caught.
        if not short and pp.digit_ratio(en) > float(
            pp.cfg_get(cfg, "filters.artifact_filter.max_digit_ratio", 0.45)
        ):
            yield "digit_dominated"

        if pp.cfg_get(cfg, "filters.artifact_filter.reject_affiliation_like", True):
            lower_words = set(pp.token_words(en))
            keywords = set(
                pp.cfg_get(cfg, "filters.artifact_filter.affiliation_keywords", [])
            )
            if len(lower_words & keywords) >= 2 and pp.word_count(en) <= 30:
                yield "affiliation_like"

        if pp.cfg_get(cfg, "filters.artifact_filter.reject_table_like", True):
            lines = [line for line in en.splitlines() if line.strip()]
            if lines:
                table_lines = sum(
                    1 for line in lines if pp.TABLE_SEPARATORS_RE.search(line)
                )
                if table_lines / len(lines) > 0.50:
                    yield "table_like"

        if pp.cfg_get(cfg, "filters.artifact_filter.reject_mostly_markup", True):
            # Preprocess counts markup on en+fa; en-only is a subset (safe).
            if len(pp.MARKUP_RE.findall(en)) >= 3:
                yield "markup_like"

    # --- bibliography / reference list ---
    # Dominance-based, like the boilerplate and TOC rules. The question is not
    # "does this text cite things?" -- review prose cites in every paragraph --
    # but "IS this text a reference list?". Measured on the PDG Electroweak
    # review: body prose scores 0-1 bibliography entries per chunk, the
    # reference section 33-38. An absolute count of citations cannot separate
    # those (it rejected 45 of 64 chunks, of which 13 were the bibliography);
    # entry density can. Shared with the post-translation pass, one rule.
    if reference_reason:
        yield reference_reason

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
                yield "boilerplate"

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
            yield "toc_index"

    # --- short-text boilerplate, source side ---
    if short and pp.cfg_get(cfg, "filters.short_text_policy.enabled", True) and pp.cfg_get(
        cfg, "filters.short_text_policy.reject_boilerplate_only", True
    ):
        boilerplate = {
            pp.normalize_for_hash(term)
            for term in pp.cfg_get(cfg, "filters.artifact_filter.boilerplate_terms", [])
        }
        if pp.normalize_for_hash(en) in boilerplate:
            yield "short_boilerplate_only"

    # --- language signal, source side only ---
    if pp.is_enabled(cfg, "filters.language_validation"):
        if not pp.source_script_ok(en, cfg):
            yield "low_english_latin_signal"

    foreign_reason = pp.reject_foreign_language(
        {"en": en}, cfg, default_languages=pp.SOURCE_GATE_FOREIGN_LANGUAGE_BASELINE
    )
    if foreign_reason:
        yield foreign_reason

    # --- repetition, source side only ---
    if pp.is_enabled(cfg, "filters.repetition_filter"):
        max_run = int(pp.cfg_get(cfg, "filters.repetition_filter.max_repeated_char_run", 8))
        if re.search(pp.REPEATED_CHAR_RE_TEMPLATE.format(min_run=max_run), en):
            yield "repeated_character_run"
        ngram_size = int(pp.cfg_get(cfg, "filters.repetition_filter.ngram_size", 4))
        min_tokens = int(
            pp.cfg_get(cfg, "filters.repetition_filter.min_tokens_for_ngram_check", 12)
        )
        max_ngram = float(
            pp.cfg_get(cfg, "filters.repetition_filter.max_ngram_repetition_ratio", 0.35)
        )
        if pp.ngram_repetition_ratio(en, ngram_size, min_tokens) > max_ngram:
            yield "ngram_repetition"

    # --- chunk-local shapes the export cleaner already rejects ---------------
    # These run last so every reason the gate already produced keeps its
    # attribution: a rule here can only decide a chunk that passed every rule
    # above, which is exactly the chunk that used to be paid for and dropped at
    # export. Same predicates as `preprocess_translations.FILTERS`, new call
    # site, so the judged samples that shipped those rules transfer — and each
    # rule keeps its own `enabled` switch, so rollback is a config edit.
    #
    # Page furniture with nothing else left (issues 4, 5, 6): running heads,
    # printed page numbers, the DOI/ISSN/classification block, author and
    # affiliation lines. Only the "no content line at all" band ships, the one
    # a judged sample agreed on at 1.00; a title page, a name line or a
    # masthead above a paragraph all still pass.
    #
    # The export pass knows which lines repeat across the document; this gate is
    # a pure per-chunk function, so it classifies on pattern only. That makes it
    # strictly more conservative than export: a header the classifier has no
    # pattern for is content here and the chunk survives.
    if pp.is_enabled(cfg, "filters.furniture_dominated"):
        reason = pp.reject_furniture_dominated(
            {"en": en, "_furniture": pp.furniture_stats(en)}, cfg
        )
        if reason:
            yield reason

    # Caption records (issue 9): the whole source is figure/table captions.
    # A caption line inside a body chunk is not this and stays.
    reason = pp.reject_caption_only({"en": en}, cfg)
    if reason:
        yield reason

    # Sources too thin to teach a translation (issue 10), measured in
    # characters rather than words: a whole Chinese clause is one whitespace
    # token, so the word floor never fires. Ten characters is the judged line;
    # a line that ends a sentence is prose and stays.
    reason = pp.reject_short_pair({"en": en}, cfg)
    if reason:
        yield reason

    # Flattened tables (issue 8): one cell per line and no prose line at all.
    # The broad table detector measured 0.70; this band — cells dominating and
    # a prose-line veto — is the one the judged sample agreed on (11/11).
    reason = pp.reject_table_only({"en": en}, cfg)
    if reason:
        yield reason

    # A publication masthead (issue 4) or an author block (issue 5) that also
    # carries a name line, which `furniture_dominated` keeps on purpose. Both
    # are whole-chunk, dominance-based and sentence-vetoed: prose that mentions
    # a DOI or an institution stays, a title page keeps its title.
    reason = pp.reject_publication_metadata({"en": en}, cfg)
    if reason:
        yield reason

    reason = pp.reject_author_info({"en": en}, cfg)
    if reason:
        yield reason


def en_dedup_hash(en):
    """Normalized hash of the English source for cross-shard dedup."""
    return pp.stable_hash(pp.normalize_for_hash(en or ""))
