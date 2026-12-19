#!/usr/bin/env python3
"""Compare OCR text against a PDF's own text layer, chunk for chunk.

The pipeline normally reads a PDF's embedded text and only falls back to
dots.ocr when that layer is missing. This harness asks the other question: if
the same document arrived as a scan, what would the chunker and the source gate
make of it?

For every PDF it builds two arms:

  digital  PyMuPDF ``page.get_text("text")``, exactly the ingester's ``plain``
           backend (``extractors.extract_plain`` without block offsets).
  ocr      dots.ocr over the rendered pages, exactly ``ocr_client.ocr_pdf``.

Both arms pass through the same deterministic cleaner (page numbers, running
heads, mastheads, table rows, captions, references and author/affiliation
furniture are removed), the same paragraph reflow
(``preprocess_translations.reflow_line_breaks``) and the same splitter
(``translate_text.split_into_chunks``) at the configured ``max_chars``. Page
boundaries are kept as blank lines and nothing is promoted to a paragraph, so
the chunker sees the same text shape the plain extraction path gives it. Each
resulting chunk then goes through ``source_gate.source_gate_reason`` with the
production gate config (``preprocess_translations.yaml``) and
``math_protection_enabled=True``.

Outputs, all below ``--out-dir``:

  <doc>.digital.pages.json  extraction cache: raw pages, cleaned text, drops
  <doc>.ocr.pages.json
  chunks.jsonl              every chunk from both arms, with gate verdict
  summary.json              per-document and per-arm statistics
  summary.md                the same, readable
  judge.jsonl               only with --judge; one verdict per sampled chunk

The cleaner is identical on both arms on purpose: a difference between the
arms is then attributable to the extraction engine, not to the cleanup. It is
line-based and does not use bbox/layout metadata, so it works on OCR text that
has none. Layout-aware removal would clean each arm with a different rule set
and make the comparison circular.

    .venv-local/bin/python scripts/ocr_vs_digital_chunks.py \
        --pdfs /tmp/opencode/zhp_ocr_experiment/pdf/**/*.pdf \
        --out-dir scripts/out/ocr_vs_digital/run1 \
        --base-url http://127.0.0.1:15005 --judge
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import re
import statistics
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = Path(__file__).resolve().parent
for _p in (str(PROJECT_ROOT), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import httpx
import pymupdf
import yaml
from audit_translation_quality import _make_client_for_env, with_api_retry

import preprocess_translations as pp
import translate_text as tt
from source_gate import source_gate_reason

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s"
)
logger = logging.getLogger("ocr_vs_digital")

HAN_RE = pp.HAN_RE
LATIN_RE = re.compile(r"[A-Za-z]")
REPLACEMENT_RE = re.compile("\ufffd")
PRIVATE_USE_RE = re.compile(r"[\ue000-\uf8ff\U000f0000-\U000ffffd]")
PAGE_NUMBER_RE = re.compile(r"^[\s\-–—]*(?:\d{1,4}|[ivxlcdmIVXLCDM]{1,8})[\s\-–—]*$")
PAGE_NUMBER_CN_RE = re.compile(r"^第\s*\d+\s*页(?:\s*共\s*\d+\s*页)?$")
CAPTION_RE = re.compile(
    r"^\s*(?:图|表|Figure|Fig\.?|Table|Tab\.?)\s*"
    r"(?:\d+|[一二三四五六七八九十]+)(?:[.\-–—]\d+)?(?:[\s:：.、]|$)",
    re.IGNORECASE,
)
BULLET_REF_RE = re.compile(r"^\s*\[\d{1,3}\]")
REFERENCE_HEADING_RE = re.compile(
    r"^\s*(?:参考文献|注释|References|Reference|REFERENCES|Bibliography)"
    r"\s*[:：]?\s*$"
)
META_RES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "doi",
        re.compile(
            r"^\s*(?:https?://(?:dx\.)?doi\.org/|doi\s*[:：]?\s*10\.|DOI\s*[:：])",
            re.IGNORECASE,
        ),
    ),
    (
        "issn",
        re.compile(
            r"\b(?:ISSN|ISBN|E-ISSN|P-ISSN|CN)\s*[:：]?\s*[\dXx\- ]{6,}", re.IGNORECASE
        ),
    ),
    (
        "article_number",
        re.compile(r"文章编号|中图分类号|文献标识码|文献标志码|CSTR|开放科学"),
    ),
    (
        "dates",
        re.compile(
            r"收稿日期|修回日期|录用日期|网络出版日期|出版日期|"
            r"收稿\s*[:：]|接受\s*[:：]|出版\s*[:：]|"
            r"Received|Accepted|Published online|Revised",
            re.IGNORECASE,
        ),
    ),
    (
        "funding",
        re.compile(
            r"基金项目|资助项目|通信作者|通讯作者|作者简介|第一作者|引用格式|Citation",
            re.IGNORECASE,
        ),
    ),
    ("email", re.compile(r"E-?mail\s*[:：]", re.IGNORECASE)),
    (
        "volume",
        re.compile(
            r"^\s*(?:第\s*\d+\s*卷|Vol\.?\s*\d+|Volume\s+\d+|第\s*\d+\s*期|No\.?\s*\d+|Issue\s+\d+)",
            re.IGNORECASE,
        ),
    ),
    ("year_month", re.compile(r"^\s*(?:19|20)\d{2}\s*年(?:\s*\d{1,2}\s*月)?\s*$")),
    (
        "english_date",
        re.compile(
            r"^\s*(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{4}\s*$",
            re.IGNORECASE,
        ),
    ),
    ("copyright", re.compile(r"^\s*(?:Copyright|©|版权所有)\b", re.IGNORECASE)),
    ("bare_url", re.compile(r"^\s*https?://\S+\s*$", re.IGNORECASE)),
)
AFFILIATION_RE = re.compile(
    r"(?:大学|学院|研究院|研究所|实验室|重点实验室|中心|公司|医院)"
)
POSTAL_RE = re.compile(r"\b\d{6}\b")
AUTHOR_LINE_RE = re.compile(
    r"^[\u3400-\u9fffA-Za-z.\-·\s]*\d[\d,，、*\s]*$"
)
SYMBOL_ONLY_RE = re.compile(r"^[\d\s.,%±×÷/()（）\[\]{}<>≤≥=+\-–—~^°′″:;!?·|\\]*$")

FURNITURE_REASON_RE = re.compile(
    r"(?:ISSN|ISBN|DOI\s*[:：]|文章编号|中图分类号|文献标[志识]码|收稿日期|基金项目|"
    r"通信作者|引用格式|E-?mail|^\s*第\s*\d+\s*页)",
    re.IGNORECASE,
)
TABLE_ISH_RE = re.compile(r"\t|\|.*\||\S {4,}\S")
SENTENCE_END = "。！？；.!?"
HTML_TABLE_RE = re.compile(r"<table\b.*?</table>", re.IGNORECASE | re.DOTALL)
SCI_TAG_RE = re.compile(r"</?(?:sup|sub|u|b|i|em|strong)>", re.IGNORECASE)


# --------------------------------------------------------------------------
# extraction
# --------------------------------------------------------------------------


def digital_pages(pdf_path: Path) -> list[str]:
    with pymupdf.open(pdf_path) as doc:
        return [page.get_text("text") for page in doc]


def _ocr_page_text(blocks: Any) -> str:
    if isinstance(blocks, str):
        return blocks
    if not isinstance(blocks, list):
        return ""
    out: list[tuple[tuple[float, float], str]] = []
    for block in blocks:
        if not isinstance(block, dict):
            text = str(block)
            if text and not text.startswith("data:"):
                out.append(((0.0, 0.0), text))
            continue
        if str(block.get("category", "")).lower() == "picture":
            continue
        text = block.get("text")
        if not text or str(text).startswith("data:"):
            continue
        bbox = block.get("bbox") or [0, 0, 0, 0]
        out.append(((float(bbox[1]), float(bbox[0])), str(text)))
    out.sort(key=lambda item: item[0])
    return "\n".join(text for _key, text in out)


def ocr_pages(pdf_path: Path, base_url: str, timeout: float) -> list[str]:
    url = base_url.rstrip("/") + "/ocr/stream"
    pages: list[str] = []
    expected = 0
    with (
        httpx.Client(timeout=httpx.Timeout(timeout, connect=10.0)) as client,
        pdf_path.open("rb") as fh,
        client.stream(
            "POST",
            url,
            params={"include_images": "false"},
            files={"file": (pdf_path.name, fh, "application/pdf")},
        ) as response,
    ):
        if response.status_code != 200:
            body = response.read().decode("utf-8", "replace")
            raise RuntimeError(f"OCR HTTP {response.status_code}: {body[:300]}")
        terminal = None
        for line in response.iter_lines():
            if not line.strip():
                continue
            obj = json.loads(line)
            kind = obj.get("type")
            if kind == "meta":
                expected = int(obj.get("total_pages", 0))
            elif kind == "page":
                pages.append(_ocr_page_text(obj.get("ocr_result")))
            elif kind == "done":
                terminal = "done"
                if expected and int(obj.get("completed_pages", len(pages))) != len(
                    pages
                ):
                    raise RuntimeError("OCR done count does not match pages")
            elif kind == "error":
                raise RuntimeError(f"OCR stream error: {obj.get('detail')}")
            else:
                raise RuntimeError(f"OCR unknown stream line: {kind!r}")
            if terminal:
                break
    if not pages:
        raise RuntimeError("OCR returned no pages")
    if expected and expected != len(pages):
        raise RuntimeError(f"OCR delivered {len(pages)} of {expected} pages")
    return pages


# --------------------------------------------------------------------------
# cleaner
# --------------------------------------------------------------------------


@dataclass
class Cleaned:
    text: str
    drops: Counter
    repeated_headers: list[str]
    pages: list[str]


def _norm_line(line: str) -> str:
    # dots.ocr's layout prompt prefixes headings with Markdown hashes; the hash
    # is layout markup, not source text, and the digital arm has no counterpart.
    line = re.sub(r"^#{1,6}\s*", "", line)
    line = re.sub(r"\*\*(.+?)\*\*", r"\1", line)
    return re.sub(r"[ \t\u00a0]+", " ", line).strip()


def _signature(line: str) -> str:
    return re.sub(r"\s+", "", re.sub(r"\d+", "#", line))[:40]


def _join_latin_word_lines(lines: list[str]) -> list[str]:
    """Join blocks whose lines are one Latin word each.

    Some text layers emit every English word on its own line, separated by
    blank lines ("blades / exhibit / a / significant ..."). The reflow refuses
    such a block as table-like, so the words are joined here first. Only
    single-token Latin lines are merged, which leaves headings such as
    "Abstract" alone as soon as the next line is prose.
    """
    out: list[str] = []
    run: list[str] = []
    token = re.compile(r"^[A-Za-z][A-Za-z'’\-]*[,.;:]?$")

    def flush() -> None:
        nonlocal run
        if not run:
            return
        merged = ""
        for word in run:
            if not merged:
                merged = word
            elif merged.endswith("-"):
                merged += word
            else:
                merged += " " + word
        out.append(merged)
        run = []

    for line in lines:
        if token.fullmatch(line):
            run.append(line)
        elif not line and run:
            # The blank line is the word-per-line layout, not a paragraph break.
            continue
        else:
            flush()
            out.append(line)
    flush()
    return out


def _drop_short_numeric_runs(lines: list[str]) -> list[str]:
    """Drop runs of short numeric lines, the text-layer shape of a table.

    A table flattened to one cell per line arrives as a run of lines shorter
    than 12 characters, many carrying numbers or units. Dropping the whole run
    keeps the cells out of the chunker; a paragraph is never a run like this
    because its lines are full-width.
    """
    out: list[str] = []
    run: list[str] = []

    def flush() -> None:
        nonlocal run
        if len(run) >= 4:
            numeric = sum(1 for item in run if re.search(r"\d", item))
            if numeric / len(run) >= 0.3:
                run = []
                return
        out.extend(run)
        run = []

    for line in lines:
        if line and len(line) < 12:
            run.append(line)
        else:
            flush()
            out.append(line)
    flush()
    return out


def _merge_tiny_cjk_lines(lines: list[str]) -> list[str]:
    """Glue 1-2 character CJK lines to the next line.

    Vertical mastheads and split labels ("摘" / "要： ...") arrive as separate
    lines in the text layer. The merge is limited to short pure-CJK fragments so
    it cannot swallow numbers or list markers.
    """
    out: list[str] = []
    pending = ""
    for line in lines:
        if pending:
            line = pending + line
            pending = ""
        if 0 < len(line) <= 2 and HAN_RE.search(line) and not line[-1] in "。！？；":
            pending = line
            continue
        out.append(line)
    if pending:
        out.append(pending)
    return out


def _is_table_line(line: str) -> bool:
    han = len(HAN_RE.findall(line))
    digits = len(re.findall(r"\d", line))
    if "\t" in line or line.count("|") >= 2:
        return True
    if re.search(r"\S {4,}\S", line) and han < 12:
        return True
    tokens = [t for t in re.split(r"\s+", line) if t]
    numeric = [t for t in tokens if re.fullmatch(r"[-+]?\d+(?:[.,]\d+)?(?:%|‰)?", t)]
    if han < 6 and len(numeric) >= 3:
        return True
    if han < 4 and digits >= 4 and len(line) < 80:
        return True
    return bool(han < 3 and LATIN_RE.search(line) and len(numeric) >= 2)


def _is_caption(line: str) -> bool:
    if not CAPTION_RE.match(line):
        return False
    return "。" not in line and len(line) <= 120


def _is_author_or_affiliation(line: str) -> bool:
    # Length is the cheap discriminator and the loop below runs on every line of
    # a document, so it is checked before the patterns. `AUTHOR_LINE_RE` in
    # particular backtracks badly on a long line (it is `[...]*(?:...)+$`), and
    # matching it first stalled the cleaner on a 100-page protocol paper.
    if (
        len(line) <= 80
        and "。" not in line
        and AFFILIATION_RE.search(line)
        and len(re.findall(r"[,，、；;]", line)) <= 3
    ):
        return True
    if (
        len(line) <= 160
        and "。" not in line
        and POSTAL_RE.search(line)
        and AFFILIATION_RE.search(line)
    ):
        return True
    return bool(
        len(line) <= 60
        and len(re.findall(r"[,，、]", line)) >= 2
        and AUTHOR_LINE_RE.match(line)
    )


def _drop_table_blocks(text: str) -> str:
    """Remove blank-line blocks that are a table drawn one cell per line.

    With no layout metadata a cell-per-line table looks like a run of very
    short lines. Reflow refuses to join such a block, so if it is not dropped
    here every cell becomes its own chunk. Thresholds mirror
    ``normalization.reflow`` so the cleaner and the joiner agree.
    """
    ratio = float(
        pp.cfg_get(CLEAN_CFG, "normalization.reflow.table_block_short_ratio", 0.4)
    )
    min_lines = int(
        pp.cfg_get(CLEAN_CFG, "normalization.reflow.table_block_min_lines", 4)
    )
    kept: list[str] = []
    for block in re.split(r"\n\s*\n", text):
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if (
            len(lines) >= min_lines
            and sum(1 for line in lines if len(line) < 12) / len(lines) > ratio
            and not any(line.rstrip()[-1:] in "。！？" for line in lines if line)
        ):
            continue
        kept.append(block)
    return "\n\n".join(kept)


def _collapse_wrapped_blanks(text: str) -> str:
    """Drop blank lines that only repeat a hard wrap.

    A normal paragraph break follows sentence punctuation; a blank line after
    an unfinished line is the extractor drawing every visual line as a block.
    Collapsing those before reflow lets the paragraph joiner see one block.
    """
    lines = text.splitlines()
    out: list[str] = []
    for index, line in enumerate(lines):
        if line.strip():
            out.append(line)
            continue
        prev = next((item for item in reversed(out) if item.strip()), "")
        nxt = next((item for item in lines[index + 1 :] if item.strip()), "")
        if (
            prev
            and nxt
            and len(prev) >= 4
            and prev[-1] not in SENTENCE_END
            and (
                nxt[0].islower()
                or HAN_RE.match(nxt[0])
                or nxt[0] in "，,、;；：:）)]】"
            )
        ):
            continue
        out.append("")
    return "\n".join(out)


def clean_pages(pages: list[str]) -> Cleaned:
    drops: Counter = Counter()
    page_lines: list[list[str]] = []
    for page in pages:
        # dots.ocr returns HTML for tables and <sup>/<sub> for script. The
        # table belongs to the furniture being removed; the script tags are
        # layout, so their text stays.
        page = HTML_TABLE_RE.sub(" ", page)
        page = SCI_TAG_RE.sub("", page)
        lines = [_norm_line(line) for line in page.splitlines()]
        lines = _merge_tiny_cjk_lines(_join_latin_word_lines(lines))
        lines = _drop_short_numeric_runs(lines)
        page_lines.append(lines)

    page_signatures = [
        {_signature(line) for line in lines if line and len(line) <= 160}
        for lines in page_lines
    ]
    signature_pages: Counter = Counter()
    for sigs in page_signatures:
        signature_pages.update(sigs)
    threshold = max(3, math.ceil(0.4 * max(len(pages), 1)))
    repeated = {
        sig
        for sig, count in signature_pages.items()
        if sig and count >= threshold and len(re.sub(r"#", "", sig)) >= 1
    }

    kept_pages: list[str] = []
    in_references = False
    for lines in page_lines:
        kept: list[str] = []
        for line in lines:
            if not line:
                # Keep the paragraph boundary: the plain extraction path hands
                # blank lines to the splitter, and dropping them here would glue
                # a heading to the next paragraph during reflow.
                if kept and kept[-1] != "":
                    kept.append("")
                drops["blank"] += 1
                continue
            if in_references:
                drops["reference"] += 1
                continue
            if REFERENCE_HEADING_RE.match(line):
                in_references = True
                drops["reference_heading"] += 1
                continue
            if BULLET_REF_RE.match(line):
                drops["reference"] += 1
                continue
            if PAGE_NUMBER_RE.match(line) or PAGE_NUMBER_CN_RE.match(line):
                drops["page_number"] += 1
                continue
            meta = next(
                (name for name, pattern in META_RES if pattern.search(line)), None
            )
            if meta:
                drops[f"metadata_{meta}"] += 1
                continue
            if _signature(line) in repeated:
                drops["repeated_header"] += 1
                continue
            if _is_caption(line):
                drops["caption"] += 1
                continue
            if _is_author_or_affiliation(line):
                drops["author_affiliation"] += 1
                continue
            if _is_table_line(line):
                drops["table_row"] += 1
                continue
            if (
                len(line) <= 40
                and SYMBOL_ONLY_RE.match(line)
                and not HAN_RE.search(line)
                and not LATIN_RE.search(line)
            ):
                drops["symbol_only"] += 1
                continue
            kept.append(line)
        kept_pages.append("\n".join(kept).strip("\n"))

    raw_joined = "\n\n".join(kept_pages)
    raw_joined = _drop_table_blocks(raw_joined)
    raw_joined = _collapse_wrapped_blanks(raw_joined)
    reflowed = pp.reflow_line_breaks(raw_joined, CLEAN_CFG)
    # Page boundaries stay the only blank-line boundaries, exactly as the plain
    # extraction path hands text to ``split_into_chunks``; reflow leaves a single
    # newline between structural lines inside a page.
    text = re.sub(r"\n{3,}", "\n\n", reflowed).strip()
    repeated_headers = sorted(repeated)[:20]
    return Cleaned(
        text=text, drops=drops, repeated_headers=repeated_headers, pages=kept_pages
    )


# --------------------------------------------------------------------------
# metrics
# --------------------------------------------------------------------------


def _percentiles(values: list[int]) -> dict[str, float]:
    if not values:
        return {"p10": 0, "median": 0, "p90": 0, "mean": 0, "max": 0}
    ordered = sorted(values)
    return {
        "p10": float(ordered[int(0.1 * (len(ordered) - 1))]),
        "median": float(statistics.median(ordered)),
        "p90": float(ordered[int(0.9 * (len(ordered) - 1))]),
        "mean": round(statistics.fmean(ordered), 1),
        "max": float(ordered[-1]),
    }


def _shingles(text: str, width: int = 12) -> set[str]:
    body = re.sub(r"[\s\W_]+", "", text)
    return {body[i : i + width] for i in range(max(len(body) - width + 1, 0))}


def chunk_record(text: str) -> dict[str, Any]:
    han = len(HAN_RE.findall(text))
    letters = sum(1 for ch in text if not ch.isspace())
    lines = [line for line in text.splitlines() if line.strip()]
    return {
        "chars": len(text),
        "han": han,
        "han_share": round(han / max(letters, 1), 3),
        "lines": len(lines),
        "replacement": len(REPLACEMENT_RE.findall(text)),
        "private_use": len(PRIVATE_USE_RE.findall(text)),
        "table_ish_lines": sum(1 for line in lines if TABLE_ISH_RE.search(line)),
        "furniture_lines": sum(1 for line in lines if FURNITURE_REASON_RE.search(line)),
        "caption_lines": sum(1 for line in lines if CAPTION_RE.match(line)),
        "ends_sentence": bool(text.strip()) and text.strip()[-1] in SENTENCE_END,
        "has_newline": "\n" in text,
    }


def analyse_arm(
    name: str, pages: list[str], cleaned: Cleaned, doc_key: str
) -> dict[str, Any]:
    chunks = tt.split_into_chunks(cleaned.text, MAX_CHARS, "zh")
    records = []
    reasons: Counter = Counter()
    for idx, text in enumerate(chunks):
        reason = source_gate_reason(text, GATE_CFG, math_protection_enabled=True)
        if reason:
            reasons[reason] += 1
        rec = {
            "doc": doc_key,
            "arm": name,
            "idx": idx,
            "gate_reason": reason,
            **chunk_record(text),
            "text": text,
        }
        records.append(rec)

    hashes = Counter(
        hashlib.sha1(re.sub(r"\s+", "", r["text"]).encode()).hexdigest()
        for r in records
    )
    duplicate_chunks = sum(count - 1 for count in hashes.values() if count > 1)
    lengths = [r["chars"] for r in records]
    return {
        "arm": name,
        "pages": len(pages),
        "raw_chars": sum(len(p) for p in pages),
        "cleaned_chars": len(cleaned.text),
        "paragraphs": len([p for p in cleaned.text.split("\n\n") if p.strip()]),
        "drops": dict(sorted(cleaned.drops.items())),
        "repeated_headers": cleaned.repeated_headers,
        "chunks": len(records),
        "gate_pass": sum(1 for r in records if not r["gate_reason"]),
        "gate_reject": sum(1 for r in records if r["gate_reason"]),
        "gate_reasons": dict(reasons.most_common()),
        "chunk_chars": _percentiles(lengths),
        "chunks_under_100": sum(1 for n in lengths if n < 100),
        "chunks_under_200": sum(1 for n in lengths if n < 200),
        "chunks_at_limit": sum(1 for n in lengths if n >= MAX_CHARS - 20),
        "duplicate_chunks": duplicate_chunks,
        "replacement_chars": sum(r["replacement"] for r in records),
        "private_use_chars": sum(r["private_use"] for r in records),
        "table_ish_chunks": sum(1 for r in records if r["table_ish_lines"]),
        "furniture_chunks": sum(1 for r in records if r["furniture_lines"]),
        "caption_chunks": sum(1 for r in records if r["caption_lines"]),
        "chunks_ending_sentence": sum(1 for r in records if r["ends_sentence"]),
        "chunks_with_newline": sum(1 for r in records if r["has_newline"]),
        "mean_han_share": round(statistics.fmean([r["han_share"] for r in records]), 3)
        if records
        else 0.0,
        "_records": records,
        "_cleaned": cleaned,
    }


# --------------------------------------------------------------------------
# judge
# --------------------------------------------------------------------------

JUDGE_SYSTEM = """You inspect chunks of a Chinese document before translation.
The chunk is the unit that will be sent to a translator, so it must read as
coherent source prose, not as a fragment of a table, header, page number or
OCR crash. Judge only the chunk in front of you; no other context exists.

