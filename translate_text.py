import re

import pysbd

# One reusable segmenter; pysbd is stateless across segment() calls.
# clean=False keeps the original substrings intact (no whitespace munging),
# so re-joined chunks stay faithful to the source text.
_segmenter = pysbd.Segmenter(language="en", clean=False)
_SEGMENTERS = {"en": _segmenter}
_SPAN_SEGMENTERS: dict[str, pysbd.Segmenter] = {}

# Chinese has no inter-word spaces; Japanese mixes kana into Han. Detect the
# dominant CJK script so Chinese gets the `zh` segmenter and sentences are
# packed with no inserted spaces.
_HAN_RE = re.compile(r"[\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF]")
_KANA_RE = re.compile(r"[\u3040-\u30FF\u31F0-\u31FF\uFF66-\uFF9D]")
_ZH_SOURCE_ALIASES = ("zh", "chinese", "zho", "cmn", "中文")
# Languages with a dedicated pysbd segmenter that must be chosen from the
# configured source language rather than from the paragraph's script. French
# is Latin script, so the legacy Cyrillic-vs-Latin guess would always pick the
# English segmenter and mis-handle French abbreviations/quotation marks.
_FR_SOURCE_ALIASES = ("fr", "french", "fra", "français", "francais")
_DEDICATED_SEGMENTERS = {"zh": "zh", "fr": "fr"}


def _detect_language(text):
    """Script-only language guess for callers that have no pipeline config.

    Han must also beat Cyrillic: a Russian paragraph quoting a Han sentence is
    still Russian, and main's splitter chose Russian there.
    """
    sample = (text or "")[:2000]
    han = len(_HAN_RE.findall(sample))
    kana = len(_KANA_RE.findall(sample))
    cyr = sum(1 for c in sample if "\u0400" <= c <= "\u04FF")
    if han >= 20 and han >= kana and han > cyr:
        return "zh"
    if cyr > 20:
        return "ru"
    return "en"


def _legacy_segmenter_language(text):
    """The pre-Chinese-support segmenter choice: Cyrillic-dominant -> ru."""
    sample = (text or "")[:2000]
    cyr = sum(1 for c in sample if "\u0400" <= c <= "\u04FF")
    return "ru" if cyr > 20 else "en"


def _split_language(text, source_language=None):
    """Segmenter language for a paragraph in this pipeline.

    Chinese and French pipelines always use their dedicated `zh`/`fr` segmenter.
    Every other configured pipeline keeps the legacy per-paragraph
    English/Russian choice, so a Han quotation inside a Russian paragraph cannot
    switch that paragraph (and its chunk boundaries) to Chinese. Callers without
    a pipeline config fall back to script detection.
    """
    lang = str(source_language or "").strip().lower()
    if lang in _ZH_SOURCE_ALIASES:
        return _DEDICATED_SEGMENTERS["zh"]
    if lang in _FR_SOURCE_ALIASES:
        return _DEDICATED_SEGMENTERS["fr"]
    if lang:
        return _legacy_segmenter_language(text)
    return _detect_language(text)


def _get_segmenter_for(text, lang=None):
    lang = lang or _detect_language(text)
    seg = _SEGMENTERS.get(lang)
    if seg is None:
        seg = _SEGMENTERS[lang] = pysbd.Segmenter(language=lang, clean=False)
    return seg


def _get_span_segmenter_for(text, lang=None):
    lang = lang or _detect_language(text)
    seg = _SPAN_SEGMENTERS.get(lang)
    if seg is None:
        seg = _SPAN_SEGMENTERS[lang] = pysbd.Segmenter(
            language=lang, clean=False, char_span=True
        )
    return seg


def build_full_text(row):
    abstract = (row.get("abstract") or "").strip()
    text = (row.get("text") or "").strip()
    parts = [p for p in (abstract, text) if p]
    return "\n\n".join(parts)


def split_into_chunks(full_text, max_chars, source_language=None):
    if not full_text:
        return []

    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", full_text) if p.strip()]

    chunks = []
    for paragraph in paragraphs:
        if len(paragraph) <= max_chars:
            chunks.append(paragraph)
        else:
            chunks.extend(_split_paragraph(paragraph, max_chars, source_language))
    return chunks


_MD_TABLE_SEP_RE = re.compile(r"^\|?[\s:|-]+\|?$")
_MD_HEADER_PLACEHOLDER_RE = re.compile(r"^col\d+$", re.IGNORECASE)


