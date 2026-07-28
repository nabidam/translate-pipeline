#!/usr/bin/env python3
"""Build a read-only visual dossier for randomly sampled pipeline PDFs.

The chunk cache is the durable source text, but it deliberately does not store
page coordinates.  This tool re-aligns the cached chunks with words extracted
from the source PDF and writes a static, shareable investigation directory:

* annotated PDFs, with every confidently aligned chunk highlighted;
* a searchable HTML casebook explaining every chunk's pipeline outcome; and
* JSON and CSV manifests for further analysis.

Nothing in the pipeline database, cache, source directory, or exports is
changed.  The only writes are below the report output directory.

Run from the repository root:

    uv run python scripts/investigate_pdf_flow.py 5

The report needs the production database, the chunk cache, the configured PDF
tree, and (to explain postprocess outcomes) the raw and clean CSV exports.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import re
import sys
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from typing import Any, Iterable, Sequence

import pymupdf
import yaml
from dotenv import load_dotenv
from sqlalchemy import func


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from chunk_cache import cache_path, load_chunk_texts  # noqa: E402
from db_manager import DBManager  # noqa: E402
from models import (  # noqa: E402
    Chunk,
    Document,
    DocumentStatus,
    TranslationRequest,
)
import preprocess_translations as preprocess  # noqa: E402
from source_gate import source_gate_reason  # noqa: E402


WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)
PDF_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")

# Seven high-contrast hues.  The matching label is always printed as well, so
# colour is a quick cue rather than the sole carrier of meaning.
REJECTION_PALETTE = (
    (0.82, 0.23, 0.20),  # red
    (0.76, 0.38, 0.08),  # orange
    (0.55, 0.28, 0.65),  # violet
    (0.02, 0.43, 0.55),  # teal
    (0.45, 0.36, 0.10),  # olive
    (0.68, 0.18, 0.42),  # magenta
    (0.25, 0.35, 0.72),  # indigo
)
STATE_COLORS = {
    "clean": (0.10, 0.55, 0.27),
    "postprocess_rejected": (0.55, 0.24, 0.70),
    "translated": (0.10, 0.39, 0.72),
    "awaiting_translation": (0.35, 0.42, 0.49),
    "translation_problem": (0.70, 0.20, 0.20),
    "unreviewed": (0.20, 0.42, 0.73),
    "source_rejected": (0.72, 0.25, 0.13),
    "unmatched": (0.38, 0.38, 0.38),
}


@dataclass(frozen=True)
class PdfWord:
    """One normalized PDF word and its rendering coordinates."""

    token: str
    page: int
    rect: tuple[float, float, float, float]
    block: int
    line: int


@dataclass
class ChunkLocation:
    """Best-effort mapping from a cache chunk to words on the source PDF."""

    confidence: float = 0.0
    matched_words: int = 0
    expected_words: int = 0
    page_start: int | None = None
    page_end: int | None = None
    line_rects: dict[int, list[tuple[float, float, float, float]]] | None = None


@dataclass
class DocumentSample:
    """Selected documents plus asset-eligibility evidence for operator output."""

    documents: list[Document]
    candidates: int
    missing_pdf: int
    missing_cache: int
    missing_both: int
    missing_pdf_examples: list[str]
    missing_cache_examples: list[str]


def enum_value(value: Any) -> str:
    return value.value if hasattr(value, "value") else str(value)


def normalized_words(text: str | None) -> list[str]:
    return WORD_RE.findall((text or "").casefold())


def resolve_path(value: str | Path, config_path: Path) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else (config_path.parent / path).resolve()


def load_config(path: Path) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as source:
            value = yaml.safe_load(source) or {}
    except OSError as error:
        raise ValueError(f"cannot read config {path}: {error}") from error
    if not isinstance(value, dict):
        raise ValueError(f"config {path} must contain a mapping")
    return value


def load_csv_ids(path: Path) -> set[str]:
    if not path.exists():
        return set()
    with path.open("r", newline="", encoding="utf-8-sig") as source:
        return {row.get("id", "") for row in csv.DictReader(source) if row.get("id")}


def replay_postprocess(
    raw_path: Path,
    preprocess_cfg: dict[str, Any],
    wanted_ids: set[str],
) -> dict[str, str | None]:
    """Return the exact first-match postprocess outcome for selected raw rows.

    De-duplication is stateful, so merely evaluating each selected row in
    isolation would give incorrect reasons.  Stream the raw export in its
    original order and maintain the same state as ``preprocess()``.
    """
    if not raw_path.exists() or not wanted_ids:
        return {}

    outcomes: dict[str, str | None] = {}
    seen = {"ids": set(), "exact_pairs": set(), "normalized_pairs": set()}
    with raw_path.open("r", newline="", encoding="utf-8-sig") as source:
        reader = csv.DictReader(source)
        mapping = preprocess.normalize_fieldnames(reader.fieldnames)
        missing = [name for name in preprocess.CANONICAL_COLUMNS if name not in mapping]
        if missing:
            raise ValueError(
                f"raw export {raw_path} is missing required columns: {', '.join(missing)}"
            )
        for raw_row in reader:
            projected = {canonical: raw_row.get(source_name, "") for canonical, source_name in mapping.items()}
            row = preprocess.canonicalize_row(projected, preprocess_cfg)
            reason = next(
                (
                    filter_reason
                    for filter_fn in preprocess.FILTERS
                    if (filter_reason := filter_fn(row, preprocess_cfg))
                ),
                None,
            )
            if reason is None:
                reason = preprocess.dedup_reason(row, preprocess_cfg, seen)
            if row["id"] in wanted_ids:
                outcomes.setdefault(row["id"], reason)
            if reason is None:
                preprocess.mark_seen(row, preprocess_cfg, seen)
    return outcomes


def pdf_words(pdf_path: Path) -> list[PdfWord]:
    """Read PDF words in visual order, retaining only normalizable tokens."""
    words: list[PdfWord] = []
    with pymupdf.open(pdf_path) as document:
        for page_no, page in enumerate(document):
            for raw in page.get_text("words", sort=True):
                x0, y0, x1, y1, text, block, line, _word_no = raw
                tokens = normalized_words(text)
                if not tokens:
                    continue
                # A PDF word almost always yields a single token.  Repeating a
                # rectangle for punctuation-separated tokens is still safer than
                # pretending the source was not on the page at all.
                for token in tokens:
                    words.append(
                        PdfWord(token, page_no, (x0, y0, x1, y1), block, line)
                    )
    return words


def _find_anchor(
    haystack: Sequence[PdfWord],
    needle: Sequence[str],
    start_at: int,
) -> int | None:
    if not needle:
        return None
    anchor_len = min(8, len(needle))
    anchor = list(needle[:anchor_len])
    for index in range(start_at, len(haystack) - anchor_len + 1):
        if [word.token for word in haystack[index : index + anchor_len]] == anchor:
            return index
    return None


def _line_rects(words: Iterable[PdfWord]) -> dict[int, list[tuple[float, float, float, float]]]:
    grouped: dict[tuple[int, int, int], list[PdfWord]] = defaultdict(list)
    for word in words:
        grouped[(word.page, word.block, word.line)].append(word)
    by_page: dict[int, list[tuple[float, float, float, float]]] = defaultdict(list)
    for (page_no, _block, _line), line_words in grouped.items():
        by_page[page_no].append(
            (
                min(word.rect[0] for word in line_words),
                min(word.rect[1] for word in line_words),
                max(word.rect[2] for word in line_words),
                max(word.rect[3] for word in line_words),
            )
        )
    return dict(by_page)


def map_chunk_locations(chunks: Sequence[str], words: Sequence[PdfWord]) -> list[ChunkLocation]:
    """Align chunks in source order and expose confidence instead of guessing.

    The first eight normalized words anchor a chunk.  From that anchor, a
    bounded forward alignment tolerates small extraction differences while
    preventing a later repeated heading from being painted as an earlier chunk.
    """
    locations: list[ChunkLocation] = []
    cursor = 0
    for source in chunks:
        target = normalized_words(source)
        location = ChunkLocation(expected_words=len(target), line_rects={})
        anchor = _find_anchor(words, target, cursor)
        if anchor is None:
            locations.append(location)
            continue

        matched: list[PdfWord] = []
        word_index = anchor
        # One target word can skip up to eight source-PDF words.  This absorbs
        # headers and minor layout artifacts without turning a mismatch into an
        # apparently exact match.
        for token in target:
            stop = min(len(words), word_index + 9)
            found = next(
                (candidate for candidate in range(word_index, stop) if words[candidate].token == token),
                None,
            )
            if found is None:
                continue
            matched.append(words[found])
            word_index = found + 1

        location.matched_words = len(matched)
        location.confidence = round(len(matched) / len(target), 3) if target else 0.0
        # Require a real anchor plus broad coverage before drawing.  Low-quality
        # mappings remain visible in the HTML table as unmatched, never as a
        # misleading PDF highlight.
        if location.confidence >= 0.70 and matched:
            location.page_start = min(word.page for word in matched) + 1
            location.page_end = max(word.page for word in matched) + 1
            location.line_rects = _line_rects(matched)
            cursor = word_index
        else:
            location.line_rects = {}
        locations.append(location)
    return locations


def reason_color(reason: str | None) -> tuple[float, float, float]:
    if not reason:
        return STATE_COLORS["source_rejected"]
    return REJECTION_PALETTE[sum(ord(character) for character in reason) % len(REJECTION_PALETTE)]


def state_for(chunk: dict[str, Any]) -> str:
    if chunk["approved"] is False:
        return "source_rejected"
    if chunk["postprocess_outcome"] == "clean":
        return "clean"
    if chunk["postprocess_outcome"] == "rejected":
        return "postprocess_rejected"
    if chunk["status"] == "done":
        return "translated"
    if chunk["status"] in {"failed"} or chunk["request_status"] in {"rejected", "provider_error", "abandoned"}:
        return "translation_problem"
    if chunk["approved"] is None:
        return "unreviewed"
    return "awaiting_translation"


def annotate_pdf(pdf_path: Path, destination: Path, chunks: Sequence[dict[str, Any]]) -> tuple[int, int]:
    """Write a visual PDF and return ``(highlighted_chunks, unmatched_chunks)``."""
    highlighted = 0
    unmatched = 0
    with pymupdf.open(pdf_path) as document:
        for chunk in chunks:
            location = chunk["location"]
            if not location["line_rects"]:
                unmatched += 1
                continue
            state = chunk["state"]
            color = (
                reason_color(chunk["source_gate_reason"])
                if state == "source_rejected"
                else STATE_COLORS[state]
            )
            for page_no_raw, rect_values in location["line_rects"].items():
                page = document[int(page_no_raw)]
                rects = [pymupdf.Rect(value) for value in rect_values]
                annotation = page.add_highlight_annot(rects)
                annotation.set_colors(stroke=color)
                annotation.set_opacity(0.23 if state != "clean" else 0.30)
                annotation.set_info(
                    title=f"Chunk {chunk['chunk_idx']}: {state.replace('_', ' ')}",
                    content=chunk["annotation"],
                )
                annotation.update()
                if state == "postprocess_rejected":
                    # A purple underline is the non-colour-only postprocess
                    # marker; it remains recognizable even beside red/orange
                    # source-gate outcomes in another document.
                    for rect in rects:
                        page.draw_line(
                            (rect.x0, rect.y1 + 0.7),
                            (rect.x1, rect.y1 + 0.7),
                            color=STATE_COLORS["postprocess_rejected"],
                            width=1.1,
                            overlay=True,
                        )
            highlighted += 1
        destination.parent.mkdir(parents=True, exist_ok=True)
        document.save(destination, garbage=4, deflate=True)
    return highlighted, unmatched


def _safe_pdf_name(document_id: int, rel_path: str) -> str:
    stem = PDF_NAME_RE.sub("-", Path(rel_path).stem).strip("-.")[:72] or "document"
    return f"document-{document_id}-{stem}.annotated.pdf"


def _read_source_chunks(chunks_dir: Path, document_id: int) -> list[str]:
    data = load_chunk_texts(cache_path(str(chunks_dir), document_id))
    chunks = data.get(str(document_id), [])
    if not isinstance(chunks, list):
        return []
    return [chunk if isinstance(chunk, str) else "" for chunk in chunks]


def select_documents(
    db: DBManager,
    count: int,
    seed: int | None,
    source_root: Path | None = None,
    chunks_dir: Path | None = None,
) -> list[Document]:
    return select_document_sample(
        db, count, seed, source_root=source_root, chunks_dir=chunks_dir
    ).documents


def select_document_sample(
    db: DBManager,
    count: int,
    seed: int | None,
    source_root: Path | None = None,
    chunks_dir: Path | None = None,
) -> DocumentSample:
    """Sample documents, optionally requiring their current investigation assets.

    A database can retain documents from an older input tree (for example a
    standards run after ``source.input_root`` has moved back to theses).  Such a
    row is useful operational history, but it cannot produce an annotated PDF.
    When roots are supplied, continue through the randomized candidate order
    until ``count`` documents have both their source PDF and cache file.
    """
    with db.get_session() as session:
        query = (
            session.query(Document)
            .filter(
                # Completed documents retain their chunks and translations;
                # they are primary investigation candidates, not stale rows.
                Document.status.in_((DocumentStatus.ACTIVE, DocumentStatus.COMPLETED)),
                # Use EXISTS instead of JOIN + DISTINCT: PostgreSQL requires
                # every ORDER BY expression to be selected with DISTINCT, so
                # ``ORDER BY random()`` rejects the old random sampler.
                Document.chunks.any(),
            )
        )
        if seed is None:
            # Do not LIMIT before checking filesystem-backed eligibility: five
            # random historical rows may otherwise yield only one PDF report.
            rows = query.order_by(func.random()).all()
        else:
            rows = query.order_by(Document.id).all()
            random.Random(seed).shuffle(rows)
        selected: list[Document] = []
        missing_pdf = missing_cache = missing_both = 0
        missing_pdf_examples: list[str] = []
        missing_cache_examples: list[str] = []
        for row in rows:
            pdf_path = source_root / row.rel_path if source_root is not None else None
            cache_file = (
                Path(cache_path(str(chunks_dir), row.id)) if chunks_dir is not None else None
            )
            has_pdf = pdf_path is None or pdf_path.is_file()
            has_cache = cache_file is None or cache_file.is_file()
            if not has_pdf and not has_cache:
                missing_both += 1
                if len(missing_pdf_examples) < 3:
                    missing_pdf_examples.append(f"document {row.id}: {pdf_path}")
                if len(missing_cache_examples) < 3:
                    missing_cache_examples.append(f"document {row.id}: {cache_file}")
                continue
            if not has_pdf:
                missing_pdf += 1
                if len(missing_pdf_examples) < 3:
                    missing_pdf_examples.append(f"document {row.id}: {pdf_path}")
                continue
            if not has_cache:
                missing_cache += 1
                if len(missing_cache_examples) < 3:
                    missing_cache_examples.append(f"document {row.id}: {cache_file}")
                continue
            # Copy scalar fields while the session is alive; relationship loading is
            # intentionally avoided outside this function.
            if len(selected) < count:
                selected.append(
                    Document(
                        id=row.id,
                        rel_path=row.rel_path,
                        sha256=row.sha256,
                        domain=row.domain,
                        status=row.status,
                        quarantine_reason=row.quarantine_reason,
                        page_count=row.page_count,
                    )
                )
        return DocumentSample(
            documents=selected,
            candidates=len(rows),
            missing_pdf=missing_pdf,
            missing_cache=missing_cache,
            missing_both=missing_both,
            missing_pdf_examples=missing_pdf_examples,
            missing_cache_examples=missing_cache_examples,
        )


def fetch_chunk_rows(db: DBManager, document_id: int) -> list[dict[str, Any]]:
    with db.get_session() as session:
        chunk_rows = (
            session.query(Chunk)
            .filter(Chunk.document_id == document_id)
            .order_by(Chunk.chunk_idx)
            .all()
        )
        chunk_ids = [chunk.id for chunk in chunk_rows]
        requests_by_chunk: dict[int, TranslationRequest] = {}
        if chunk_ids:
            request_rows = (
                session.query(TranslationRequest)
                .filter(TranslationRequest.chunk_id.in_(chunk_ids))
                .order_by(TranslationRequest.chunk_id, TranslationRequest.request_no.desc())
                .all()
            )
            for request in request_rows:
                requests_by_chunk.setdefault(request.chunk_id, request)
        return [
            {
                "id": chunk.id,
                "chunk_idx": chunk.chunk_idx,
                "domain": chunk.domain,
                "status": enum_value(chunk.status),
                "approved": chunk.approved,
                "attempts": chunk.attempts or 0,
                "fa": chunk.fa_text or "",
                "request_status": enum_value(requests_by_chunk[chunk.id].status)
                if chunk.id in requests_by_chunk
                else None,
                "request_reason": requests_by_chunk[chunk.id].validation_reason
                if chunk.id in requests_by_chunk
                else None,
                "request_no": requests_by_chunk[chunk.id].request_no
                if chunk.id in requests_by_chunk
                else None,
            }
            for chunk in chunk_rows
        ]


def build_document_record(
    document: Document,
    chunk_rows: list[dict[str, Any]],
    source_chunks: list[str],
    source_root: Path,
    postprocess_reasons: dict[str, str | None],
    clean_ids: set[str],
    gate_cfg: dict[str, Any],
    gate_enabled: bool,
    approval_llm_enabled: bool,
    math_protection_enabled: bool,
) -> dict[str, Any]:
    pdf_path = source_root / document.rel_path
    chunks: list[dict[str, Any]] = []
    for row in chunk_rows:
        source = source_chunks[row["chunk_idx"]] if row["chunk_idx"] < len(source_chunks) else ""
        chunk_key = f"{document.id}:{row['chunk_idx']}"
        gate_reason = None
        if row["approved"] is False:
            if gate_enabled:
                gate_reason = source_gate_reason(
                    source, gate_cfg, math_protection_enabled=math_protection_enabled
                )
                if gate_reason is None:
                    gate_reason = (
                        "semantic_approval_rejected_reason_unavailable"
                        if approval_llm_enabled
                        else "replay_no_longer_rejects_current_gate"
                    )
            else:
                gate_reason = "approval_rejection_reason_unavailable_source_gate_disabled"
        postprocess_reason = postprocess_reasons.get(chunk_key)
        if chunk_key in clean_ids:
            postprocess_outcome = "clean"
            postprocess_reason = None
        elif chunk_key in postprocess_reasons:
            postprocess_outcome = "rejected" if postprocess_reason else "not_exported"
        elif row["status"] == "done":
            postprocess_outcome = "not_exported"
        else:
            postprocess_outcome = "not_translated"
        chunk = {
            **row,
            "key": chunk_key,
            "source": source,
            "source_gate_reason": gate_reason,
            "postprocess_outcome": postprocess_outcome,
            "postprocess_reason": postprocess_reason,
            "location": asdict(ChunkLocation(line_rects={})),
        }
        chunk["state"] = state_for(chunk)
        chunk["annotation"] = annotation_text(chunk)
        chunks.append(chunk)

    pdf_error = None
    if not pdf_path.is_file():
        pdf_error = f"Source PDF not found at {pdf_path}"
    else:
        try:
            locations = map_chunk_locations([chunk["source"] for chunk in chunks], pdf_words(pdf_path))
            for chunk, location in zip(chunks, locations, strict=True):
                chunk["location"] = asdict(location)
        except Exception as error:  # Preserve the rest of the dossier if PDF parsing fails.
            pdf_error = f"Could not map PDF text: {type(error).__name__}: {error}"
    return {
        "id": document.id,
        "rel_path": document.rel_path,
        "domain": document.domain,
        "page_count": document.page_count,
        "pdf_path": str(pdf_path),
        "pdf_error": pdf_error,
        "chunks": chunks,
    }


def annotation_text(chunk: dict[str, Any]) -> str:
    parts = [f"Chunk {chunk['key']}", f"state={chunk['state']}"]
    if chunk["source_gate_reason"]:
        parts.append(f"source gate={chunk['source_gate_reason']}")
    if chunk["request_status"]:
        parts.append(f"translation request={chunk['request_status']}")
    if chunk["request_reason"]:
        parts.append(f"request reason={chunk['request_reason']}")
    if chunk["postprocess_reason"]:
        parts.append(f"postprocess={chunk['postprocess_reason']}")
    return " | ".join(parts)


def _status_label(chunk: dict[str, Any]) -> str:
    labels = {
        "clean": "Clean final translation",
        "postprocess_rejected": "Postprocess rejected",
        "translated": "Translated; export state unavailable",
        "awaiting_translation": "Approved; awaiting translation",
        "translation_problem": "Translation request problem",
        "unreviewed": "Not yet approved",
        "source_rejected": "Source gate rejected",
    }
    return labels.get(chunk["state"], chunk["state"].replace("_", " ").title())


def build_html(report: dict[str, Any]) -> str:
    """Render a dependency-free, accessible static dossier."""
    summary = report["summary"]
    reason_items = "".join(
        f'<li><span class="swatch" style="--swatch: rgb({int(color[0]*255)}, {int(color[1]*255)}, {int(color[2]*255)})"></span>'
        f'<code>{escape(reason)}</code> <span>{count}</span></li>'
        for reason, count in report["source_rejection_reasons"].items()
        for color in [reason_color(reason)]
    ) or "<li>No source-gate rejections in this sample.</li>"
    documents_html: list[str] = []
    for document in report["documents"]:
        chunk_rows: list[str] = []
        for chunk in document["chunks"]:
            location = chunk["location"]
            pages = (
                f"pp. {location['page_start']}–{location['page_end']}"
                if location["page_start"] and location["page_end"] and location["page_start"] != location["page_end"]
                else f"p. {location['page_start']}"
                if location["page_start"]
                else "Not confidently mapped"
            )
            reason = chunk["source_gate_reason"] or chunk["postprocess_reason"] or chunk["request_reason"] or "—"
            fa = chunk["fa"] or "—"
            chunk_rows.append(
                "<details class='chunk'>"
                f"<summary><span class='state {escape(chunk['state'])}'>{escape(_status_label(chunk))}</span>"
                f"<strong>Chunk {chunk['chunk_idx']}</strong><span>{escape(pages)}</span>"
                f"<span>{int(location['confidence'] * 100)}% map confidence</span></summary>"
                "<div class='chunk-body'>"
                f"<dl><div><dt>Pipeline</dt><dd>{escape(chunk['annotation'])}</dd></div>"
                f"<div><dt>Reason</dt><dd><code>{escape(reason)}</code></dd></div>"
                f"<div><dt>Translation</dt><dd>{escape(chunk['request_status'] or '—')}</dd></div></dl>"
                f"<div class='text-grid'><section><h4>English source</h4><pre>{escape(chunk['source'] or '[missing cache text]')}</pre></section>"
                f"<section dir='rtl'><h4>Persian translation</h4><pre>{escape(fa)}</pre></section></div>"
                "</div></details>"
            )
        pdf_link = (
            f"<a class='pdf-link' href='{escape(document['annotated_pdf'])}'>Open annotated PDF</a>"
            if document.get("annotated_pdf")
            else "<span class='missing'>Annotated PDF unavailable</span>"
        )
        warning = f"<p class='warning'>{escape(document['pdf_error'])}</p>" if document["pdf_error"] else ""
        documents_html.append(
            f"<article class='document' id='document-{document['id']}'>"
            "<header><div>"
            f"<p class='eyebrow'>{escape(document['domain'])} · {len(document['chunks'])} chunks · {document['page_count'] or 'unknown'} pages</p>"
            f"<h2>{escape(document['rel_path'])}</h2></div>{pdf_link}</header>"
            f"{warning}<div class='chunk-list'>{''.join(chunk_rows)}</div></article>"
        )
    return f"""<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>PDF pipeline investigation</title><style>
