"""Pure, deterministic protection of literal TeX spans."""

from __future__ import annotations

import hashlib
import json
import re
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
    r"|(?<!\\)\$(?=\S)(?:\\.|[^$\n])+?\$(?!\w)"
)
_SINGLE_DOLLAR_MATH_SIGNAL_RE = re.compile(r"[A-Za-z\\_=+\-*/^<>]")
_PLACEHOLDER_TEMPLATE = "__QP_MATH_{namespace}_{ordinal:04d}__"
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