def _is_table_block(block):
    lines = [ln for ln in block.splitlines() if ln.strip()]
    return len(lines) >= 2 and sum(1 for ln in lines if "|" in ln) >= 2


def _is_code_block(block):
    return block.lstrip().startswith("```")


def _markdown_table_cells(block):
    """Pull the individual cell texts out of a Markdown table block.

    Standards tables carry the real translatable content in their Name /
    Definition / Remarks columns (e.g. "number of protons in an atomic nucleus";
    a multi-sentence Remarks paragraph), alongside junk columns (numeric Item-No,
    Symbol). Rejecting the whole table as `table_like` would throw the useful
    prose away, so each cell is recovered as its own unit and left for the
    gate-aware packer to keep-or-drop: the gate drops numeric/symbol/foreign/short
    cells and keeps the prose. `<br>` (intra-cell line breaks pymupdf4llm emits)
    becomes a space so a wrapped cell reads as one paragraph."""
    cells = []
    for line in block.splitlines():
        line = line.strip()
        if not line or "|" not in line or _MD_TABLE_SEP_RE.match(line):
            continue
        for raw in line.strip("|").split("|"):
            cell = re.sub(r"<br\s*/?>", " ", raw)
            cell = re.sub(r"\s+", " ", cell).strip()
            if cell and not _MD_HEADER_PLACEHOLDER_RE.match(cell):
                cells.append(cell)
    return cells


def _pack_gated(units, max_chars, rejected, source_language=None):
    """Greedily pack a sequence of text ``units`` into <= ``max_chars`` chunks.

    ``rejected`` is a packing-BOUNDARY hint, never a drop: a rejected unit is
    emitted as its OWN isolated chunk (so it can't taint a packed neighbour), and
    a unit is merged into the running chunk only while the merged text stays
    within ``max_chars`` AND would still pass the gate. This keeps every packed
    chunk gate-clean and every junk unit on its own — but the actual keep/reject
    decision is left to the approver (source_gate), which re-gates every chunk.
    Nothing is discarded here. Oversized units are sentence-split. ``max_chars``
    is never exceeded."""
    out = []
    current = ""

    def flush():
        nonlocal current
        if current:
            out.append(current)
            current = ""

    for unit in units:
        unit = unit.strip()
        if not unit:
            continue
        if len(unit) > max_chars:
            flush()
            out.extend(_split_paragraph(unit, max_chars, source_language))
            continue
        # Junk unit: isolate it as its own chunk (the approver makes the reject
        # call). It neither merges into clean prose nor breaks the running clean
        # pack — the surrounding prose keeps packing across it.
        if rejected(unit):
            out.append(unit)
            continue
        if not current:
            current = unit
            continue
        candidate = f"{current}\n\n{unit}"
        if len(candidate) <= max_chars and not rejected(candidate):
            current = candidate
        else:
            flush()
            current = unit

    flush()
    return out


def split_markdown_into_chunks(md, max_chars, block_gate=None, source_language=None):
    """Chunk Markdown from a layout-aware extractor into <= ``max_chars`` units.

    Markdown is block-heavy: layout extractors put every heading, table-row group
    and list item in its own blank-line-separated block. Two failure modes to
    avoid: feeding one-chunk-per-block to the gate explodes the chunk (and
    translation) count ~10x, while greedily packing EVERYTHING merges tables,
    URL-lists and foreign snippets into prose so a single artifact sinks a whole
    chunk (and foreign text gets hidden from the language rule).

    Strategy:
      - table blocks are decomposed into their cells (``_markdown_table_cells``)
        so the useful Name/Definition/Remarks prose is recovered instead of the
        whole table being rejected as `table_like`; the cells are gate-packed;
      - fenced code blocks are gated as a unit;
      - consecutive PROSE blocks are gate-packed together.

    ``block_gate`` (optional) is a callable ``text -> reason_or_None`` (typically
    ``source_gate.source_gate_reason`` bound to a config) used ONLY as a packing
    boundary hint, never to drop content: junk units (URL lists, numeric/symbol
    table cells, foreign snippets) are isolated into their own chunks so they
    can't taint packed prose, and units merge only while the merged text would
    still pass the gate — so packed chunks stay approvable. The keep/reject
    decision itself belongs to the approver, which re-gates every chunk with the
    same source_gate; this function discards nothing. ``max_chars`` is never
    exceeded."""
    if not md:
        return []

    def rejected(text):
        return bool(block_gate(text)) if block_gate is not None else False

    blocks = [b.strip() for b in re.split(r"\n\s*\n", md) if b.strip()]

    chunks = []
    prose_run = []

    def emit_prose():
        if prose_run:
            chunks.extend(
                _pack_gated(prose_run, max_chars, rejected, source_language)
            )
            prose_run.clear()

    for block in blocks:
        if _is_table_block(block):
            emit_prose()
            # Recover cell prose; keep table-cell chunks separate from body prose.
            chunks.extend(
                _pack_gated(
                    _markdown_table_cells(block),
                    max_chars,
                    rejected,
                    source_language,
                )
            )
        elif _is_code_block(block):
            emit_prose()
            chunks.extend(
                _pack_gated([block], max_chars, rejected, source_language)
            )
        else:
            prose_run.append(block)

    emit_prose()
    return chunks


