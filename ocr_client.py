"""Client for the dots.ocr HTTP service (scanned-PDF OCR fallback).

The service (see its ``/docs``) exposes ``POST /ocr/stream``: one multipart
upload (field ``file``), NDJSON lines back — one ``meta`` line, one ``page``
line per source page as each finishes, then ``done`` or ``error``. Each page's
``ocr_result`` is a list of layout blocks ``{"bbox": [x1, y1, x2, y2],
"category": ..., "text": ...}`` (categories seen in the wild: Text, Title,
Section-header, Page-header, Page-footer, Formula, Picture, Table); formulas
come back as LaTeX, ``Picture`` blocks carry a base64 data URL instead of
text. If the model emits invalid JSON the field is the raw model text.

Only the text is consumed here: blocks are sorted by ``(y1, x1)`` (reading
order on single-column pages, left-then-right on same-line regions) and
joined; pages are joined the same way ``extract_plain`` does, so OCR output
flows through the ingester's plain-text path unchanged. Page images are
never requested (``include_images=false``) — they dominate response size.
Note: that query param only suppresses the *page-level* rendered image
(``image_base64``); the structured output still contains inline ``Picture``
layout blocks whose ``text`` is a base64 data URL. Those are dropped in
``_page_text`` — ingesting them as text would dilute document-level
character-ratio checks (the base64 alphabet is ~80% "Latin") and poison
downstream chunks.

The read timeout is a PER-LINE gap bound (httpx applies it per socket read
while streaming), not a whole-document bound: a 500-page scan keeps the
connection alive as long as pages keep arriving.

Any httpx transport failure (connection refusal, upload write error,
mid-stream read timeout or socket drop) is surfaced as ``OcrError`` with
the cause chained, so callers handle one exception type; an interrupted
stream never yields a partial result.
"""

import json
import os

import httpx

__all__ = ["OcrError", "ocr_pdf"]


class OcrError(Exception):
    """The OCR service rejected the upload, errored mid-stream, or was
    unreachable. The ingester quarantines the document on this."""


def _page_text(ocr_result) -> str:
    """Flatten one page's ``ocr_result`` to plain text in reading order.

    ``Picture`` layout blocks (and any block whose text is an inline data
    URL) are dropped: the service returns them as ``data:image/...;base64``
    payloads inside ``text``, and keeping them would bloat the assembled
    page text with ~100 KB of base64 per figure.
    """
    if isinstance(ocr_result, str):
        # Model returned invalid JSON; the API passes the raw text through.
        return ocr_result
    if not isinstance(ocr_result, list):
        return ""
    blocks = []
    for block in ocr_result:
        if isinstance(block, dict):
            if str(block.get("category", "")).lower() == "picture":
                continue
            text = block.get("text")
            if not text:
                continue
            if str(text).startswith("data:"):
                continue
            bbox = block.get("bbox") or [0, 0, 0, 0]
            blocks.append(((bbox[1], bbox[0]), str(text)))
        else:
            if str(block).startswith("data:"):
                continue
            blocks.append(((0, 0), str(block)))
    blocks.sort(key=lambda item: item[0])
    return "\n".join(text for _bbox, text in blocks)


def ocr_pdf(
    path: str,
    base_url: str,
    timeout_seconds: float = 600.0,
    transport: httpx.BaseTransport | None = None,
) -> tuple[str, int]:
    """OCR ``path`` (a PDF) against the dots.ocr service.

    Returns ``(full_text, page_count)``. Raises ``OcrError`` on any HTTP,
    stream, or parsing failure. ``transport`` is a test seam for
    ``httpx.MockTransport``.
    """
    url = base_url.rstrip("/") + "/ocr/stream"
    client = httpx.Client(
        timeout=httpx.Timeout(timeout_seconds, connect=10.0),
        transport=transport,
    )
    with client:
        try:
            with open(path, "rb") as fh:
                files = {"file": (os.path.basename(path), fh, "application/pdf")}
                with client.stream(
                    "POST",
                    url,
                    params={"include_images": "false"},
                    files=files,
                ) as response:
                    if response.status_code != 200:
                        body = response.read().decode("utf-8", "replace")
                        raise OcrError(
                            f"HTTP {response.status_code} from {url}: {body[:300]}"
                        )

                    total_pages = 0
                    page_texts: list[str] = []
                    terminal = None
                    for line in response.iter_lines():
                        if not line.strip():
                            continue
                        try:
                            obj = json.loads(line)
                        except json.JSONDecodeError as e:
                            raise OcrError(f"non-JSON stream line: {e}: {line[:200]}")
                        kind = obj.get("type")
                        if kind == "meta":
                            total_pages = int(obj.get("total_pages", 0))
                        elif kind == "page":
                            page_texts.append(_page_text(obj.get("ocr_result")))
                        elif kind == "done":
                            terminal = "done"
                            got = int(obj.get("completed_pages", len(page_texts)))
                            if got != len(page_texts):
                                raise OcrError(
                                    f"stream done line says {got} pages but "
                                    f"{len(page_texts)} were received"
                                )
                        elif kind == "error":
                            terminal = "error"
                            raise OcrError(
                                f"stream error from service: {obj.get('detail')}"
                            )
                        else:
                            raise OcrError(f"unknown stream line type: {kind!r}")
                        if terminal:
                            break
                    if terminal != "done":
                        raise OcrError(
                            f"stream ended without done line "
                            f"({len(page_texts)} of {total_pages or '?'} pages)"
                        )
        except httpx.HTTPError as e:
            # Connection refusal, upload write failure, per-line read
            # timeout, or a socket dropping mid-stream: surface as OcrError
            # (the ingester catches only OcrError) so the document is
            # quarantined with the no_text_layer [ocr_failed: ...] reason
            # that the default re-ingest selection retries. Partially
            # received page results are discarded with the exception.
            raise OcrError(f"OCR transport failure against {url}: {e}") from e

    if not page_texts:
        raise OcrError("stream contained no page results")
    if total_pages and total_pages != len(page_texts):
        raise OcrError(
            f"stream delivered {len(page_texts)} of {total_pages} pages"
        )
    return "\n\n".join(page_texts), (total_pages or len(page_texts))
