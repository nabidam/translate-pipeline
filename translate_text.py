import re

import pysbd

# One reusable segmenter; pysbd is stateless across segment() calls.
# clean=False keeps the original substrings intact (no whitespace munging),
# so re-joined chunks stay faithful to the source text.
_segmenter = pysbd.Segmenter(language="en", clean=False)


def build_full_text(row):
    abstract = (row.get("abstract") or "").strip()
    text = (row.get("text") or "").strip()
    parts = [p for p in (abstract, text) if p]
    return "\n\n".join(parts)


def split_into_chunks(full_text, max_chars):
    if not full_text:
        return []

    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", full_text) if p.strip()]

    chunks = []
    for paragraph in paragraphs:
        if len(paragraph) <= max_chars:
            chunks.append(paragraph)
        else:
            chunks.extend(_split_paragraph(paragraph, max_chars))
    return chunks


def _split_paragraph(paragraph, max_chars):
    """Split an oversized paragraph on sentence boundaries (pysbd), greedily
    packing whole sentences into chunks up to ``max_chars``. A single sentence
    longer than ``max_chars`` is hard-sliced as a last resort."""
    sentences = [s.strip() for s in _segmenter.segment(paragraph) if s.strip()]

    chunks = []
    current = ""
    for sentence in sentences:
        if len(sentence) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            for i in range(0, len(sentence), max_chars):
                chunks.append(sentence[i:i + max_chars])
            continue

        if not current:
            current = sentence
        elif len(current) + 1 + len(sentence) <= max_chars:
            current = f"{current} {sentence}"
        else:
            chunks.append(current)
            current = sentence

    if current:
        chunks.append(current)
    return chunks
