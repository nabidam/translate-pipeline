"""Pluggable PDF text-extraction backends for the ingester.

The backend is selected by ``source.extractor`` in config:

  - ``plain``        PyMuPDF ``get_text("text")``. No dependency beyond pymupdf,
                     no model weights, fast. Linearizes multi-column / table
                     layout (see analysis/REPORT.md). **Default** — zero-risk.
  - ``pymupdf4llm``  Layout/table-aware Markdown via ``pymupdf4llm`` with
                     ``use_layout(False)`` (no Tesseract OCR). Light, offline,
                     no model weights. Tables become ``| ... |`` rows.
  - ``docling``      Docling ``DocumentConverter`` -> Markdown (TableFormer table
                     model). HEAVY: pulls torch + ~1-2 GB model weights, slow,
                     cold start. Intended to be validated on the production host,
                     with models prefetched to ``artifacts_path`` (see
                     ``docling-tools models download``). Never exercised on a dev
                     box by the test suite.

Both Markdown backends emit ``<sup>`` / ``<sub>`` / ``<u>`` tags for scientific
super/subscripts (e.g. "1 Bq = 1 s<sup>-1</sup>"). Those are unwrapped to their
inner text here so (a) the source_gate ``markup_like`` rule does not reject
otherwise-good scientific prose, and (b) the exponent still reaches translation.

Missing optional dependencies fail loudly at extract time with an actionable
message, so a mis-set ``source.extractor`` never silently degrades.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from itertools import accumulate

import pymupdf


@dataclass
class ExtractResult:
    text: str
    page_count: int
    is_markdown: bool
    page_starts: tuple[int, ...] = ()
    block_starts: tuple[int, ...] = ()


# Unwrap scientific super/subscript and underline tags, plus the highlight and
# strikethrough markers the layout backends emit, to their inner text. `mark`
# earns its place here for the same reason `sup` does: it is a rendering
# artifact, not content. pymupdf4llm wraps text it reads as highlighted in
# `<mark>`, and three tags in a chunk trip the gate's `markup_like` rule —
# measured discarding real prose across 10,678 chunks (~2.5 M characters) of the
# production books corpus, including plain theorem statements.
_SCI_TAG_RE = re.compile(r"</?(?:sup|sub|u|mark)>", re.IGNORECASE)
# Markdown strikethrough, always doubled. A single `~` is a real character in
# prose and maths ("~5", "~="), so only the paired marker is stripped.
_STRIKETHROUGH_RE = re.compile(r"~~")


def unwrap_sci_tags(md: str) -> str:
    return _STRIKETHROUGH_RE.sub("", _SCI_TAG_RE.sub("", md))


def _page_count(path: str) -> int:
    with pymupdf.open(path) as doc:
        return len(doc)


def _join_pages(pages: list[str], separator: str, *, is_markdown: bool) -> ExtractResult:
    starts = tuple(accumulate((len(page) + len(separator) for page in pages), initial=0))[:-1]
    return ExtractResult(separator.join(pages), len(pages), is_markdown, starts)


def extract_plain(path: str, *, include_block_starts: bool = False) -> ExtractResult:
    separator = "\n\n"
    pages = []
    block_starts: list[int] = []
    offset = 0
    with pymupdf.open(path) as doc:
        for page in doc:
            if include_block_starts:
                text_page = page.get_textpage(flags=pymupdf.TEXTFLAGS_TEXT)
                text = text_page.extractText()
                blocks = [block[4] for block in text_page.extractBLOCKS() if block[6] == 0]
                # Retain the original text. Use interior offsets only when the
                # block extraction maps exactly onto that text.
                if "".join(blocks) == text:
                    block_starts.extend(accumulate(map(len, blocks[:-1]), initial=offset))
                else:
                    block_starts.append(offset)
            else:
                text = page.get_text("text")
            pages.append(text)
            offset += len(text) + len(separator)
    result = _join_pages(pages, separator, is_markdown=False)
    result.block_starts = tuple(block_starts)
    return result


def extract_pymupdf4llm(path: str, **_options) -> ExtractResult:
    try:
        import pymupdf4llm
    except Exception as e:  # pragma: no cover - depends on env
        raise RuntimeError(
            "source.extractor='pymupdf4llm' but the pymupdf4llm package is not "
            f"importable ({e}). Install it or set source.extractor=plain."
        ) from e
    # Classic table-aware path; the 1.28 default use_layout(True) invokes
    # Tesseract OCR we neither need (born-digital PDFs) nor require installed.
    pymupdf4llm.use_layout(False)
    md_pages = pymupdf4llm.to_markdown(path, page_chunks=True, show_progress=False)
    return _join_pages([unwrap_sci_tags(page["text"]) for page in md_pages], "", is_markdown=True)


def extract_docling(path: str, artifacts_path=None, do_ocr=False, **_options) -> ExtractResult:
    try:
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.pipeline_options import PdfPipelineOptions
        from docling.document_converter import DocumentConverter, PdfFormatOption
    except Exception as e:  # pragma: no cover - heavy optional dep, prod-only
        raise RuntimeError(
            "source.extractor='docling' but the docling package is not importable "
            f"({e}). docling is heavy (torch + model weights) and is intended for "
            "the production host — install it and prefetch models there, or set "
            "source.extractor=plain."
        ) from e
    pipeline_options = PdfPipelineOptions(do_ocr=do_ocr)
    if artifacts_path:
        # Use locally prefetched weights (air-gapped / no download at runtime).
        pipeline_options.artifacts_path = artifacts_path
    converter = DocumentConverter(
        format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline_options)}
    )
    md = converter.convert(path).document.export_to_markdown()
    return ExtractResult(unwrap_sci_tags(md), _page_count(path), True)


_BACKENDS: dict[str, Callable[..., ExtractResult]] = {
    "plain": extract_plain,
    "pymupdf4llm": extract_pymupdf4llm,
    "docling": extract_docling,
}


def extract(path: str, backend: str = "plain", options: dict | None = None) -> ExtractResult:
    """Extract ``path`` with the named backend. Raises ValueError for unknown
    backends; RuntimeError (from the backend) when an optional dep is missing."""
    fn = _BACKENDS.get(backend)
    if fn is None:
        raise ValueError(
            f"Unknown source.extractor '{backend}' "
            f"(expected one of: {', '.join(_BACKENDS)})"
        )
    return fn(path, **(options or {}))
