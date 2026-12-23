"""Pure, deterministic protection of literal TeX spans."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import asdict, dataclass
from enum import Enum

from pylatexenc.latexwalker import (
    LatexEnvironmentNode,
    LatexMathNode,
    LatexWalker,
    LatexWalkerParseError,
)


class ProtectionMode(str, Enum):
    PLAIN = "plain"
    PROTECTED = "protected"


class ParseStatus(str, Enum):
    NONE = "none"
    PARSED = "parsed"
    MIXED = "mixed"
    DELIMITED_UNTRUSTED = "delimited_untrusted"


class SpanConfidence(str, Enum):
    PARSED = "parsed"
    CONFIDENT_DELIMITED = "confident_delimited"


@dataclass(frozen=True)
class SpanRecord:
    ordinal: int
    placeholder: str
    raw: str
    start: int
    end: int
    confidence: SpanConfidence


@dataclass(frozen=True)
class ManifestV1:
    version: int
    strategy: str
    source_sha256: str
    masked_sha256: str
    namespace: str
    parse_status: ParseStatus
    spans: tuple[SpanRecord, ...]

    def to_dict(self) -> dict[str, object]:
        """Return the manifest's JSON-compatible closed v1 shape."""
        return asdict(self)

    def to_json(self) -> str:
        """Serialize using the canonical Manifest v1 JSON encoding."""
        return json.dumps(
            self.to_dict(),
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
        )


@dataclass(frozen=True)
class MaskResult:
    mode: ProtectionMode
    masked_text: str
    manifest: ManifestV1 | None


@dataclass(frozen=True)
class ValidationResult:
    accepted: bool
    reason: str | None
    expected_count: int
    observed_count: int