Return JSON only:
{"clean": true|false,
 "translation_ready": true|false,
 "has_furniture": true|false,
 "has_corruption": true|false,
 "complete_sentences": true|false,
 "score": 1-5,
 "reason": "one short sentence"}

Definitions:
- clean: the chunk is prose that can be translated as it stands.
- translation_ready: it is a complete thought or a coherent passage, not a
  dangling half-sentence, a bare heading, a caption, a table row, a reference
  entry or a formula dump.
- has_furniture: journal masthead, running head, page number, DOI/ISSN block,
  author affiliation, citation-format line, or reference entry is present.
- has_corruption: characters are lost or mangled (U+FFFD boxes, private-use
  glyphs), words are smashed together or split, or symbol soup replaces text.
  A formula, a quoted foreign name or a legitimate symbol is not corruption.
- complete_sentences: the chunk starts and ends at sentence boundaries, with no
  sentence cut in the middle.
- score: 5 = clean, coherent, self-contained prose; 3 = usable but mixed or
  incomplete; 1 = unusable for translation.
"""


class ChunkJudge:
    def __init__(self, llm_cfg: dict, workers: int):
        self.client = _make_client_for_env(
            llm_cfg, llm_cfg.get("api_key_env", "OPENAI_API_KEY_1")
        )
        self.model = str(llm_cfg.get("model", "judge"))
        self.max_retries = int(llm_cfg.get("max_retries", 3))
        self.max_tokens = int(llm_cfg.get("max_tokens", 1024))
        self.workers = max(1, workers)

    def describe(self) -> str:
        return f"{self.model} (workers={self.workers})"

    def judge(self, case: dict[str, Any]) -> dict[str, Any]:
        kwargs = {
            "model": self.model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": JUDGE_SYSTEM},
                {
                    "role": "user",
                    "content": (
                        f"DOCUMENT: {case['doc']}\nARM: {case['arm']}\n"
                        f"CHUNK {case['idx']} ({case['chars']} chars):\n\n"
                        f"{case['text']}"
                    ),
                },
            ],
            "response_format": {"type": "json_object"},
            "max_tokens": self.max_tokens,
            "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
        }
        started = time.monotonic()
        result = with_api_retry(
            lambda: self.client.chat.completions.create(**kwargs),
            f"judge {case['key']}",
            max_retries=self.max_retries,
        )
        raw = result.choices[0].message.content or ""
        data = json.loads(raw)
        score = max(1, min(5, int(data.get("score", 1))))
        return {
            "key": case["key"],
            "doc": case["doc"],
            "arm": case["arm"],
            "idx": case["idx"],
            "chars": case["chars"],
            "clean": bool(data.get("clean")),
            "translation_ready": bool(data.get("translation_ready")),
            "has_furniture": bool(data.get("has_furniture")),
            "has_corruption": bool(data.get("has_corruption")),
            "complete_sentences": bool(data.get("complete_sentences")),
            "score": score,
            "reason": str(data.get("reason", ""))[:400],
            "seconds": round(time.monotonic() - started, 1),
        }


def sample_cases(
    records: list[dict[str, Any]], per_doc: int, seed: int
) -> list[dict[str, Any]]:
    import random

    rng = random.Random(seed)
    by_group: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for rec in records:
        by_group.setdefault((rec["doc"], rec["arm"]), []).append(rec)
    cases = []
    for (_doc, _arm), group in sorted(by_group.items()):
        ordered = sorted(group, key=lambda r: r["chars"])
        if len(ordered) <= per_doc:
            chosen = ordered
        else:
            # Spread the sample across the length distribution.
            picks = sorted(
                {int(i * (len(ordered) - 1) / (per_doc - 1)) for i in range(per_doc)}
            )
            chosen = [ordered[i] for i in picks]
            if len(chosen) < per_doc:
                remaining = [r for r in ordered if r not in chosen]
                chosen += rng.sample(remaining, per_doc - len(chosen))
        for rec in chosen:
            cases.append({**rec, "key": f"{rec['doc']}:{rec['arm']}:{rec['idx']}"})
    return cases


# --------------------------------------------------------------------------
# reporting
# --------------------------------------------------------------------------


def render_summary(summary: dict[str, Any]) -> str:
    lines = ["# OCR vs digital text: chunking and gate comparison", ""]
    lines.append(
        f"Generated {summary['generated']} by `scripts/ocr_vs_digital_chunks.py`."
    )
    lines.append("")
    lines.append(
        f"Splitter `max_chars={summary['max_chars']}`, source language "
        f"`{summary['source_language']}`, gate `preprocess_translations.yaml` "
        "with math protection on."
    )
    lines.append("")
    lines.append("## Per document")
    lines.append("")
    for doc in summary["documents"]:
        lines.append(f"### {doc['pdf']}")
        lines.append("")
        lines.append(
            f"Pages {doc['pages']}; seed selection `{doc['selection']}`. "
            f"Content overlap (digital 12-char shingles found in OCR): "
            f"**{doc['overlap']:.3f}**."
        )
        lines.append("")
        lines.append(
            "| Arm | Raw chars | Cleaned | Chunks | Gate pass | Rejects | Median | "
            "P90 | <100 | <200 | dup | table-ish | furniture | U+FFFD | overlap |"
        )
        lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
        for arm in doc["arms"]:
            c = arm["chunk_chars"]
            lines.append(
                f"| {arm['arm']} | {arm['raw_chars']:,} | {arm['cleaned_chars']:,} | "
                f"{arm['chunks']} | {arm['gate_pass']} | {arm['gate_reject']} | "
                f"{c['median']:.0f} | {c['p90']:.0f} | {arm['chunks_under_100']} | "
                f"{arm['chunks_under_200']} | {arm['duplicate_chunks']} | "
                f"{arm['table_ish_chunks']} | {arm['furniture_chunks']} | "
                f"{arm['replacement_chars']} | {doc['overlap']:.3f} |"
            )
        lines.append("")
        for arm in doc["arms"]:
            if arm["gate_reasons"]:
                reasons = ", ".join(
                    f"`{k}` {v}" for k, v in arm["gate_reasons"].items()
                )
                lines.append(f"- {arm['arm']} rejects: {reasons}")
        lines.append("")
        for arm in doc["arms"]:
            drops = ", ".join(f"{k}={v}" for k, v in arm["drops"].items()) or "none"
            lines.append(f"- {arm['arm']} dropped lines: {drops}")
        lines.append("")
    lines.append("## Totals")
    lines.append("")
    lines.append(
        "| Arm | Cleared docs | Chunks | Gate pass | Pass rate | Median chars | "
        "Table-ish chunks | Furniture chunks | U+FFFD |"
    )
    lines.append("|---|---|---|---|---|---|---|---|---|")
    for arm_name, totals in summary["totals"].items():
        lines.append(
            f"| {arm_name} | {totals['documents']} | {totals['chunks']} | "
            f"{totals['gate_pass']} | {totals['pass_rate']:.3f} | "
            f"{totals['median_chars']:.0f} | {totals['table_ish_chunks']} | "
            f"{totals['furniture_chunks']} | {totals['replacement_chars']} |"
        )
    lines.append("")
    if summary.get("judge"):
        lines.extend(render_judge(summary["judge"]))
    return "\n".join(lines) + "\n"


def render_judge(judge: dict[str, Any]) -> list[str]:
    lines = ["## Judge", ""]
    lines.append(
        f"Judge: `{judge['judge']}`; {judge['cases']} chunks sampled across both arms."
    )
    lines.append("")
    lines.append(
        "| Arm | Judged | Clean | Translation-ready | Furniture | Corruption | "
        "Complete sentences | Mean score |"
    )
    lines.append("|---|---|---|---|---|---|---|---|")
    for arm, stats in judge["arms"].items():
        lines.append(
            f"| {arm} | {stats['judged']} | {stats['clean']} ({stats['clean_rate']:.2f}) | "
            f"{stats['ready']} ({stats['ready_rate']:.2f}) | {stats['furniture']} | "
            f"{stats['corruption']} | {stats['complete']} ({stats['complete_rate']:.2f}) | "
            f"{stats['mean_score']:.2f} |"
        )
    lines.append("")
    lines.append("### Sampled chunk verdicts")
    lines.append("")
    for rec in judge["rows"]:
        flag = "clean" if rec["clean"] else "DIRTY"
        lines.append(f"- `{rec['key']}` score {rec['score']} {flag}: {rec['reason']}")
    lines.append("")
    return lines


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------


def _load_cfg(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _slug(pdf: Path) -> str:
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", pdf.stem)[:60]
    digest = hashlib.sha1(str(pdf).encode()).hexdigest()[:8]
    return f"{stem}_{digest}"


def _overlap(digital_text: str, ocr_text: str) -> float:
    base = _shingles(digital_text)
    other = _shingles(ocr_text)
    if not base:
        return 0.0
    return len(base & other) / len(base)


def main(argv: list[str] | None = None) -> int:
    global MAX_CHARS, GATE_CFG, CLEAN_CFG
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pdfs", nargs="+", required=True, help="PDF paths")
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--base-url", default="http://127.0.0.1:15005")
    parser.add_argument("--ocr-timeout", type=float, default=900.0)
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--gate-config", default="preprocess_translations.yaml")
    parser.add_argument("--max-chars", type=int, default=None)
    parser.add_argument("--source-language", default="zh")
    parser.add_argument("--skip-ocr", action="store_true")
    parser.add_argument(
        "--reuse-extraction",
        action="store_true",
        help="reuse raw pages stored in an existing <doc>.<arm>.pages.json",
    )
    parser.add_argument("--skip-digital", action="store_true")
    parser.add_argument("--selection", default="", help="why these PDFs were chosen")
    parser.add_argument("--judge", action="store_true")
    parser.add_argument("--judge-llm-config", default="config.yaml")
    parser.add_argument("--judge-section", default="local_deepseek")
    parser.add_argument("--judge-model", default="/models/deep")
    parser.add_argument("--judge-base-url", default=None)
    parser.add_argument("--judge-per-doc", type=int, default=10)
    parser.add_argument("--judge-workers", type=int, default=8)
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args(argv)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    GATE_CFG = _load_cfg(args.gate_config)
    # The approver injects the pipeline's source language into the gate config
    # before every call (worker_approver.py); replicate it here so the Chinese
    # Han floor, not the English Latin floor, is the script check.
    GATE_CFG["source_language"] = args.source_language
    CLEAN_CFG = GATE_CFG
    cfg = _load_cfg(args.config)
    configured_max = int(
        pp.cfg_get(cfg, "translate.max_chars", 4000)
        if isinstance(cfg.get("translate"), dict)
        else 4000
    )
    MAX_CHARS = int(args.max_chars or configured_max)

    pdfs = [Path(p) for p in args.pdfs]
    missing = [str(p) for p in pdfs if not p.exists()]
    if missing:
        raise SystemExit(f"missing PDFs: {', '.join(missing)}")

    all_records: list[dict[str, Any]] = []
    documents = []
    for pdf in pdfs:
        logger.info("processing %s", pdf)
        doc_key = pdf.stem
        slug = _slug(pdf)
        with pymupdf.open(pdf) as handle:
            page_count = len(handle)
        arms = []
        cleaned_by_arm: dict[str, Cleaned] = {}
        for arm in ("digital", "ocr"):
            if (arm == "ocr" and args.skip_ocr) or (
                arm == "digital" and args.skip_digital
            ):
                continue
            started = time.monotonic()
            cache_path = out_dir / f"{slug}.{arm}.pages.json"
            cached_pages = None
            if args.reuse_extraction and cache_path.exists():
                cached_pages = json.loads(cache_path.read_text(encoding="utf-8")).get(
                    "pages"
                )
            if cached_pages:
                pages = cached_pages
            elif arm == "digital":
                pages = digital_pages(pdf)
            else:
                pages = ocr_pages(pdf, args.base_url, args.ocr_timeout)
            cleaned = clean_pages(pages)
            cleaned_by_arm[arm] = cleaned
            result = analyse_arm(arm, pages, cleaned, doc_key)
            result["seconds"] = round(time.monotonic() - started, 1)
            all_records.extend(result.pop("_records"))
            result.pop("_cleaned", None)
            arms.append(result)
            cleaned_payload = {
                "arm": arm,
                "pages": pages,
                "cleaned_text": cleaned.text,
                "drops": dict(cleaned.drops),
                "repeated_headers": cleaned.repeated_headers,
            }
            cache_path.write_text(
                json.dumps(cleaned_payload, ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
            logger.info(
                "%s %s: %d chunks, %d gate pass (%s)",
                doc_key,
                arm,
                result["chunks"],
                result["gate_pass"],
                f"{result['seconds']}s",
            )
        overlap = (
            _overlap(cleaned_by_arm["digital"].text, cleaned_by_arm["ocr"].text)
            if "digital" in cleaned_by_arm and "ocr" in cleaned_by_arm
            else 0.0
        )
        documents.append(
            {
                "pdf": str(pdf),
                "pages": page_count,
                "selection": args.selection,
                "overlap": overlap,
                "arms": arms,
            }
        )

    totals: dict[str, dict[str, Any]] = {}
    for arm in ("digital", "ocr"):
        subset = [a for doc in documents for a in doc["arms"] if a["arm"] == arm]
        if not subset:
            continue
        totals[arm] = {
            "documents": len(subset),
            "chunks": sum(a["chunks"] for a in subset),
            "gate_pass": sum(a["gate_pass"] for a in subset),
            "pass_rate": round(
                sum(a["gate_pass"] for a in subset)
                / max(sum(a["chunks"] for a in subset), 1),
                3,
            ),
            "median_chars": statistics.median(
                [a["chunk_chars"]["median"] for a in subset]
            ),
            "table_ish_chunks": sum(a["table_ish_chunks"] for a in subset),
            "furniture_chunks": sum(a["furniture_chunks"] for a in subset),
            "replacement_chars": sum(a["replacement_chars"] for a in subset),
        }

    summary: dict[str, Any] = {
        "generated": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "max_chars": MAX_CHARS,
        "source_language": args.source_language,
        "documents": documents,
        "totals": totals,
    }

    with (out_dir / "chunks.jsonl").open("w", encoding="utf-8") as sink:
        for rec in all_records:
            sink.write(json.dumps(rec, ensure_ascii=False) + "\n")

    if args.judge:
        cases = sample_cases(all_records, args.judge_per_doc, args.seed)
        llm_cfg = _load_cfg(args.judge_llm_config).get(args.judge_section, {})
        llm_cfg = dict(llm_cfg)
        llm_cfg["model"] = args.judge_model or llm_cfg.get("model")
        if args.judge_base_url:
            llm_cfg["base_url"] = args.judge_base_url
        llm_cfg["max_tokens"] = 1024
        judge = ChunkJudge(llm_cfg, args.judge_workers)
        logger.info("judging %d chunks via %s", len(cases), judge.describe())
        lock = threading.Lock()
        verdicts: list[dict[str, Any]] = []
        with (
            (out_dir / "judge.jsonl").open("w", encoding="utf-8") as sink,
            ThreadPoolExecutor(max_workers=judge.workers) as pool,
        ):
            futures = [pool.submit(judge.judge, case) for case in cases]
            for future in futures:
                rec = future.result()
                verdicts.append(rec)
                with lock:
                    sink.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    sink.flush()
        arms: dict[str, dict[str, Any]] = {}
        for arm in ("digital", "ocr"):
            rows = [r for r in verdicts if r["arm"] == arm]
            if not rows:
                continue
            judged = len(rows)
            arms[arm] = {
                "judged": judged,
                "clean": sum(1 for r in rows if r["clean"]),
                "clean_rate": sum(1 for r in rows if r["clean"]) / judged,
                "ready": sum(1 for r in rows if r["translation_ready"]),
                "ready_rate": sum(1 for r in rows if r["translation_ready"]) / judged,
                "furniture": sum(1 for r in rows if r["has_furniture"]),
                "corruption": sum(1 for r in rows if r["has_corruption"]),
                "complete": sum(1 for r in rows if r["complete_sentences"]),
                "complete_rate": sum(1 for r in rows if r["complete_sentences"])
                / judged,
                "mean_score": statistics.fmean([r["score"] for r in rows]),
            }
        summary["judge"] = {
            "judge": judge.describe(),
            "cases": len(verdicts),
            "arms": arms,
            "rows": sorted(verdicts, key=lambda r: (r["doc"], r["arm"], r["idx"])),
        }

    (out_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    (out_dir / "summary.md").write_text(render_summary(summary), encoding="utf-8")
    logger.info("wrote %s", out_dir / "summary.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