:root {{ --ink:#0f172a; --muted:#475569; --line:#dbe3ed; --surface:#fff; --canvas:#f6f8fb; --blue:#175cd3; --green:#198754; --purple:#8e44ad; }}
* {{ box-sizing:border-box }} body {{ margin:0; color:var(--ink); background:var(--canvas); font:16px/1.55 system-ui,-apple-system,"Segoe UI",sans-serif }}
a {{ color:#0b57d0 }} .shell {{ max-width:1320px; margin:auto; padding:32px 24px 64px }}
.intro {{ border-bottom:1px solid var(--line); padding-bottom:24px }} h1,h2,h3,h4,p {{ margin-top:0 }} h1 {{ font-size:clamp(1.8rem,4vw,3rem); letter-spacing:-.035em; margin-bottom:8px }} .lede {{ color:var(--muted); max-width:78ch }}
.summary {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(155px,1fr)); gap:12px; margin:24px 0 }} .metric,.legend,.document {{ background:var(--surface); border:1px solid var(--line); border-radius:12px }} .metric {{ padding:16px }} .metric strong {{ display:block; font-size:1.7rem }} .metric span {{ color:var(--muted); font-size:.9rem }}
.legend {{ padding:18px 20px; margin:24px 0 }} .legend h2 {{ font-size:1rem; margin-bottom:8px }} .legend ul {{ padding:0; margin:0; display:flex; flex-wrap:wrap; gap:8px 22px; list-style:none }} .legend li {{ display:flex; gap:7px; align-items:center }} .swatch {{ width:13px; height:13px; background:var(--swatch); display:inline-block; border-radius:2px; border:1px solid #334155 }}
.document {{ margin-top:24px; overflow:hidden }} .document>header {{ padding:22px 24px; display:flex; justify-content:space-between; gap:20px; align-items:flex-start; border-bottom:1px solid var(--line) }} .document h2 {{ font-size:1.2rem; overflow-wrap:anywhere; margin-bottom:0 }} .eyebrow {{ color:var(--muted); font-size:.83rem; font-weight:650; margin-bottom:4px }} .pdf-link {{ white-space:nowrap; font-weight:700; padding:8px 12px; border:1px solid currentColor; border-radius:7px }} .warning {{ margin:16px 24px; padding:12px; background:#fff3cd; border-left:4px solid #b7791f }} .missing {{ color:var(--muted) }}
.chunk {{ border-bottom:1px solid var(--line) }} .chunk:last-child {{ border:0 }} .chunk summary {{ cursor:pointer; padding:13px 24px; display:grid; grid-template-columns:minmax(155px,1.6fr) .65fr .6fr .9fr; gap:12px; align-items:center }} .chunk summary:hover {{ background:#f8fafc }} .chunk summary::marker {{ color:var(--blue) }} .state {{ display:inline-flex; align-items:center; width:max-content; max-width:100%; font-size:.75rem; font-weight:750; padding:3px 8px; border-radius:999px; color:white; }}
.clean {{ background:var(--green) }} .postprocess_rejected {{ background:var(--purple); text-decoration:underline 2px solid white; text-underline-offset:3px }} .source_rejected,.translation_problem {{ background:#b42318 }} .translated,.unreviewed {{ background:var(--blue) }} .awaiting_translation {{ background:#64748b }}
.chunk-body {{ padding:0 24px 22px }} dl {{ display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:12px; margin:8px 0 18px }} dl div {{ border-left:3px solid var(--line); padding-left:9px }} dt {{ color:var(--muted); font-size:.78rem; font-weight:700; text-transform:uppercase; letter-spacing:.04em }} dd {{ margin:2px 0 0; overflow-wrap:anywhere }} .text-grid {{ display:grid; grid-template-columns:1fr 1fr; gap:16px }} .text-grid section {{ min-width:0 }} h4 {{ font-size:.86rem; margin-bottom:5px }} pre {{ white-space:pre-wrap; overflow-wrap:anywhere; background:#f8fafc; border:1px solid var(--line); border-radius:7px; padding:12px; margin:0; font:14px/1.55 ui-monospace,SFMono-Regular,Menlo,monospace }} code {{ overflow-wrap:anywhere }} footer {{ margin-top:28px; color:var(--muted); font-size:.9rem }}
@media (max-width:720px) {{ .shell {{ padding:20px 14px 40px }} .document>header {{ padding:17px; display:block }} .pdf-link {{ display:inline-block; margin-top:12px }} .chunk summary {{ padding:12px 17px; grid-template-columns:1fr; gap:4px }} .chunk-body {{ padding:0 17px 17px }} dl,.text-grid {{ grid-template-columns:1fr }} }}
</style></head><body><main class="shell"><header class="intro"><p class="eyebrow">READ-ONLY PIPELINE DOSSIER · {escape(report['generated_at'])}</p><h1>PDF translation investigation</h1><p class="lede">Each chunk is mapped back to the source PDF where confidence is at least 70%. Open an annotated PDF for spatial review; expand a chunk below for source, translation, and the stage that determined its outcome.</p></header>
<section class="summary" aria-label="Sample summary"><div class="metric"><strong>{summary['documents']}</strong><span>sampled PDFs</span></div><div class="metric"><strong>{summary['chunks']}</strong><span>source chunks</span></div><div class="metric"><strong>{summary['clean']}</strong><span>clean final chunks</span></div><div class="metric"><strong>{summary['source_rejected']}</strong><span>source-gate rejects</span></div><div class="metric"><strong>{summary['postprocess_rejected']}</strong><span>postprocess rejects</span></div><div class="metric"><strong>{summary['mapped']}</strong><span>PDF-mapped chunks</span></div></section>
<section class="legend" aria-label="Source rejection reason legend"><h2>Source-gate rejection legend</h2><p>The annotated PDFs use these colours for source-gate rejections. Other states: green = clean final; purple underline = postprocess rejection; blue/gray/red = translated, pending, or request failure.</p><ul>{reason_items}</ul></section>{''.join(documents_html)}<footer>Generated from configured DB, cache, PDF tree, and CSV exports. Mapping is best-effort; the confidence column is the authoritative signal for visual provenance.</footer></main></body></html>"""


def write_csv(path: Path, documents: Sequence[dict[str, Any]]) -> None:
    fields = [
        "document_id", "document_path", "chunk_id", "chunk_idx", "state", "status", "approved",
        "source_gate_reason", "request_status", "request_reason", "postprocess_outcome", "postprocess_reason",
        "page_start", "page_end", "map_confidence", "source", "fa",
    ]
    with path.open("w", newline="", encoding="utf-8-sig") as destination:
        writer = csv.DictWriter(destination, fieldnames=fields)
        writer.writeheader()
        for document in documents:
            for chunk in document["chunks"]:
                location = chunk["location"]
                writer.writerow(
                    {
                        "document_id": document["id"], "document_path": document["rel_path"],
                        "chunk_id": chunk["id"], "chunk_idx": chunk["chunk_idx"], "state": chunk["state"],
                        "status": chunk["status"], "approved": chunk["approved"],
                        "source_gate_reason": chunk["source_gate_reason"], "request_status": chunk["request_status"],
                        "request_reason": chunk["request_reason"], "postprocess_outcome": chunk["postprocess_outcome"],
                        "postprocess_reason": chunk["postprocess_reason"], "page_start": location["page_start"],
                        "page_end": location["page_end"], "map_confidence": location["confidence"],
                        "source": chunk["source"], "fa": chunk["fa"],
                    }
                )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("count", type=int, help="number of PDFs to sample")
    parser.add_argument("--config", default="config.yaml", help="pipeline config path")
    parser.add_argument("--db-url", help="database URL (defaults to POSTGRES_URL)")
    parser.add_argument("--output", help="new report directory (default: scripts/out/pdf-investigation-<UTC timestamp>)")
    parser.add_argument("--seed", type=int, help="deterministic document sampling seed")
    parser.add_argument("--source-root", help="override source.input_root from config")
    parser.add_argument("--chunks-dir", help="override translate.chunks_dir from config")
    parser.add_argument("--raw-csv", help="override translate.postprocess.export_path from config")
    parser.add_argument("--clean-csv", help="override translate.postprocess.preprocessed_path from config")
    return parser


def default_output() -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%SZ")
    return REPOSITORY_ROOT / "scripts" / "out" / f"pdf-investigation-{stamp}"


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.count <= 0:
        print("error: count must be greater than zero", file=sys.stderr)
        return 2
    config_path = Path(args.config).expanduser().resolve()
    try:
        config = load_config(config_path)
        source_cfg = config.get("source", {})
        translate_cfg = config.get("translate", {})
        postprocess_cfg = translate_cfg.get("postprocess", {})
        source_root = resolve_path(args.source_root or source_cfg["input_root"], config_path)
        chunks_dir = resolve_path(args.chunks_dir or translate_cfg.get("chunks_dir", "translate_chunks"), config_path)
        raw_csv = resolve_path(args.raw_csv or postprocess_cfg.get("export_path", "final_translations.csv"), config_path)
        clean_csv = resolve_path(args.clean_csv or postprocess_cfg.get("preprocessed_path", "preprocessed_translations.csv"), config_path)
        preprocess_path = resolve_path(postprocess_cfg.get("preprocess_config", "preprocess_translations.yaml"), config_path)
        preprocess_cfg = preprocess.load_config(preprocess_path)
    except (KeyError, ValueError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    output = Path(args.output).expanduser().resolve() if args.output else default_output()
    if output.exists():
        print(f"error: output directory already exists: {output}", file=sys.stderr)
        return 2

    load_dotenv()
    db_url = args.db_url or os.getenv("POSTGRES_URL")
    if not db_url:
        print("error: set POSTGRES_URL or pass --db-url", file=sys.stderr)
        return 2

    try:
        db = DBManager(db_url)
        selection = select_document_sample(
            db, args.count, args.seed, source_root, chunks_dir
        )
        selected = selection.documents
        if not selected:
            print(
                "error: no ACTIVE documents with chunks and accessible source PDF/cache found "
                "under the configured paths",
                file=sys.stderr,
            )
            return 1
        all_chunk_rows = {document.id: fetch_chunk_rows(db, document.id) for document in selected}
        wanted_ids = {f"{document.id}:{row['chunk_idx']}" for document in selected for row in all_chunk_rows[document.id]}
        postprocess_reasons = replay_postprocess(raw_csv, preprocess_cfg, wanted_ids)
        clean_ids = load_csv_ids(clean_csv)
        approval_cfg = translate_cfg.get("approval", {})
        gate_cfg_path = resolve_path(
            approval_cfg.get("source_gate", {}).get("config", "preprocess_translations.yaml"), config_path
        )
        gate_cfg = preprocess.load_config(gate_cfg_path)
        gate_enabled = bool(approval_cfg.get("source_gate", {}).get("enabled", True))
        approval_llm = approval_cfg.get("llm", {"enabled": False})
        approval_llm_enabled = (
            bool(approval_llm.get("enabled", True))
            if isinstance(approval_llm, dict)
            else bool(approval_cfg.get("llm_enabled", True))
        )
        math_protection_enabled = bool((translate_cfg.get("math_protection", {}) or {}).get("enabled", False))
        documents = [
            build_document_record(
                document, all_chunk_rows[document.id], _read_source_chunks(chunks_dir, document.id),
                source_root, postprocess_reasons, clean_ids, gate_cfg, gate_enabled,
                approval_llm_enabled, math_protection_enabled,
            )
            for document in selected
        ]
    except Exception as error:
        print(f"error: could not build investigation input: {type(error).__name__}: {error}", file=sys.stderr)
        return 1

    output.mkdir(parents=True)
    pdf_dir = output / "annotated-pdfs"
    for document in documents:
        pdf_path = Path(document["pdf_path"])
        if document["pdf_error"] or not pdf_path.is_file():
            document["annotated_pdf"] = None
            continue
        name = _safe_pdf_name(document["id"], document["rel_path"])
        try:
            highlighted, unmatched = annotate_pdf(pdf_path, pdf_dir / name, document["chunks"])
            document["annotated_pdf"] = f"annotated-pdfs/{name}"
            document["highlighted_chunks"] = highlighted
            document["unmatched_chunks"] = unmatched
        except Exception as error:
            document["annotated_pdf"] = None
            document["pdf_error"] = f"Could not annotate PDF: {type(error).__name__}: {error}"

    all_chunks = [chunk for document in documents for chunk in document["chunks"]]
    source_reasons = Counter(
        chunk["source_gate_reason"] for chunk in all_chunks if chunk["source_gate_reason"]
    )
    report = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "config_path": str(config_path), "source_root": str(source_root), "chunks_dir": str(chunks_dir),
        "raw_csv": str(raw_csv), "clean_csv": str(clean_csv), "seed": args.seed,
        "selection": {
            "candidates": selection.candidates,
            "selected": len(documents),
            "missing_pdf": selection.missing_pdf,
            "missing_cache": selection.missing_cache,
            "missing_both": selection.missing_both,
            "missing_pdf_examples": selection.missing_pdf_examples,
            "missing_cache_examples": selection.missing_cache_examples,
        },
        "source_rejection_reasons": dict(sorted(source_reasons.items())),
        "summary": {
            "documents": len(documents), "chunks": len(all_chunks),
            "clean": sum(chunk["state"] == "clean" for chunk in all_chunks),
            "source_rejected": sum(chunk["state"] == "source_rejected" for chunk in all_chunks),
            "postprocess_rejected": sum(chunk["state"] == "postprocess_rejected" for chunk in all_chunks),
            "mapped": sum(bool(chunk["location"]["line_rects"]) for chunk in all_chunks),
        },
        "documents": documents,
    }
    (output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    write_csv(output / "chunks.csv", documents)
    (output / "index.html").write_text(build_html(report), encoding="utf-8")
    print(f"Wrote {output}")
    print(f"Sampled {len(documents)} PDF(s), {len(all_chunks)} chunk(s); open {output / 'index.html'}")
    if len(documents) < args.count:
        print(
            f"Warning: requested {args.count} PDFs but found only {len(documents)} with both a source PDF "
            "and chunk cache under the configured paths."
        )
        print(
            "Eligibility: "
            f"candidates={selection.candidates}, missing_pdf={selection.missing_pdf}, "
            f"missing_cache={selection.missing_cache}, missing_both={selection.missing_both}"
        )
        for example in selection.missing_pdf_examples:
            print(f"  expected PDF missing: {example}")
        for example in selection.missing_cache_examples:
            print(f"  expected cache missing: {example}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