class MathProtectionError(Exception):
    """Raised when a protected-domain operation violates its call contract."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class _DiscoveredSpan:
    raw: str
    start: int
    end: int
    confidence: SpanConfidence


_MATH_ENVIRONMENTS = (
    "equation",
    "equation*",
    "align",
    "align*",
    "gather",
    "gather*",
    "multline",
    "multline*",
)
_ENVIRONMENT_NAMES = "|".join(re.escape(name) for name in _MATH_ENVIRONMENTS)
_DELIMITED_TEX_RE = re.compile(
    rf"\\begin\{{(?P<environment>{_ENVIRONMENT_NAMES})\}}"
    rf"[\s\S]*?\\end\{{(?P=environment)\}}"
    r"|\\\[[\s\S]*?\\\]"
    r"|\\\([\s\S]*?\\\)"
    r"|\$\$[\s\S]*?\$\$"
    r"|(?<!\\)\$(?=\S)(?:\\.|[^\\$\n])+?\$(?!\w)"
)
_SINGLE_DOLLAR_MATH_SIGNAL_RE = re.compile(r"[A-Za-z\\_=+\-*/^<>]")
_PLACEHOLDER_TEMPLATE = "__QP_MATH_{namespace}_{ordinal:04d}__"
_PLACEHOLDER_RE = re.compile(r"__QP_MATH_[0-9a-f]{16}_[0-9]{4}__")
_PLACEHOLDER_PREFIX = "__QP_MATH_"
_PLACEHOLDER_SCAN_RE = re.compile(r"__QP_MATH_.{1,96}?__", re.DOTALL)
_HEX_16_RE = re.compile(r"[0-9a-f]{16}")
_HEX_64_RE = re.compile(r"[0-9a-f]{64}")
_WORD_RE = re.compile(r"\b\w+\b", re.UNICODE)
# Chinese has no inter-word spaces; count Han characters as words so a Chinese
# sentence beside an equation is not mistaken for a formula-only fragment.
_HAN_RE = re.compile(r"[\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF]")
_NAMESPACE_SEED = "qp-math-v1\0"


def _sha256(value: str) -> str:
    # PDF extraction can surface lone UTF-16 surrogates in an otherwise valid
    # Python string. Treat them as opaque bytes rather than normalizing or
    # dropping source data; JSON serialization escapes them separately.
    return hashlib.sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest()


def _is_numeric_single_dollar(candidate: str) -> bool:
    if not (candidate.startswith("$") and candidate.endswith("$")):
        return False
    if candidate.startswith("$$"):
        return False
    content = candidate[1:-1]
    return _SINGLE_DOLLAR_MATH_SIGNAL_RE.search(content) is None


def _is_display_raw(candidate: str) -> bool:
    """True for a span that fills its own line: ``$$…$$``, ``\\[…\\]``, an environment.

    These are the ones whose position in the paragraph carries meaning, so they
    are the ones the reorder rule still pins (see ``validate_protected``).
    """
    return candidate.startswith(("$$", "\\[", "\\begin{"))


def _is_parser_valid(candidate: str) -> bool:
    try:
        nodes, position, length = LatexWalker(
            candidate, tolerant_parsing=False
        ).get_latex_nodes()
    except (LatexWalkerParseError, IndexError):
        return False
    if position != 0 or length != len(candidate):
        return False
    math_nodes = [
        node
        for node in nodes
        if isinstance(node, LatexMathNode)
        or (
            isinstance(node, LatexEnvironmentNode)
            and node.environmentname in _MATH_ENVIRONMENTS
        )
    ]
    return (
        len(nodes) == 1
        and len(math_nodes) == 1
        and math_nodes[0].pos == 0
        and math_nodes[0].len == len(candidate)
    )


def _discover(raw_source: str) -> tuple[tuple[_DiscoveredSpan, ...], ParseStatus]:
    spans: list[_DiscoveredSpan] = []
    parsed_count = 0
    for match in _DELIMITED_TEX_RE.finditer(raw_source):
        candidate = match.group(0)
        if _is_numeric_single_dollar(candidate):
            continue
        confidence = (
            SpanConfidence.PARSED
            if _is_parser_valid(candidate)
            else SpanConfidence.CONFIDENT_DELIMITED
        )
        parsed_count += confidence is SpanConfidence.PARSED
        spans.append(
            _DiscoveredSpan(
                raw=candidate,
                start=match.start(),
                end=match.end(),
                confidence=confidence,
            )
        )

    if not spans:
        return (), ParseStatus.NONE
    if parsed_count == len(spans):
        return tuple(spans), ParseStatus.PARSED
    if parsed_count:
        return tuple(spans), ParseStatus.MIXED
    return tuple(spans), ParseStatus.DELIMITED_UNTRUSTED


def _choose_namespace(raw_source: str, span_count: int) -> str:
    counter: int | None = None
    while True:
        suffix = "" if counter is None else f"\0{counter}"
        namespace = _sha256(f"{_NAMESPACE_SEED}{raw_source}{suffix}")[:16]
        placeholders = (
            _PLACEHOLDER_TEMPLATE.format(namespace=namespace, ordinal=ordinal)
            for ordinal in range(span_count)
        )
        if all(placeholder not in raw_source for placeholder in placeholders):
            return namespace
        counter = 0 if counter is None else counter + 1


def mask(raw_source: str) -> MaskResult:
    """Replace selected raw TeX spans with deterministic unique placeholders."""
    if not isinstance(raw_source, str):
        raise TypeError("raw_source must be str")

    discovered, parse_status = _discover(raw_source)
    if not discovered:
        return MaskResult(
            mode=ProtectionMode.PLAIN,
            masked_text=raw_source,
            manifest=None,
        )

    namespace = _choose_namespace(raw_source, len(discovered))
    records = tuple(
        SpanRecord(
            ordinal=ordinal,
            placeholder=_PLACEHOLDER_TEMPLATE.format(
                namespace=namespace, ordinal=ordinal
            ),
            raw=span.raw,
            start=span.start,
            end=span.end,
            confidence=span.confidence,
        )
        for ordinal, span in enumerate(discovered)
    )
    masked_text = raw_source
    for record in reversed(records):
        masked_text = (
            masked_text[: record.start]
            + record.placeholder
            + masked_text[record.end :]
        )

    manifest = ManifestV1(
        version=1,
        strategy="literal_tex_v1",
        source_sha256=_sha256(raw_source),
        masked_sha256=_sha256(masked_text),
        namespace=namespace,
        parse_status=parse_status,
        spans=records,
    )
    return MaskResult(
        mode=ProtectionMode.PROTECTED,
        masked_text=masked_text,
        manifest=manifest,
    )


def _manifest_is_valid(manifest: object) -> bool:
    if not isinstance(manifest, ManifestV1):
        return False
    if (
        manifest.version != 1
        or manifest.strategy != "literal_tex_v1"
        or _HEX_64_RE.fullmatch(manifest.source_sha256) is None
        or _HEX_64_RE.fullmatch(manifest.masked_sha256) is None
        or _HEX_16_RE.fullmatch(manifest.namespace) is None
        or not isinstance(manifest.parse_status, ParseStatus)
        or manifest.parse_status is ParseStatus.NONE
        or not isinstance(manifest.spans, tuple)
        or not manifest.spans
    ):
        return False

    previous_end = -1
    for ordinal, span in enumerate(manifest.spans):
        expected_placeholder = _PLACEHOLDER_TEMPLATE.format(
            namespace=manifest.namespace, ordinal=ordinal
        )
        if (
            not isinstance(span, SpanRecord)
            or span.ordinal != ordinal
            or span.placeholder != expected_placeholder
            or not isinstance(span.raw, str)
            or not span.raw
            or not isinstance(span.start, int)
            or isinstance(span.start, bool)
            or not isinstance(span.end, int)
            or isinstance(span.end, bool)
            or span.start < 0
            or span.end <= span.start
            or span.end - span.start != len(span.raw)
            or span.start < previous_end
            or not isinstance(span.confidence, SpanConfidence)
        ):
            return False
        previous_end = span.end
    return True


def _rejection(
    reason: str, expected_count: int, observed_count: int
) -> ValidationResult:
    return ValidationResult(
        accepted=False,
        reason=reason,
        expected_count=expected_count,
        observed_count=observed_count,
    )


def _restored_text(candidate_fa: str, manifest: ManifestV1) -> str:
    restored = candidate_fa
    for span in manifest.spans:
        restored = restored.replace(span.placeholder, span.raw)
    return restored


def _discovered_raw_sequence(value: str) -> tuple[str, ...]:
    spans, _ = _discover(value)
    return tuple(span.raw for span in spans)


def _restoration_matches(
    restored: str, expected_raw: tuple[str, ...], allow_reorder: bool
) -> bool:
    """Compare restored raw spans to the manifest's, in source order by default.

    With ``allow_reorder`` the comparison is by occurrence instead: a translator
    that moves an inline placeholder has moved that same raw span to a new
    position in the sentence, and the guarantee that survives is one occurrence
    each. Order is only a proxy for "nothing was dropped, duplicated or
    invented", and the count and multiset checks above already prove that
    directly.
    """
    observed = _discovered_raw_sequence(restored)
    if observed == expected_raw:
        return True
    return allow_reorder and sorted(observed) == sorted(expected_raw)


def _display_slots_kept(
    observed: tuple[str, ...],
    expected: tuple[str, ...],
    manifest: ManifestV1,
) -> bool:
    """Whether every display placeholder is still where a display placeholder was.

    Compared position by position, so an inline placeholder may swap with another
    inline placeholder but nothing may move across a display construct: the
    candidate's display slots have to be the source's display slots.
    """
    display = {
        span.placeholder for span in manifest.spans if _is_display_raw(span.raw)
    }
    return [token in display for token in observed] == [
        token in display for token in expected
    ]


def validate_protected(
    candidate_fa: str,
    manifest: ManifestV1 | None,
    *,
    allow_reorder: bool = False,
) -> ValidationResult:
    """Validate a provider candidate against one immutable Manifest v1.

    ``allow_reorder`` lifts the order rule between *inline* placeholders: target
    word order may move a symbol within its sentence, and refusing that rejects
    correct translations. Display placeholders (``$$…$$``, ``\\[…\\]``, an
    environment) stay pinned: an inline placeholder may swap with another inline
    placeholder, but nothing may cross a display construct, because its position
    in the paragraph is meaningful. Every other rule still applies, so each
    placeholder must appear exactly once, unaltered, and restore to the span it
    was masked from.
    """
    if not isinstance(candidate_fa, str):
        raise TypeError("candidate_fa must be str")
    if manifest is None:
        return _rejection("manifest_missing", 0, 0)
    if not _manifest_is_valid(manifest):
        return _rejection("manifest_corrupt", 0, 0)

    expected = tuple(span.placeholder for span in manifest.spans)
    expected_set = set(expected)
    scanned = tuple(
        match.group(0) for match in _PLACEHOLDER_SCAN_RE.finditer(candidate_fa)
    )
    exact = tuple(token for token in scanned if _PLACEHOLDER_RE.fullmatch(token))
    observed_count = len(exact)
    if any(token not in expected_set for token in exact):
        return _rejection("placeholder_unknown", len(expected), observed_count)
    if (
        any(_PLACEHOLDER_RE.fullmatch(token) is None for token in scanned)
        or candidate_fa.count(_PLACEHOLDER_PREFIX) != len(scanned)
    ):
        return _rejection("placeholder_altered", len(expected), observed_count)

    counts = Counter(exact)
    if any(counts[token] == 0 for token in expected):
        return _rejection("placeholder_missing", len(expected), observed_count)
    if any(counts[token] > 1 for token in expected):
        return _rejection("placeholder_duplicate", len(expected), observed_count)
    if exact != expected and not (
        allow_reorder and _display_slots_kept(exact, expected, manifest)
    ):
        return _rejection("placeholder_reordered", len(expected), observed_count)

    without_placeholders = candidate_fa
    for token in expected:
        without_placeholders = without_placeholders.replace(token, "")
    target_spans, _ = _discover(without_placeholders)
    if target_spans:
        return _rejection("target_tex_invented", len(expected), observed_count)

    restored = _restored_text(candidate_fa, manifest)
    expected_raw = tuple(span.raw for span in manifest.spans)
    if not _restoration_matches(restored, expected_raw, allow_reorder):
        return _rejection("restoration_mismatch", len(expected), observed_count)
    return ValidationResult(
        accepted=True,
        reason=None,
        expected_count=len(expected),
        observed_count=observed_count,
    )


def restore(
    validated_candidate_fa: str,
    manifest: ManifestV1,
    *,
    allow_reorder: bool = False,
) -> str:
    """Restore exact raw spans after protected validation has succeeded."""
    result = validate_protected(
        validated_candidate_fa, manifest, allow_reorder=allow_reorder
    )
    if not result.accepted:
        raise MathProtectionError(result.reason or "restoration_mismatch")
    restored = _restored_text(validated_candidate_fa, manifest)
    expected_raw = tuple(span.raw for span in manifest.spans)
    if not _restoration_matches(restored, expected_raw, allow_reorder):
        raise MathProtectionError("restoration_mismatch")
    return restored


def validate_restored_candidate(
    raw_source: str, candidate_fa: str
) -> ValidationResult:
    """Validate a restored legacy candidate against current raw source math."""
    if not isinstance(raw_source, str):
        raise TypeError("raw_source must be str")
    if not isinstance(candidate_fa, str):
        raise TypeError("candidate_fa must be str")
    source_spans, _ = _discover(raw_source)
    if not source_spans:
        return ValidationResult(True, None, 0, 0)
    candidate_spans, _ = _discover(candidate_fa)
    expected = tuple(span.raw for span in source_spans)
    observed = tuple(span.raw for span in candidate_spans)
    if observed != expected:
        return _rejection(
            "legacy_raw_math_mismatch", len(expected), len(observed)
        )
    return ValidationResult(True, None, len(expected), len(observed))


def meaningful_prose_word_count(raw_source: str) -> int:
    """Count Unicode prose words after removing all discovered math spans."""
    if not isinstance(raw_source, str):
        raise TypeError("raw_source must be str")
    spans, _ = _discover(raw_source)
    prose = raw_source
    for span in reversed(spans):
        prose = prose[: span.start] + " " + prose[span.end :]
    han = len(_HAN_RE.findall(prose))
    if not han:
        return len(_WORD_RE.findall(prose))
    return han + len(_WORD_RE.findall(_HAN_RE.sub(" ", prose)))


def is_formula_only(raw_source: str, min_prose_words: int) -> bool:
    """Return whether math-bearing source falls below the prose threshold."""
    if (
        not isinstance(min_prose_words, int)
        or isinstance(min_prose_words, bool)
        or min_prose_words < 0
    ):
        raise ValueError("min_prose_words must be a nonnegative integer")
    spans, _ = _discover(raw_source)
    return bool(spans) and meaningful_prose_word_count(raw_source) < min_prose_words
