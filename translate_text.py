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


_MD_TABLE_LINE_RE = re.compile(r"\|")


def _is_structural_block(block):
    """A Markdown block that must NOT be merged with prose: tables and fenced
    code. Merging these into a prose chunk (a) hides the table from the gate's
    table_like rule and (b) drags the surrounding prose down with it when the
    gate rejects the merged chunk. Kept as its own chunk so the gate judges it
    in isolation."""
    lines = [ln for ln in block.splitlines() if ln.strip()]
    if len(lines) >= 2 and sum(1 for ln in lines if _MD_TABLE_LINE_RE.search(ln)) >= 2:
        return True
    return block.lstrip().startswith("```")


def split_markdown_into_chunks(md, max_chars, block_gate=None):
    """Chunk Markdown from a layout-aware extractor into <= ``max_chars`` units.

    Markdown is block-heavy: layout extractors put every heading, table-row group
    and list item in its own blank-line-separated block. Two failure modes to
    avoid: feeding one-chunk-per-block to the gate explodes the chunk (and
    translation) count ~10x, while greedily packing EVERYTHING merges tables,
    URL-lists and foreign snippets into prose so a single artifact sinks a whole
    chunk (and foreign text gets hidden from the language rule).

    Type-aware, gate-aware packing:
      - structural blocks (tables, code) are emitted as their OWN chunk so the
        gate can reject them without taking neighbouring prose with them;
      - consecutive PROSE blocks are packed together up to ``max_chars``;
      - any single block larger than ``max_chars`` is sentence-split.

    ``block_gate`` (optional) is a callable ``text -> reason_or_None`` (typically
    ``source_gate.source_gate_reason`` bound to a config). When given, it is the
    unlock for the packing/gate tension: each block is gated individually so junk
    (URL lists, tables, foreign snippets) is DROPPED without tainting neighbours,
    and a block is only merged into the running chunk when the *merged* text still
    passes the gate — so every emitted chunk is guaranteed gate-clean and the
    gate's per-chunk artifact thresholds (too_many_urls, non_english_language,
    table_like, ...) hold on the packed output. The ``max_chars`` bound is never
    exceeded."""
    if not md:
        return []

    def rejected(text):
        return bool(block_gate(text)) if block_gate is not None else False

    blocks = [b.strip() for b in re.split(r"\n\s*\n", md) if b.strip()]

    chunks = []
    current = ""

    def flush():
        nonlocal current
        if current:
            chunks.append(current)
            current = ""

    for block in blocks:
        if _is_structural_block(block):
            flush()
            if rejected(block):
                continue
            if len(block) > max_chars:
                chunks.extend(seg for seg in _split_paragraph(block, max_chars)
                              if not rejected(seg))
            else:
                chunks.append(block)
            continue

        if len(block) > max_chars:
            flush()
            chunks.extend(seg for seg in _split_paragraph(block, max_chars)
                          if not rejected(seg))
            continue

        # Drop a junk block on its own so it can't taint a packed neighbour.
        if rejected(block):
            continue

        if not current:
            current = block
            continue
        candidate = f"{current}\n\n{block}"
        # Merge only while the merged chunk stays within size AND still passes
        # the gate; otherwise flush and start fresh from this (clean) block.
        if len(candidate) <= max_chars and not rejected(candidate):
            current = candidate
        else:
            flush()
            current = block

    flush()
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