# A cut inside one sentence can still land on a clause break. Sentence-final
# marks are included for the case where the segmenter failed and the "sentence"
# really contains several.
_CLAUSE_BREAKS = "，,、；;：:。！？.!?"


def _slice_at_boundary(text, start, max_chars):
    """Where to cut an over-long sentence that has no sentence boundary.

    Cutting at ``start + max_chars`` splits words ("... invite them t" / "o an
    in-person ..."), which costs the translator the phrase. Prefer instead the
    last clause punctuation close to the cap, then the last space, and only then
    the hard cap. The floor keeps the cut from producing a very short chunk, so a
    clause boundary in the first 60% of the window is ignored.
    """
    limit = start + max_chars
    if limit >= len(text):
        return len(text)
    floor = start + max(1, int(max_chars * 0.6))
    clause_cut = space_cut = -1
    for index, char in enumerate(text[start:limit]):
        position = start + index
        if position + 1 < floor:
            continue
        if char in _CLAUSE_BREAKS:
            clause_cut = position + 1  # keep the punctuation on this chunk
        elif char == " ":
            space_cut = position + 1  # the next chunk starts at a word
    if clause_cut > start:
        return clause_cut
    if space_cut > start:
        return space_cut
    return limit


def split_contiguous(text, start, stop, max_chars):
    """Slice ``text[start:stop]`` into contiguous pieces of at most ``max_chars``.

    A detected section (a reference list, a foreign abstract) is stored as
    contiguous slices so approval can rejoin it exactly, which rules out the
    pack-and-strip paths. Cutting the section at exactly ``max_chars`` split
    words — the canary's ``"... invite them t"`` / ``"o an in-person ..."`` came
    from here, not from the paragraph splitter — so the piece boundary is chosen
    the same way: clause punctuation, then a space, then the cap.
    """
    pieces: list[str] = []
    position = start
    while position < stop:
        cut = _slice_at_boundary(text, position, min(max_chars, stop - position))
        pieces.append(text[position:cut])
        position = cut
    return pieces


def _split_paragraph(paragraph, max_chars, source_language=None):
    """Split an oversized paragraph on sentence boundaries (pysbd), greedily
    packing whole sentences into chunks up to ``max_chars``. A single sentence
    longer than ``max_chars`` is hard-sliced as a last resort."""
    # Chinese takes a contiguous-slice path: it has no inter-word spaces, yet
    # whitespace around Latin spans and at line breaks is real source text and
    # must survive chunking. English and Russian keep the original
    # strip-and-join-with-one-space packing byte-for-byte.
    lang = _split_language(paragraph, source_language)
    if lang == "zh":
        return _split_paragraph_zh(paragraph, max_chars)

    sep = " "
    seg = _get_segmenter_for(paragraph, lang)
    try:
        sentences = [s.strip(" \t\r\n") for s in seg.segment(paragraph) if s.strip(" \t\r\n")]
    except Exception:
        # pysbd crashes when C0 control characters precede digits (e.g. '\x1d78')
        # because its numbered list replacer attempts int(token).
        # Sanitize C0 control characters in a same-length shadow string.
        # Slices must be contiguous across prefixes, inter-span gaps, and tails
        # so no corruption evidence (C0 bytes, soft hyphens) is stripped before gates.
        sanitized = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", paragraph)
        span_seg = _get_span_segmenter_for(paragraph, lang)
        try:
            spans = span_seg.segment(sanitized)
            if spans:
                cuts = [0] + [s.end for s in spans[:-1]] + [len(paragraph)]
                sentences = [
                    paragraph[cuts[i]:cuts[i + 1]].strip(" \t\r\n")
                    for i in range(len(cuts) - 1)
                    if paragraph[cuts[i]:cuts[i + 1]].strip(" \t\r\n")
                ]
            else:
                sentences = [paragraph.strip(" \t\r\n")]
        except Exception:
            sentences = [
                s.strip(" \t\r\n")
                for s in re.split(r"(?<=[.!?])\s+", paragraph)
                if s.strip(" \t\r\n")
            ] or [paragraph]

    chunks = []
    current = ""
    for sentence in sentences:
        if len(sentence) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            offset = 0
            while offset < len(sentence):
                cut = _slice_at_boundary(sentence, offset, max_chars)
                piece = sentence[offset:cut].strip(" \t\r\n")
                if piece:
                    chunks.append(piece)
                offset = cut
            continue

        if not current:
            current = sentence
        elif len(current) + len(sep) + len(sentence) <= max_chars:
            current = f"{current}{sep}{sentence}"
        else:
            chunks.append(current)
            current = sentence

    if current:
        chunks.append(current)
    return chunks


def _zh_sentence_spans(paragraph):
    """Sentence boundaries of a Chinese paragraph as (start, end) offsets.

    PySBD's `zh` segmenter is used with char spans so the original text can be
    sliced instead of re-joined (a re-join cannot reproduce the spaces and line
    breaks around Latin spans). The sanitized-shadow retry keeps its promise:
    C0 control characters are replaced one-for-one, so offsets stay valid for
    the original string.
    """
    sanitized = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", paragraph)
    bounds = []
    try:
        spans = _get_span_segmenter_for(paragraph, "zh").segment(sanitized)
        bounds = [(s.start, s.end) for s in spans if s.end > s.start]
    except Exception:
        bounds = []
    if not bounds:
        start = 0
        for match in re.finditer(r"[。！？!?]+|\.(?=\s|$)", sanitized):
            end = match.end()
            while end < len(sanitized) and sanitized[end] in " \t\r\n":
                end += 1
            if end > start:
                bounds.append((start, end))
                start = end
        if start < len(sanitized):
            bounds.append((start, len(sanitized)))
    return bounds


def _split_paragraph_zh(paragraph, max_chars):
    """Split a Chinese paragraph on sentence boundaries without rewriting it.

    Chunks are contiguous slices of the original paragraph, so every space,
    newline and punctuation mark survives: ``"".join(chunks) == paragraph``.
    Whitespace between sentences belongs to the following chunk; whitespace
    after the last sentence stays on the last chunk. A sentence longer than
    ``max_chars`` is hard-sliced, and the slice length always counts the
    whitespace it carries.
    """
    bounds = _zh_sentence_spans(paragraph)
    if not bounds:
        # A Latin-only block can still arrive here (a mixed-language page, or a
        # pipeline whose `source_language` is `zh`): there are no Chinese
        # sentence spans to cut on, so fall back to the same clause/word-boundary
        # slice the other paths use rather than cutting at exactly the cap.
        pieces: list[str] = []
        start = 0
        while start < len(paragraph):
            cut = _slice_at_boundary(paragraph, start, max_chars)
            pieces.append(paragraph[start:cut])
            start = cut
        return pieces

    ends = [end for _start, end in bounds]
    if bounds[-1][1] < len(paragraph):
        # Trailing whitespace/text is not part of a PySBD span; keep it.
        ends.append(len(paragraph))

    chunks = []
    start = 0          # beginning of the chunk being built
    accepted_end = 0   # end of the last sentence packed into it
    for end in ends:
        if end <= start:
            continue
        if end - start <= max_chars:
            accepted_end = end
            continue
        if accepted_end > start:
            chunks.append(paragraph[start:accepted_end])
            start = accepted_end
        while end - start > max_chars:
            cut = _slice_at_boundary(paragraph, start, max_chars)
            chunks.append(paragraph[start:cut])
            start = cut
        accepted_end = end
    if accepted_end > start:
        chunks.append(paragraph[start:accepted_end])
    return chunks
