#!/usr/bin/env python3
"""Read-only quality audit of a cleaned translation CSV (source + target).

The cleaned export (`preprocessed_translations.csv` / a corpus copy of it) is
what the dataset consumer receives, so this tool measures the *export*, not the
pipeline's internal gate decisions. It answers one question per row: which of
the known defect classes does this chunk still carry?

The audit has two layers:

1. **Deterministic detectors** (every row, no network): regex/metric evidence
   for the thirteen defect classes recorded in
   `docs/QUALITY_REVIEW_ZH_PAPERS_2026-12-16.md`. Detectors reuse the
   pipeline's own measures where they exist (`preprocess_translations.word_count`,
   `cjk_kana_share`, `reference_entry_count`, thresholds from
   `preprocess_translations.yaml`; `source_gate.glyph_explosion_ratio`), so the
   audit reports the same quantities the gate does. Two signals need the whole
   document rather than one chunk (running headers repeat across a document's
   chunks; a sentence cut at a chunk boundary only shows up next to its
   neighbour), so rows are grouped by the `doc:chunk` id first.

2. **LLM judge** (opt-in, per row): the local chat-completions endpoint is
   asked to confirm or refute the detector hints and to report anything the
   detectors missed, issue by issue, with a short quote as evidence. Judge
   output is never trusted for math or for the hamza table: both stay
   deterministic (see `HAMZA_FIXES`).

Nothing here writes to the pipeline database, the chunk cache, the source PDFs,
or the input CSV. The only writes are below `--out-dir`:

    quality_audit_rows.jsonl    deterministic verdict per row (all rows)
    quality_audit_llm.jsonl     append-only LLM verdicts, keyed by row id
    quality_audit_summary.json  counts, per-domain matrix, top evidence
    quality_audit_report.md     the operator-facing report
    quality_audit_flagged.csv   only with --write-flagged

Re-running with the same `--out-dir` resumes the LLM stage from
`quality_audit_llm.jsonl`, so an interrupted prod run costs only the rows it
had not reached.

    # cheap shape of the data (no model calls; --llm-mode off is the default)
    uv run python scripts/audit_translation_quality.py \
        zh_papers_clean_translations.csv

    # full audit: deterministic pass + judge on candidate rows
    uv run python scripts/audit_translation_quality.py \
        zh_papers_clean_translations.csv --llm-mode candidates \
        --llm-config local_deepseek --model /models/deep --workers 12

Scope note (CONVENTIONS.md): this is an *investigation* tool, so it is allowed
to score instead of reject. If a rule found here is promoted to real filtering,
it belongs in `source_gate.py` (approver) or `preprocess_translations.yaml`
(postprocess) — never as a drop inside this script or a worker.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import logging
import os
import random
import re
import sys
import threading
import time
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import yaml

import preprocess_translations as pp
from source_gate import glyph_explosion_ratio
from translate_accounts import _make_client_for_env
from translate_batch import with_api_retry

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("audit_translation_quality")

# --------------------------------------------------------------------------
# Issue catalogue.  These ids are the audit's stable vocabulary: they appear in
# the JSONL, the summary, the flagged CSV and (later) any filtering config.
# Append-only — do not rename one after a report has been shared.
# --------------------------------------------------------------------------

ISSUE_OCR_CORRUPTION = "ocr_corruption"
ISSUE_TRUNCATED_SENTENCE = "truncated_sentence"
ISSUE_INTRA_WORD_LINEBREAK = "intra_word_linebreak"
ISSUE_RUNNING_HEADER_FOOTER = "running_header_footer"
ISSUE_PUBLICATION_METADATA = "publication_metadata"
ISSUE_AUTHOR_INFO = "author_info"
ISSUE_REFERENCE_LIST = "reference_list"
ISSUE_BROKEN_TABLE = "broken_table"
ISSUE_FIGURE_TABLE_CAPTION = "figure_table_caption"
ISSUE_TOO_SHORT = "too_short"
ISSUE_TOO_LONG_MULTI_TOPIC = "too_long_multi_topic"
ISSUE_WRONG_SOURCE_LANGUAGE = "wrong_source_language"
ISSUE_PERSIAN_HAMZA_OMISSION = "persian_hamza_omission"
ISSUE_FURNITURE_DOMINATED = "furniture_dominated"
ISSUE_CAPTION_ONLY = "caption_only"
ISSUE_SHORT_PAIR = "short_pair"
ISSUE_TABLE_ONLY = "table_only"

AUDIT_ISSUES: tuple[str, ...] = (
    ISSUE_OCR_CORRUPTION,
    ISSUE_TRUNCATED_SENTENCE,
    ISSUE_INTRA_WORD_LINEBREAK,
    ISSUE_RUNNING_HEADER_FOOTER,
    ISSUE_PUBLICATION_METADATA,
    ISSUE_AUTHOR_INFO,
    ISSUE_REFERENCE_LIST,
    ISSUE_BROKEN_TABLE,
    ISSUE_FIGURE_TABLE_CAPTION,
    ISSUE_TOO_SHORT,
    ISSUE_TOO_LONG_MULTI_TOPIC,
    ISSUE_WRONG_SOURCE_LANGUAGE,
    ISSUE_PERSIAN_HAMZA_OMISSION,
    ISSUE_FURNITURE_DOMINATED,
    ISSUE_CAPTION_ONLY,
    ISSUE_SHORT_PAIR,
    ISSUE_TABLE_ONLY,
)

ISSUE_LABELS: dict[str, str] = {
    ISSUE_OCR_CORRUPTION: "OCR / extraction character corruption",
    ISSUE_TRUNCATED_SENTENCE: "Sentence cut at the start or the end",
    ISSUE_INTRA_WORD_LINEBREAK: "Hard-wrapped lines inside words/sentences",
    ISSUE_RUNNING_HEADER_FOOTER: "Running header / footer / page number",
    ISSUE_PUBLICATION_METADATA: "DOI / ISSN / copyright / publisher block",
    ISSUE_AUTHOR_INFO: "Author email / affiliation / biography",
    ISSUE_REFERENCE_LIST: "Bibliography / reference list",
    ISSUE_BROKEN_TABLE: "Table with lost row/column structure",
    ISSUE_FIGURE_TABLE_CAPTION: "Figure / table caption record",
    ISSUE_TOO_SHORT: "Very short text (word, number, unit, fragment)",
    ISSUE_TOO_LONG_MULTI_TOPIC: "Over-long chunk, several unrelated topics",
    ISSUE_WRONG_SOURCE_LANGUAGE: "Non-Chinese source text",
    ISSUE_PERSIAN_HAMZA_OMISSION: "Persian hamza seat dropped",
    ISSUE_FURNITURE_DOMINATED: "Row is mostly page furniture, little content left",
    ISSUE_CAPTION_ONLY: "Row is nothing but figure/table captions",
    ISSUE_SHORT_PAIR: "Source too short to teach a translation",
    ISSUE_TABLE_ONLY: "Row is nothing but flattened table cells",
}

SOURCE = "source"
TARGET = "target"
PAIR = "pair"

# --------------------------------------------------------------------------
# Hamza table (issue 13).  The table itself lives in the pipeline module, next
# to the character map that used to fold these letters away, so the audit and
# `scripts/repair_persian_hamza.py` share one vocabulary: `PERSIAN_HAMZA_REPAIRS`
# is the reviewer's eight reported pairs, `PERSIAN_HAMZA_REPAIRS_OPTIONAL` adds
# seatless spellings that are also accepted in Persian.  Suffixed forms are
# matched by prefix (`مسیولیت‌ها` follows its `مسیولیت` stem).  This is a lexical
# rule on purpose: no model may "fix" Persian orthography inside a verdict.
# --------------------------------------------------------------------------

HAMZA_FIXES: tuple[tuple[str, str], ...] = (
    pp.PERSIAN_HAMZA_REPAIRS + pp.PERSIAN_HAMZA_REPAIRS_OPTIONAL
)

# --------------------------------------------------------------------------
# Regexes / character classes
# --------------------------------------------------------------------------

HAN_RE = pp.HAN_RE
KANA_RE = pp.KANA_RE
MATH_SPAN_RE = pp.MATH_SPAN_RE

THAI_RE = re.compile(r"[\u0e00-\u0e7f]")
HANGUL_RE = re.compile(r"[\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]")
CYRILLIC_RE = re.compile(r"[\u0400-\u04ff]")
GREEK_RE = re.compile(r"[\u0370-\u03ff]")
LATIN_RE = re.compile(r"[A-Za-z]")
REPLACEMENT_RE = re.compile("\ufffd")
PRIVATE_USE_RE = re.compile(
    r"[\ue000-\uf8ff\U000f0000-\U000ffffd\U00100000-\U0010fffd]"
)
REPEATED_CHAR_RUN_RE = re.compile(r"(\w)\1{7,}")
# Runs of four or more symbol characters are usually a smashed formula or a
# lost table rule; math spans are stripped before this runs.
SYMBOL_RUN_RE = re.compile(r"(?<!\w)[^\w\s\u3000]{4,}(?!\w)")

# A line that ends a sentence or a heading.  Removing math keeps `$x=1$` from
# looking like an unterminated sentence.
TERMINAL_PUNCT = "。！？!?.;；:：…”\"'»›」』）)】》〉、,，"
SECTION_HEADING_RE = re.compile(
    r"^\s*(?:"
    r"[一二三四五六七八九十]+[、.．]"          # 一、 二.
    r"|\d+(?:\.\d+)*[.、．]?\s"                # 1.  2.3
    r"|第[一二三四五六七八九十百\d]+[章节節篇部]"  # 第2章
    r"|[（(]\d+[)）]"                          # (1)
    r"|[表图図]\s*\d+"                         # 表2 / 图3
    r"|[۰-۹\d]+[.)]"                           # Persian numbering
    r"|(?:فصل|بخش|پیوست)"                      # Persian headings
    r")"
)
PAGE_NUMBER_LINE_RE = re.compile(
    r"^\s*(?:\d{1,4}|[-–—─]\s*\d{1,4}\s*[-–—─]|[（(]\s*\d{1,4}\s*[)）])\s*$"
)
# Journal page footers that carry the printed page label next to the number,
# e.g. "( 717 ) 175" or "― 54―". In this export the footer is often glued to
# the last content line, so the suffix pattern doubles as a stripper.
_FOOTER_BODY = (
    r"(?:"
    r"[（(]\s*\d{1,4}\s*[)）]\s*\d{1,4}"
    r"|\d{1,4}\s*[（(]\s*\d{1,4}\s*[)）]"
    r"|[―—–─]\s*\d{1,4}\s*[―—–─]"
    r")"
)
FOOTER_SUFFIX_RE = re.compile(_FOOTER_BODY + r"\s*$")
FOOTER_LINE_RE = re.compile(r"^\s*" + _FOOTER_BODY + r"\s*$")
RULE_LINE_RE = re.compile(r"^\s*[-–—─=_.·*~]{2,}\s*$")
DOI_RE = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Za-z0-9]+")
ISSN_RE = re.compile(r"\b(?:E-?|P-?|e-?)?ISSN\b|\bISSN\s*[:：]?\s*\d{4}-?\d{3}[\dXx]")
ISBN_RE = re.compile(r"\bISBN\b")
COPYRIGHT_RE = re.compile(r"©|Copyright|版权所有|版權所有|All rights reserved")
PUBLICATION_LINE_RE = re.compile(
    r"(?<![A-Za-z])(?:DOI|ISSN|ISBN|Accepted|Received|Published|Copyright)"
    r"(?![A-Za-z])|©|中图分类号|中圖分類號|文章编号|文章編號|文献标识码|"
    r"文献标志码|引用格式|第\s*\d+\s*卷|第\s*\d+\s*期|收稿日期|修回日期",
    re.IGNORECASE,
)
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
ORCID_RE = re.compile(r"\b\d{4}-\d{4}-\d{4}-\d{3}[\dXx]\b")
AUTHOR_BIO_RE = re.compile(
    r"作者简介|作者簡介|通讯作者|通訊作者|作者单位|作者單位|"
    r"Corresponding author|About the author|"
    r"\d{4}\s*年\s*生|生于\s*\d{4}"
)
BIO_ROLE_RE = re.compile(r"博士|教授|研究员|研究員|副教授|讲师|講師|硕士|碩士")
FIGURE_CAPTION_SRC_RE = re.compile(
    r"(?:^|[\s。；;])"
    r"(?:图|圖|図|Fig(?:ure)?\.?|Table|Tab\.)\s*\d+(?:[.\-–]\d+)?",
    re.IGNORECASE,
)
FIGURE_CAPTION_TGT_RE = re.compile(
    r"(?:^|[\s.؛;])(?:شکل|تصویر|نمودار|جدول)\s*[۰-۹\d]+"
)
REFERENCE_HEADING_RE = re.compile(
    r"^\s*(?:参考文献|參考文獻|引用文献|引用文獻|References|REFERENCES|"
    r"Bibliography|Works Cited|مراجع|منابع)\s*$"
)
REFERENCE_ENTRY_RE = re.compile(
    r"^\s*\[\d+\]|"
    r"\b(?:19|20)\d{2}[a-z]?\b.*(?:pp?\.|vol\.|no\.|\d+[--–]\d+)|"
    r"^\s*\d{1,3}[.、]\s*[\u4e00-\u9fff]{2,}"
)
TABLE_PIPE_RE = re.compile(r"\|")
TABLE_TAB_RE = re.compile(r"\t")
NUMERIC_CELL_RE = re.compile(r"^[\s\d.,%+\-–±()（）/٫٬۰-۹]+$")
AFFILIATION_RE = re.compile(
    r"大学|大學|学院|學院|研究所|研究院|实验室|實驗室|中心|系\b|"
    r"University|Institute|College|Department|School|Laboratory|Faculty|"
    r"Center|Centre",
    re.IGNORECASE,
)
LATIN_WORD_RE = re.compile(r"[A-Za-z]{2,}")


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------


def _cfg(cfg: dict | None, path: str, default: Any) -> Any:
    """Read a dotted config path, tolerating a missing/partial config."""
    if not cfg:
        return default
    value = pp.cfg_get(cfg, path, default)
    return default if value is None else value


def strip_math(text: str) -> str:
    return MATH_SPAN_RE.sub(" ", text or "")


def text_lines(text: str) -> list[str]:
    return [line.strip() for line in (text or "").splitlines() if line.strip()]


def _clip(text: str, width: int = 300) -> str:
    """One-line evidence snippet: newlines escaped, middle cut out."""
    flat = " ".join((text or "").split())
    if len(flat) <= width:
        return flat
    head = width * 2 // 3
    tail = width - head
    return f"{flat[:head]} … {flat[-tail:]}"


def _quote_around(text: str, index: int, width: int = 160) -> str:
    start = max(0, index - width // 2)
    return _clip(text[start : index + width // 2], width)


def split_row_id(row_id: str) -> tuple[str, int]:
    """`12:7` -> (`12`, 7).  The export id is `document_id:chunk_idx`."""
    doc, _, chunk = str(row_id).partition(":")
    try:
        chunk_idx = int(chunk)
    except ValueError:
        chunk_idx = -1
    return doc, chunk_idx


def _ends_open(line: str) -> bool:
    """True when a line stops mid-sentence (no terminal punctuation)."""
    stripped = line.rstrip()
    if not stripped:
        return False
    return stripped[-1] not in TERMINAL_PUNCT


def _is_heading(line: str) -> bool:
    """A short opener that reads as a title/heading, not prose or a page number."""
    if PAGE_NUMBER_LINE_RE.match(line):
        return False
    return bool(SECTION_HEADING_RE.match(line)) or len(line) <= 12


NUMBERED_HEADING_RE = re.compile(
    r"^\s*(?:"
    r"\d+(?:\.\d+)+"                        # 3.1 / 4.2.1
    r"|\d+[.、．]\s"                        # 1. 2.
    r"|第[一二三四五六七八九十百\d]+[章节節篇部]"  # 第2章
    r"|[一二三四五六七八九十]+[、.．]"        # 一、
    r")"
)


def _snip_hits(pattern: re.Pattern[str], text: str, limit: int = 3) -> list[str]:
    out = []
    for match in pattern.finditer(text or ""):
        out.append(_quote_around(text, match.start()))
        if len(out) >= limit:
            break
    return out


def _hit(
    issue: str,
    field_name: str,
    score: float,
    evidence: Iterable[str],
    metrics: dict[str, float] | None = None,
) -> dict[str, Any]:
    return {
        "issue": issue,
        "field": field_name,
        "score": round(float(score), 3),
        "evidence": [e for e in evidence if e][:3],
        "metrics": {k: round(float(v), 4) for k, v in (metrics or {}).items()},
    }


# --------------------------------------------------------------------------
# Document-level context: running headers and chunk-boundary continuity
# --------------------------------------------------------------------------


@dataclass
class RowContext:
    """Cross-row facts one chunk cannot establish on its own."""

    repeated_lines: frozenset[str] = frozenset()
    doc_chunk_count: int = 0
    header_line_counts: dict[str, int] = field(default_factory=dict)
    prev_tail: str | None = None
    next_head: str | None = None


def _header_candidate(line: str) -> bool:
    if len(line) < 2 or len(line) > 80:
        return False
    if line[-1] in "。！？!?." and len(line) > 30:
        return False
    # A repeated *content* word is not a running header. Real running heads
    # carry a journal name with a volume/date, a page number, or at least a
    # dozen characters ("立命館国際研究 35-4,March 2023").
    if not (re.search(r"[\dA-Za-z]", line) or len(line) >= 12):
        return False
    return not SECTION_HEADING_RE.match(line) or bool(PAGE_NUMBER_LINE_RE.match(line))


def build_doc_contexts(rows: list[dict[str, str]]) -> dict[str, RowContext]:
    """Group rows by document and collect repeated lines + neighbours.

    A running header/footer repeats in a large share of one document's chunks;
    prose almost never does (the dedup pass happens at row level, so genuinely
    repeated prose would have been rejected earlier).  `prev_tail` / `next_head`
    are only filled when a neighbour exists, so the truncated-sentence detector
    can prove a continuation instead of guessing.
    """
    by_doc: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for row in rows:
        doc, chunk_idx = split_row_id(row.get("id", ""))
        by_doc[doc].append((chunk_idx, row.get("id", "")))
    by_id = {row.get("id", ""): row for row in rows}

    contexts: dict[str, RowContext] = {}
    for doc, entries in by_doc.items():
        entries.sort(key=lambda item: item[0])
        line_counts: Counter[str] = Counter()
        for _, row_id in entries:
            src = by_id[row_id].get("en", "") or ""
            seen_here = set()
            for line in text_lines(src):
                if line in seen_here or not _header_candidate(line):
                    continue
                seen_here.add(line)
                line_counts[line] += 1
        chunk_count = len(entries)
        # A header appears in *several* chunks but need not reach all of them
        # (its line may also land at a chunk tail). Two chunks is the floor.
        min_repeat = 2 if chunk_count < 5 else max(2, int(chunk_count * 0.10))
        repeated = frozenset(
            line for line, count in line_counts.items() if count >= min_repeat
        )
        for position, (_, row_id) in enumerate(entries):
            prev_id = entries[position - 1][1] if position > 0 else None
            next_id = (
                entries[position + 1][1] if position + 1 < len(entries) else None
            )
            prev_tail = None
            if prev_id is not None:
                prev_lines = _content_lines(
                    by_id[prev_id].get("en", ""),
                    RowContext(repeated_lines=repeated),
                )
                if prev_lines and _ends_open(prev_lines[-1]):
                    prev_tail = prev_lines[-1]
            next_head = None
            if next_id is not None:
                next_lines = _content_lines(
                    by_id[next_id].get("en", ""),
                    RowContext(repeated_lines=repeated),
                )
                next_head = next_lines[0] if next_lines else None
            contexts[row_id] = RowContext(
                repeated_lines=repeated,
                doc_chunk_count=chunk_count,
                header_line_counts={line: line_counts[line] for line in repeated},
                prev_tail=prev_tail,
                next_head=next_head,
            )
    return contexts


# --------------------------------------------------------------------------
# Detectors.  Each returns a list of hit dicts (empty when nothing matches).
# --------------------------------------------------------------------------


def detect_ocr_corruption(src: str, tgt: str, cfg: dict | None) -> list[dict]:
    hits = []
    for field_name, text in ((SOURCE, src), (TARGET, tgt)):
        body = strip_math(text)
        if not body.strip():
            continue
        replacement = len(REPLACEMENT_RE.findall(body))
        private = len(PRIVATE_USE_RE.findall(body))
        other_control = sum(
            1
            for ch in body
            if unicodedata.category(ch) == "Cc" and ch not in "\n\t\r"
        )
        symbol_runs = SYMBOL_RUN_RE.findall(body)
        repeated = REPEATED_CHAR_RUN_RE.findall(body)
        explosion = glyph_explosion_ratio(text)
        metrics = {
            "replacement_chars": replacement,
            "private_use_chars": private,
            "control_chars": other_control,
            "symbol_runs": len(symbol_runs),
            "repeated_char_runs": len(repeated),
            "glyph_explosion": explosion,
        }
        evidence: list[str] = []
        if replacement:
            evidence.append(
                _quote_around(body, body.index("\ufffd"))
            )
        if private:
            evidence.append(_quote_around(body, PRIVATE_USE_RE.search(body).start()))
        if other_control:
            index = next(
                i
                for i, ch in enumerate(body)
                if unicodedata.category(ch) == "Cc" and ch not in "\n\t\r"
            )
            evidence.append(_quote_around(body, index))
        if symbol_runs:
            evidence.append(_clip(" | ".join(symbol_runs[:4]), 120))
        if repeated:
            evidence.append(_clip(" | ".join(repeated[:3]), 120))
        corrupt = (
            replacement > 0
            or private > 0
            or other_control > 0
            or len(symbol_runs) >= 3
            or len(repeated) >= 2
            or explosion >= 0.5
        )
        if corrupt:
            score = min(
                1.0,
                0.3 * bool(replacement)
                + 0.2 * bool(private)
                + 0.2 * bool(other_control)
                + 0.15 * (len(symbol_runs) >= 3)
                + 0.15 * (len(repeated) >= 2)
                + 0.3 * (explosion >= 0.5),
            )
            hits.append(_hit(ISSUE_OCR_CORRUPTION, field_name, score, evidence, metrics))
    return hits


def _strip_trailing_footer(line: str) -> str:
    """Remove a page footer glued to the end of a content line."""
    line = (line or "").rstrip()
    while True:
        stripped = FOOTER_SUFFIX_RE.sub("", line).strip()
        if stripped == line or not stripped:
            return stripped
        line = stripped


def _content_lines(text: str, ctx: RowContext | None) -> list[str]:
    """Chunk lines without the running header/footer furniture.

    A page footer is glued to the last line of many chunks ("( 717 ) 175"), so
    judging sentence completeness on the raw last line would report a cut on
    every chunk that ends a page.
    """
    lines = text_lines(text)
    if not lines:
        return []
    repeated = (ctx.repeated_lines if ctx else frozenset())
    content: list[str] = []
    for line in lines:
        if line in repeated:
            continue
        if PAGE_NUMBER_LINE_RE.match(line) or RULE_LINE_RE.match(line):
            continue
        stripped = _strip_trailing_footer(line)
        if stripped:
            content.append(stripped)
    return content or lines


FURNITURE_CODE_RE = re.compile(r"[A-Z]{1,3}\d{2,4}(?:\.\d+)?\s*$")


def _is_furniture_line(line: str) -> bool:
    """A trailing metadata/address line, not prose that got cut.

    Rows that end on a DOI, a library classification code or an institutional
    address are reported under publication_metadata / author_info; counting
    them as a sentence cut too would double-report the same line.
    """
    if PUBLICATION_LINE_RE.search(line) or EMAIL_RE.search(line):
        return True
    if ORCID_RE.search(line):
        return True
    if re.search(r"(?:شماره|کد)\s*(?:طبقه‌بندی|شناسایی)", line):
        return True
    if re.search(r"\b\d{6}\b", line) and len(line) <= 120:
        return True
    if FURNITURE_CODE_RE.search(line):
        return True
    return False


def _ends_mid_sentence(text: str, lines: list[str]) -> bool:
    """The last content line stops mid-sentence rather than at a boundary.

    An isolated trailing title ("«مردم‌مندی»: مفهومی مدرن …") has no full stop
    either, but it is a heading, not a cut.
    """
    last = lines[-1]
    if len(last) < 10 or not _ends_open(last) or _is_heading(last):
        return False
    if _is_furniture_line(last):
        return False
    trailing_block = text_lines(re.split(r"\n\s*\n", text or "")[-1])
    if (
        len(trailing_block) <= 1
        and len(last) <= 80
        and not re.search(r"[，,؛;。！？!?.;]", last)
    ):
        return False
    return True


def detect_truncated_sentence(
    src: str, tgt: str, cfg: dict | None, ctx: RowContext | None
) -> list[dict]:
    hits = []
    ctx = ctx or RowContext()
    for field_name, text in ((SOURCE, src), (TARGET, tgt)):
        lines = _content_lines(text, ctx if field_name == SOURCE else None)
        if not lines:
            continue
        first, last = lines[0], lines[-1]
        evidence: list[str] = []
        metrics: dict[str, float] = {}
        ends_mid = _ends_mid_sentence(text, lines)
        starts_mid = False
        if field_name == SOURCE and ctx.prev_tail and len(first) >= 2:
            # The previous chunk of the same document ended without terminal
            # punctuation and this one opens without a heading marker: the cut
            # is a chunk boundary, not a paragraph.
            starts_mid = len(ctx.prev_tail) >= 10 and not (
                _is_heading(first) or first[0] in "「『（(《"
            )
            if starts_mid:
                evidence.append("opens as a continuation of: " + _clip(ctx.prev_tail, 120))
                metrics["prev_chunk_ends_open"] = 1.0
        if ends_mid and field_name == SOURCE and ctx.next_head:
            metrics["next_chunk_continues"] = float(
                not _is_heading(ctx.next_head) and bool(ctx.next_head)
            )
        if ends_mid:
            evidence.append("ends open: " + _clip(last, 140))
        if starts_mid:
            evidence.append("starts mid-sentence: " + _clip(first, 140))
        if ends_mid or starts_mid:
            score = 0.5 if (ends_mid and not starts_mid) else 0.85
            if starts_mid and ends_mid:
                score = 0.95
            hits.append(
                _hit(ISSUE_TRUNCATED_SENTENCE, field_name, score, evidence, metrics)
            )
    return hits


def detect_intra_word_linebreak(
    src: str, tgt: str, cfg: dict | None
) -> list[dict]:
    """PDF hard-wrapping: a line break where the sentence continues.

    Two distinct shapes, one issue id:

    * ``break_inside_word`` — the break splits a word: a ZWNJ prefix (`می`) is
      left at a line end, or a Latin word is hyphen-broken.
    * ``wrapped_sentence_line`` — the break falls between two words of the same
      sentence (line does not end with terminal punctuation). The export should
      join those lines; a newline there is extraction noise, not structure.
    """
    hits = []
    min_chars = int(_cfg(cfg, "filters.length_filter.min_en_chars", 1))
    for field_name, text in ((SOURCE, src), (TARGET, tgt)):
        if len(text or "") < max(min_chars, 80):
            continue
        lines = text_lines(text)
        if len(lines) < 3:
            continue
        wrapped = 0
        eligible = 0
        for index, line in enumerate(lines[:-1]):
            if len(line) < 8:
                continue
            eligible += 1
            if _ends_open(line) and not RULE_LINE_RE.match(line):
                wrapped += 1
        ratio = wrapped / eligible if eligible else 0.0
        word_split: list[str] = []
        for index, line in enumerate(lines[:-1]):
            nxt = lines[index + 1]
            if line.endswith(("می", "نمی")) and nxt and not nxt[0].isspace():
                word_split.append(f"{line[-12:]}⏎{nxt[:12]}")
            elif line.endswith("-") and LATIN_RE.match(nxt[0]) and LATIN_RE.search(line[-2:]):
                word_split.append(f"{line[-14:]}⏎{nxt[:14]}")
        if ratio >= 0.5 and wrapped >= 2:
            hits.append(
                _hit(
                    ISSUE_INTRA_WORD_LINEBREAK,
                    field_name,
                    0.4 + 0.4 * min(1.0, ratio),
                    [
                        f"{wrapped}/{eligible} internal breaks fall mid-sentence",
                        *[f"…{line[-40:]}" for line in lines[:2] if _ends_open(line)],
                    ],
                    {"wrapped_ratio": ratio, "wrapped_lines": wrapped},
                )
            )
        elif word_split:
            hits.append(
                _hit(
                    ISSUE_INTRA_WORD_LINEBREAK,
                    field_name,
                    0.8,
                    word_split[:3],
                    {"word_split_breaks": len(word_split)},
                )
            )
    return hits


def detect_running_header_footer(
    src: str, cfg: dict | None, ctx: RowContext | None
) -> list[dict]:
    ctx = ctx or RowContext()
    lines = text_lines(src)
    if not lines:
        return []
    evidence: list[str] = []
    metrics: dict[str, float] = {}
    repeated_here = [line for line in lines if line in ctx.repeated_lines]
    # Headers and footers only ever sit at the top or the bottom of a page, so
    # a bare number in the middle of a chunk is a table/equation value.
    edge_lines = list(dict.fromkeys([lines[0], lines[-1]]))
    page_lines = [
        line
        for line in edge_lines
        if PAGE_NUMBER_LINE_RE.match(line) or FOOTER_LINE_RE.match(line)
    ]
    rule_lines = [line for line in lines if RULE_LINE_RE.match(line)]
    if repeated_here:
        evidence.extend(_clip(line, 120) for line in repeated_here[:3])
        metrics["repeated_header_lines"] = len(repeated_here)
        counts = ctx.header_line_counts or {}
        metrics["max_repeat"] = max(
            (counts.get(line, 0) for line in repeated_here), default=0
        )
    if page_lines:
        evidence.extend(_clip(line, 60) for line in page_lines[:2])
        metrics["page_number_lines"] = len(page_lines)
    if rule_lines:
        metrics["rule_lines"] = len(rule_lines)
    if repeated_here or page_lines:
        score = min(
            1.0,
            0.7 * bool(repeated_here) + 0.15 * bool(page_lines) + 0.15 * bool(rule_lines),
        )
        return [
            _hit(
                ISSUE_RUNNING_HEADER_FOOTER,
                SOURCE,
                score,
                evidence,
                metrics,
            )
        ]
    return []


_FURNITURE_POSTAL_RE = re.compile(r"\b\d{6}\b\s*$")
_FURNITURE_AFFILIATION_RE = re.compile(
    r"大学|大學|学院|學院|研究所|研究院|重點實驗室|重点实验室|公司|集團|集团|"
    r"University|College|Institute|دانشگاه|پژوهشگاه"
)
_FURNITURE_AUTHOR_START_RE = re.compile(
    r"^(?:作者简介|作者簡介|通讯作者|通訊作者|作者单位|作者單位|"
    r"Corresponding author|About the author|نویسندهٔ مسئول|نویسنده مسئول)"
)
_FURNITURE_RULE_RE = re.compile(r"^(?=.*[-–—─=_.·*~])[\s\-–—─=_.·*~]{2,}$")
_FURNITURE_METADATA_RE = re.compile(
    r"(?<![A-Za-z])(?:DOI|ISSN|ISBN|Accepted|Received|Published|Copyright)(?![A-Za-z])"
    r"|©|版权所有|版權所有|All rights reserved|中图分类号|中圖分類號|文章编号|文章編號"
    r"|文献标识码|文献标志码|引用格式|第\s*\d+\s*[卷期]|收稿日期|修回日期",
    re.IGNORECASE,
)


def furniture_kind(line: str, repeated: frozenset[str], edge: bool) -> str | None:
    """Mirror of `preprocess_translations.furniture_line_kind` (issues 4/5/6).

    Duplicated on purpose: the audit re-derives everything from the CSV and must
    not depend on the cleaning code it audits. The two definitions are kept
    identical line for line so the measured precision describes the rule that is
    actually applied.
    """
    text = line.strip()
    if not text:
        return None
    if _FURNITURE_RULE_RE.match(text):
        return "page"
    if edge and (PAGE_NUMBER_LINE_RE.match(text) or FOOTER_LINE_RE.match(text)):
        return "page"
    if text in repeated:
        return "repeated"
    if _FURNITURE_AUTHOR_START_RE.match(text):
        return "author"
    if EMAIL_RE.search(text) and len(text) <= 100:
        return "author"
    if (
        _FURNITURE_POSTAL_RE.search(text)
        and _FURNITURE_AFFILIATION_RE.search(text)
        and len(text) <= 80
    ):
        return "author"
    if (
        _FURNITURE_METADATA_RE.search(text)
        and len(text) <= 120
        and not text.endswith(("。", "！", "？"))
    ):
        return "metadata"
    if _FURNITURE_AFFILIATION_RE.search(text) and len(text) <= 40 and not text.endswith("。"):
        return "author"
    return None


def detect_furniture_dominated(
    src: str, cfg: dict | None, ctx: RowContext | None
) -> list[dict]:
    """A chunk that is mostly page furniture with almost nothing else left."""
    ctx = ctx or RowContext()
    lines = text_lines(src)
    if not lines:
        return []
    total = sum(len(line) for line in lines)
    if not total:
        return []
    repeated = ctx.repeated_lines
    kinds: Counter[str] = Counter()
    furniture_chars = 0
    content_lines: list[str] = []
    evidence: list[str] = []
    last = len(lines) - 1
    for index, line in enumerate(lines):
        kind = furniture_kind(line, repeated, index in (0, last))
        if kind is None:
            content_lines.append(line)
            continue
        furniture_chars += len(line)
        kinds[kind] += 1
        if len(evidence) < 3:
            evidence.append(f"{kind}: {_clip(line, 100)}")
    share = furniture_chars / total
    content_chars = total - furniture_chars
    knobs = (cfg or {}).get("filters", {}).get("furniture_dominated", {})
    floor = float(knobs.get("max_share", 0.5))
    max_content = int(knobs.get("max_content_chars", 600))
    max_line = int(knobs.get("max_content_line_chars", 20))
    if share < floor or content_chars > max_content:
        return []
    # A title page is mostly masthead but the title and the author names are
    # content, so a sentence end or a line long enough to be a title keeps the
    # row. Only a chunk whose remaining lines are all fragments is dropped.
    if any(line.endswith(("。", "！", "？", "؛")) for line in content_lines):
        return []
    if any(len(line) > max_line for line in content_lines):
        return []
    return [
        _hit(
            ISSUE_FURNITURE_DOMINATED,
            SOURCE,
            round(share, 2),
            evidence,
            {
                "furniture_share": round(share, 3),
                "furniture_chars": furniture_chars,
                "content_chars": content_chars,
                "longest_content_line": max((len(line) for line in content_lines), default=0),
                **{f"lines_{kind}": count for kind, count in kinds.items()},
            },
        )
    ]


# A caption starts with its number: 图4, 表 2, Fig. 3, Table 1, 図2. The
# existing figure/table detector omits 表 on purpose (it reports ``表`` mentions
# in prose), so this narrow rule carries its own marker set.
CAPTION_LINE_RE = re.compile(
    r"^\s*(?:图|圖|図|表|Fig(?:ure)?\.?|Table|Tab\.?)\s*[\d０-９]+", re.IGNORECASE
)


def detect_caption_only(src: str, tgt: str, cfg: dict | None) -> list[dict]:
    """The whole source is a figure or table caption and nothing else.

    Issue 9 at precision 0.36 is mostly a caption line *inside* a body chunk;
    cutting that line out would leave a Persian sentence with no source, which
    is why only the chunk that is caption and nothing else is flagged here.
    """
    lines = text_lines(src)
    if not lines or not all(CAPTION_LINE_RE.match(line) for line in lines):
        return []
    total = sum(len(line) for line in lines)
    if total > int(_cfg(cfg, "filters.caption_only.max_chars", 160)):
        return []
    if any(line.endswith(("。", "！", "？")) for line in lines):
        return []
    return [
        _hit(
            ISSUE_CAPTION_ONLY,
            SOURCE,
            round(min(1.0, 0.5 + total / 320), 2),
            [_clip(line, 140) for line in lines[:3]],
            {"lines": len(lines), "chars": total},
        )
    ]


def detect_short_pair(src: str, tgt: str, cfg: dict | None) -> list[dict]:
    """The source is too thin to teach anything, in characters rather than words.

    Issue 10's floor never fires because a Chinese clause is one whitespace
    token. Readers of CJK count characters, so this does too, and it asks for a
    sentence-ending punctuation mark or a real length before a row is kept.
    """
    lines = text_lines(src)
    compact = re.sub(r"\s+", "", src or "")
    floor = int(_cfg(cfg, "filters.short_pair.min_source_chars", 10))
    if len(compact) >= floor:
        return []
    if any(line.endswith(("。", "！", "？")) for line in lines):
        return []
    return [
        _hit(
            ISSUE_SHORT_PAIR,
            PAIR,
            round(1.0 - len(compact) / max(floor, 1), 2),
            [_clip(src, 100), _clip(tgt, 100)],
            {"source_chars": len(compact), "source_lines": len(lines)},
        )
    ]


def detect_publication_metadata(src: str, tgt: str, cfg: dict | None) -> list[dict]:
    hits = []
    for field_name, text in ((SOURCE, src), (TARGET, tgt)):
        lines = text_lines(text)
        if not lines:
            continue
        total = sum(len(line) for line in lines) or 1
        meta_lines = [line for line in lines if PUBLICATION_LINE_RE.search(line)]
        meta_chars = sum(len(line) for line in meta_lines)
        doi = len(DOI_RE.findall(text))
        issn = len(ISSN_RE.findall(text))
        isbn = len(ISBN_RE.findall(text))
        copyright_hits = len(COPYRIGHT_RE.findall(text))
        if not (doi or issn or isbn or copyright_hits or meta_lines):
            continue
        share = meta_chars / total
        dominated = share >= 0.5 or (
            len(meta_lines) >= 2 and share >= 0.25
        )
        # A single DOI in a long prose chunk is a citation, not a metadata
        # block. Require either dominance or two hard identifiers.
        hard = doi >= 2 or issn or isbn or copyright_hits >= 2
        if not (dominated or hard):
            continue
        evidence = [*(_clip(line, 140) for line in meta_lines[:2])]
        if doi:
            evidence.append(_snip_hits(DOI_RE, text, 1)[0])
        if copyright_hits:
            evidence.append(_snip_hits(COPYRIGHT_RE, text, 1)[0])
        hits.append(
            _hit(
                ISSUE_PUBLICATION_METADATA,
                field_name,
                min(1.0, 0.4 + share),
                evidence,
                {
                    "metadata_line_share": share,
                    "doi": doi,
                    "issn": issn,
                    "isbn": isbn,
                    "copyright": copyright_hits,
                },
            )
        )
    return hits


def detect_author_info(src: str, tgt: str, cfg: dict | None) -> list[dict]:
    hits = []
    for field_name, text in ((SOURCE, src), (TARGET, tgt)):
        lines = text_lines(text)
        if not lines:
            continue
        email = EMAIL_RE.findall(text)
        orcid = ORCID_RE.findall(text)
        bio = AUTHOR_BIO_RE.findall(text)
        role = BIO_ROLE_RE.findall(text)
        affil_lines = [line for line in lines if AFFILIATION_RE.search(line)]
        total = sum(len(line) for line in lines) or 1
        affil_share = sum(len(line) for line in affil_lines) / total
        bio_like = [line for line in lines if AUTHOR_BIO_RE.search(line)]
        evidence: list[str] = []
        metrics = {
            "emails": len(email),
            "orcid": len(orcid),
            "bio_markers": len(bio),
            "role_titles": len(role),
            "affiliation_line_share": affil_share,
        }
        if email:
            evidence.append(_clip(", ".join(email[:3]), 120))
        if bio:
            evidence.append(_clip(" ".join(bio[:2]), 120))
        if bio_like:
            evidence.append(_clip(bio_like[0], 140))
        if role and not evidence:
            role_lines = [line for line in lines if BIO_ROLE_RE.search(line)]
            evidence.extend(_clip(line, 120) for line in role_lines[:2])
        # Affiliation lines are only a defect when they arrive as a block
        # (authors + institutions), not when prose mentions a university.
        address_marker = bool(
            re.search(r"邮编|郵編|地址|大学路|学院路|@", text)
        )
        block = (
            len(affil_lines) >= 2
            and affil_share >= 0.3
            and (address_marker or role or email)
        )
        if block:
            evidence.extend(_clip(line, 120) for line in affil_lines[:2])
        # A biography is a person's life paragraph: role titles plus birth year
        # or an explicit "author bio" marker.
        biography = len(bio) >= 2 or (
            "作者简介" in text or "作者簡介" in text or "About the author" in text
        )
        if email or orcid or biography or block or len(role) >= 4:
            score = min(
                1.0,
                0.4 * bool(email or orcid)
                + 0.4 * bool(biography)
                + 0.3 * bool(block)
                + 0.1 * (len(role) >= 4),
            )
            hits.append(
                _hit(ISSUE_AUTHOR_INFO, field_name, score, evidence, metrics)
            )
    return hits


def detect_reference_list(src: str, tgt: str, cfg: dict | None) -> list[dict]:
    hits = []
    min_entries = int(
        _cfg(cfg, "filters.reference_filter.min_reference_entries", 3)
    )
    min_density = float(
        _cfg(cfg, "filters.reference_filter.min_entry_density_per_1k", 6.0)
    )
    for field_name, text in ((SOURCE, src), (TARGET, tgt)):
        entries = pp.reference_entry_count(text)
        density = entries / (len(text) / 1000) if text else 0.0
        heading = any(
            REFERENCE_HEADING_RE.match(line) for line in text_lines(text)
        )
        bracket_ids = len(re.findall(r"\[\d{1,3}\]", text))
        numbered = len(REFERENCE_ENTRY_RE.findall(text))
        evidence: list[str] = []
        if heading:
            evidence.append("reference heading present")
        evidence.extend(
            _clip(line, 120) for line in text_lines(text) if REFERENCE_ENTRY_RE.match(line)
        )
        dominated = entries >= min_entries and (
            density >= min_density or heading
        )
        if dominated or (heading and bracket_ids >= 3):
            hits.append(
                _hit(
                    ISSUE_REFERENCE_LIST,
                    field_name,
                    min(1.0, 0.4 + density / max(min_density, 1.0)),
                    evidence,
                    {
                        "reference_entries": entries,
                        "entry_density_per_1k": density,
                        "bracket_ids": bracket_ids,
                        "numbered_lines": numbered,
                        "heading": float(heading),
                    },
                )
            )
    return hits


def _preserved_table(lines: list[str], pattern: re.Pattern, sep: str) -> bool:
    """True when the delimited rows keep their columns.

    A pipe or tab table that arrived intact is not `broken_table` — the
    extractor kept both the cells and the columns, and the judge said so for
    every target-side markdown table the old rule flagged. Broken means the
    delimiters survived and the structure did not, e.g. a header row and no
    data, or rows of unequal width.
    """
    rows = [line for line in lines if len(pattern.findall(line)) >= 2]
    if len(rows) < 2:
        return False
    widths = {len(line.split(sep)) for line in rows}
    return len(widths) == 1 and widths.pop() >= 3


def detect_broken_table(src: str, tgt: str, cfg: dict | None) -> list[dict]:
    """Column structure lost on the way out of the PDF.

    After whitespace collapse a table survives only as a run of tiny isolated
    lines (one cell per line) or as a numeric grid. Pipe/tab markup is the
    other shape: the extractor kept the delimiters but not the semantics.
    """
    hits = []
    for field_name, text in ((SOURCE, src), (TARGET, tgt)):
        lines = text_lines(text)
        if len(lines) < 3:
            continue
        pipe_rows = 0 if _preserved_table(lines, TABLE_PIPE_RE, "|") else sum(
            1 for line in lines if len(TABLE_PIPE_RE.findall(line)) >= 2
        )
        tab_rows = 0 if _preserved_table(lines, TABLE_TAB_RE, "\t") else sum(
            1 for line in lines if len(TABLE_TAB_RE.findall(line)) >= 2
        )
        # After whitespace collapse a table cell becomes its own tiny line.
        # Only mostly-numeric cells count: a short line that merely mentions a
        # number is a heading or a caption, not a table cell.
        cell_lines = {
            line
            for line in lines
            if len(line) <= 16
            and pp.digit_ratio(line) >= 0.35
            and not FIGURE_CAPTION_SRC_RE.match(line)
            and not FIGURE_CAPTION_TGT_RE.match(line)
            and not line.endswith(TERMINAL_PUNCT)
        }
        numeric_cells = [
            line for line in lines if NUMERIC_CELL_RE.fullmatch(line) and line.strip()
        ]
        run = _longest_run([line in cell_lines for line in lines])
        cell_share = len(cell_lines) / len(lines)
        evidence: list[str] = []
        if cell_lines:
            evidence.extend(_clip(line, 60) for line in list(cell_lines)[:3])
        elif numeric_cells:
            evidence.extend(_clip(line, 60) for line in numeric_cells[:3])
        metrics = {
            "pipe_rows": pipe_rows,
            "tab_rows": tab_rows,
            "cell_line_share": cell_share,
            "numeric_rows": len(numeric_cells),
            "longest_cell_run": run,
        }
        if (
            pipe_rows >= 2
            or tab_rows >= 2
            or (len(numeric_cells) >= 3 and cell_share >= 0.2)
            or (len(cell_lines) >= 5 and cell_share >= 0.3)
            or run >= 4
        ):
            score = min(
                1.0,
                0.35 * (pipe_rows >= 2)
                + 0.35 * (tab_rows >= 2)
                + 0.4 * (len(numeric_cells) >= 3 or len(cell_lines) >= 5)
                + 0.2 * (run >= 6),
            )
            hits.append(_hit(ISSUE_BROKEN_TABLE, field_name, score, evidence, metrics))
    return hits


def _longest_run(flags: list[bool]) -> int:
    best = current = 0
    for flag in flags:
        current = current + 1 if flag else 0
        best = max(best, current)
    return best


CJK_PROSE_RUN_RE = re.compile(r"[\u3400-\u9fff]{8,}")
SOURCE_INNER_PUNCT_RE = re.compile(r"[，,、；;：:！？。]")
SECTION_HEADING_RE = re.compile(r"^\s*\d+(?:\.\d+)+\s*[\u3400-\u9fff]")
SUBFIGURE_LABEL_RE = re.compile(r"^\s*\([a-z]\)\s*\S")
PATH_ARROW_RE = re.compile(r"[→←]|->|<-")


def _source_prose_line(line: str) -> bool:
    """True when a source line reads as prose or as a heading/caption.

    A flattened table is a run of labels and values; the moment one line is a
    sentence, a figure caption or a section heading, the chunk is a table
    *inside* prose and still worth keeping. `table_only` measured 0.68 while
    this test only vetoed `>40` chars or terminal punctuation: the false
    positives were 10-37 char sentence fragments, captions and numbered
    headings, so length plus an eight-character Han run is the proxy used here.
    """
    if (
        FIGURE_CAPTION_SRC_RE.match(line)
        or SECTION_HEADING_RE.match(line)
        or SUBFIGURE_LABEL_RE.match(line)
        or PATH_ARROW_RE.search(line)
    ):
        return True
    if not CJK_PROSE_RUN_RE.search(line):
        return len(line) > 40
    return len(line) >= 12 or bool(SOURCE_INNER_PUNCT_RE.search(line))


def detect_table_only(src: str, tgt: str, cfg: dict | None) -> list[dict]:
    """The source is a flattened table and nothing else.

    Issue 8's flags at 0.64 are mostly a grid *inside* a row that also has
    prose, and that row is still a usable pair. What is dropped is the row whose
    source has no prose line at all: only cells, which is a table the model
    cannot learn a translation from.
    """
    lines = text_lines(src)
    if len(lines) < 3:
        return []
    if any(_source_prose_line(line) for line in lines):
        return []
    cells = [
        line
        for line in lines
        if len(line) <= 16
        and pp.digit_ratio(line) >= 0.35
        and not FIGURE_CAPTION_SRC_RE.match(line)
        and not line.endswith(TERMINAL_PUNCT)
    ]
    knobs = (cfg or {}).get("filters", {}).get("table_only", {})
    floor = int(knobs.get("min_cell_lines", 5))
    share_floor = float(knobs.get("min_cell_share", 0.55))
    if len(cells) < floor or len(cells) / len(lines) < share_floor:
        return []
    if any(
        len(line) > 40 or line.endswith(("。", "！", "？", "；")) for line in lines
    ):
        return []
    return [
        _hit(
            ISSUE_TABLE_ONLY,
            SOURCE,
            round(min(1.0, len(cells) / len(lines)), 2),
            [_clip(line, 60) for line in cells[:3]],
            {
                "lines": len(lines),
                "cell_lines": len(cells),
                "cell_share": round(len(cells) / len(lines), 3),
            },
        )
    ]


def detect_figure_table_caption(src: str, tgt: str, cfg: dict | None) -> list[dict]:
    hits = []
    for field_name, text in ((SOURCE, src), (TARGET, tgt)):
        lines = text_lines(text)
        pattern = FIGURE_CAPTION_SRC_RE if field_name == SOURCE else FIGURE_CAPTION_TGT_RE
        markers = len(pattern.findall(text))
        caption_lines = [
            line
            for line in lines
            if pattern.match(line) and len(line) <= 160
        ]
        short_caption_lines = [
            line for line in lines if pattern.match(line) and len(line) <= 80
        ]
        total = sum(len(line) for line in lines) or 1
        caption_share = sum(len(line) for line in caption_lines) / total
        if not markers:
            continue
        # A caption *record* is either a line that opens with a figure/table
        # number or a row dominated by such lines. A passing mention of "表2"
        # inside prose stays unflagged (the judge gets the final word).
        if caption_share >= 0.4 or short_caption_lines or caption_lines:
            evidence = [_clip(line, 140) for line in caption_lines[:3]]
            if not evidence:
                evidence = _snip_hits(pattern, text, 2)
            hits.append(
                _hit(
                    ISSUE_FIGURE_TABLE_CAPTION,
                    field_name,
                    min(1.0, 0.3 + caption_share + 0.2 * bool(short_caption_lines)),
                    evidence,
                    {
                        "markers": markers,
                        "caption_lines": len(caption_lines),
                        "caption_share": caption_share,
                    },
                )
            )
    return hits


def detect_too_short(src: str, tgt: str, cfg: dict | None) -> list[dict]:
    max_src_words = int(_cfg(cfg, "filters.short_text_policy.max_en_words", 3))
    max_tgt_words = int(_cfg(cfg, "filters.short_text_policy.max_fa_words", 5))
    src_words = pp.word_count(src)
    tgt_words = pp.word_count(tgt)
    src_chars = len((src or "").strip())
    tgt_chars = len((tgt or "").strip())
    hits = []
    reasons = []
    # A record must be able to teach one sentence. The config floors are 1, so
    # they never fire on their own; the audit uses the smallest text that is
    # still a fragment (a word, a number, a unit, a truncated title).
    if src_words <= max_src_words or src_chars <= 15:
        reasons.append(f"source {src_words} words / {src_chars} chars")
    if tgt_words <= max_tgt_words or tgt_chars <= 20:
        reasons.append(f"target {tgt_words} words / {tgt_chars} chars")
    if reasons:
        score = 0.9 if (src_words <= max_src_words or tgt_words <= max_tgt_words) else 0.5
        hits.append(
            _hit(
                ISSUE_TOO_SHORT,
                PAIR if len(reasons) > 1 else (SOURCE if "source" in reasons[0] else TARGET),
                score,
                [*reasons, _clip(src, 100)],
                {
                    "source_words": src_words,
                    "target_words": tgt_words,
                    "source_chars": src_chars,
                    "target_chars": tgt_chars,
                },
            )
        )
    return hits


def detect_too_long_multi_topic(
    src: str, tgt: str, cfg: dict | None
) -> list[dict]:
    max_src = int(_cfg(cfg, "filters.length_filter.max_en_chars", 8000))
    max_tgt = int(_cfg(cfg, "filters.length_filter.max_fa_cjk_chars", 16000))
    hits = []
    src_len, tgt_len = len(src or ""), len(tgt or "")
    paragraphs = [
        block
        for block in re.split(r"\n\s*\n", src or "")
        if len(block.strip()) >= 40
    ]
    heading_lines = sorted(
        {
            line
            for line in text_lines(src)
            if NUMBERED_HEADING_RE.match(line) and len(line) <= 40
        }
    )
    reasons = []
    metrics = {
        "source_chars": src_len,
        "target_chars": tgt_len,
        "paragraphs": len(paragraphs),
        "numbered_headings": len(heading_lines),
    }
    if src_len > max_src:
        reasons.append(f"source {src_len} chars > {max_src}")
    if tgt_len > max_tgt:
        reasons.append(f"target {tgt_len} chars > {max_tgt}")
    if len(paragraphs) >= 6:
        reasons.append(f"{len(paragraphs)} paragraph blocks in one row")
    if len(heading_lines) >= 3:
        reasons.append(f"{len(heading_lines)} numbered section headings in one row")
    if reasons:
        score = min(
            1.0,
            0.5 * (src_len > max_src or tgt_len > max_tgt)
            + 0.25 * (len(paragraphs) >= 6)
            + 0.25 * (len(heading_lines) >= 3),
        )
        hits.append(
            _hit(
                ISSUE_TOO_LONG_MULTI_TOPIC,
                PAIR,
                score,
                reasons,
                metrics,
            )
        )
    return hits


def detect_wrong_source_language(
    src: str, tgt: str, cfg: dict | None, source_language: str = "zh"
) -> list[dict]:
    """Non-Chinese source, at chunk level.

    The document-level quarantine in `source_gate` decides a whole PDF; a
    single foreign page (a Thai/Japanese abstract, an English appendix) still
    reaches a Chinese dataset. Thresholds mirror `foreign_language_filter` but
    sit lower: this measures leftover foreign text, not a document's identity.
    """
    if source_language != "zh":
        # Only the zh rule is calibrated here; other pipelines carry their own
        # script gates and would need their own thresholds.
        return []
    body = strip_math(src)
    han = len(HAN_RE.findall(body))
    kana = len(KANA_RE.findall(body))
    thai = len(THAI_RE.findall(body))
    hangul = len(HANGUL_RE.findall(body))
    cyrillic = len(CYRILLIC_RE.findall(body))
    latin_chars = len(LATIN_RE.findall(body))
    letters = [ch for ch in body if not ch.isspace()]
    han_ratio = han / len(letters) if letters else 0.0
    latin_ratio = latin_chars / len(letters) if letters else 0.0
    cjk = han + kana
    kana_share = kana / cjk if cjk else 0.0
    min_han = float(_cfg(cfg, "filters.language_validation.min_source_han_ratio", 0.30))
    min_kana_count = int(_cfg(cfg, "filters.foreign_language_filter.zh_min_kana_count", 10))

    hits = []
    reasons: list[str] = []
    metrics = {
        "han_ratio": han_ratio,
        "latin_ratio": latin_ratio,
        "kana_share": kana_share,
        "kana_chars": kana,
        "thai_chars": thai,
        "hangul_chars": hangul,
        "cyrillic_chars": cyrillic,
    }
    sample = _clip(body, 160)
    if kana >= min_kana_count or kana_share >= 0.10:
        reasons.append(f"Japanese kana: {kana} chars, kana share {kana_share:.2f}")
    if thai >= 20:
        reasons.append(f"Thai script: {thai} chars")
    if hangul >= 10:
        reasons.append(f"Hangul: {hangul} chars")
    if cyrillic >= 20:
        reasons.append(f"Cyrillic: {cyrillic} chars")
    if han_ratio < min_han and len(letters) >= 100:
        reasons.append(
            f"Han ratio {han_ratio:.2f} < {min_han} ({latin_ratio:.2f} Latin)"
        )
    elif latin_ratio >= 0.5 and han < 30:
        reasons.append(f"Latin-dominant chunk ({latin_ratio:.2f} of letters)")
    if reasons:
        hits.append(
            _hit(
                ISSUE_WRONG_SOURCE_LANGUAGE,
                SOURCE,
                min(1.0, 0.5 + 0.1 * len(reasons)),
                [*reasons, sample],
                metrics,
            )
        )
    return hits


def detect_persian_hamza(src: str, tgt: str, cfg: dict | None) -> list[dict]:
    """Lexical hamza check on the Persian side (issue 13).

    The corpus defect is systematic: the export carries `مسیله`/`تاثیر`/`موثر`
    and almost never `مسئله`/`تأثیر`/`مؤثر`, because
    `preprocess_translations.PERSIAN_CHAR_MAP` folded `ئ→ی`, `ؤ→و`, `أ→ا`,
    `إ→ا` on every field. The matcher is the pipeline's own
    `preprocess_translations.find_persian_hamza_omissions`, so the audit and the
    repair tool can never disagree about what counts as a damaged form.
    """
    if not tgt:
        return []
    found = pp.find_persian_hamza_omissions(tgt, include_optional=True)
    if not found:
        return []
    counts = Counter(word for word, _, _ in found)
    evidence = [
        f"{word} → {correct} ({counts[word]}×)"
        for word, _wrong, correct in _unique_by_word(found)
    ]
    return [
        _hit(
            ISSUE_PERSIAN_HAMZA_OMISSION,
            TARGET,
            min(1.0, 0.5 + 0.1 * len(counts)),
            evidence[:3],
            {
                "wrong_forms": len(found),
                "unique_word_forms": len(counts),
            },
        )
    ]


def _unique_by_word(
    found: Iterable[tuple[str, str, str]]
) -> list[tuple[str, str, str]]:
    seen = set()
    out = []
    for word, wrong, correct in found:
        if word in seen:
            continue
        seen.add(word)
        out.append((word, wrong, correct))
    return out


def detect_row(
    row: dict[str, str],
    cfg: dict | None,
    ctx: RowContext | None = None,
    source_language: str = "zh",
) -> list[dict]:
    """Run every detector on one export row."""
    src = row.get("en", "") or ""
    tgt = row.get("fa", "") or ""
    hits: list[dict] = []
    hits += detect_ocr_corruption(src, tgt, cfg)
    hits += detect_truncated_sentence(src, tgt, cfg, ctx)
    hits += detect_intra_word_linebreak(src, tgt, cfg)
    hits += detect_running_header_footer(src, cfg, ctx)
    hits += detect_publication_metadata(src, tgt, cfg)
    hits += detect_author_info(src, tgt, cfg)
    hits += detect_reference_list(src, tgt, cfg)
    hits += detect_broken_table(src, tgt, cfg)
    hits += detect_figure_table_caption(src, tgt, cfg)
    hits += detect_too_short(src, tgt, cfg)
    hits += detect_too_long_multi_topic(src, tgt, cfg)
    hits += detect_wrong_source_language(src, tgt, cfg, source_language)
    hits += detect_persian_hamza(src, tgt, cfg)
    hits += detect_furniture_dominated(src, cfg, ctx)
    hits += detect_caption_only(src, tgt, cfg)
    hits += detect_short_pair(src, tgt, cfg)
    hits += detect_table_only(src, tgt, cfg)
    # One hit per (issue, field), keeping the highest score.
    best: dict[tuple[str, str], dict] = {}
    for hit in hits:
        key = (hit["issue"], hit["field"])
        if key not in best or hit["score"] > best[key]["score"]:
            best[key] = hit
    return list(best.values())


# --------------------------------------------------------------------------
# LLM judge
# --------------------------------------------------------------------------

JUDGE_SYSTEM_PROMPT = """You are a dataset quality inspector for a Chinese→Persian \
machine-translation corpus built from OCR'd academic PDFs. You receive one export \
row: the Chinese source chunk (field `source`) and its Persian translation (field \
`target`). Judge ONLY the issues listed below, per field as stated. Report an issue \
only when the evidence is in the text you were given — do not guess from a missing \
half you cannot see, and do not report general translation style preferences.

Issues (ids are exact):
1. ocr_corruption (source, target) — unintelligible characters, replacement glyphs, \
stray symbol runs, smashed or duplicated character sequences, broken words from OCR.
2. truncated_sentence (source, target) — the chunk starts or ends mid-sentence with \
no terminal punctuation and no self-contained content.
3. intra_word_linebreak (source, target) — line breaks that split a word or sit in \
the middle of a sentence, instead of breaking between paragraphs or sentences.
4. running_header_footer (source) — journal name, volume/issue, page number, date, \
or rule lines repeated on every page rather than document content.
5. publication_metadata (source, target) — DOI, ISSN, ISBN, copyright line, \
publisher, received/accepted dates, citation block.
6. author_info (source) — author names with emails, ORCID, affiliations, or an \
author biography paragraph.
7. reference_list (source) — bibliography / reference entries, not a passing \
citation inside prose.
8. broken_table (source, target) — table content that lost its row/column \
structure: isolated cells, numeric grids, pipe/tab remnants.
9. figure_table_caption (source, target) — a record that is (mostly) a figure or \
table caption such as "图 1 …", "Table 3 …", "شکل ۲ …".
10. too_short (source, target) — a single word, number, unit, or incomplete title \
that cannot teach translation.
11. too_long_multi_topic (source, target) — one row packing several unrelated \
paragraphs/topics (not merely a long but single-topic chunk).
12. wrong_source_language (source) — substantial Japanese, English, Thai, Korean, \
Russian or other non-Chinese text inside the source field.
13. persian_hamza_omission (target) — Persian words missing the hamza seat, e.g. \
مسیله→مسئله, مسایل→مسائل, مسیول→مسئول, مسیولیت→مسئولیت, تاثیر→تأثیر, \
تامین→تأمین, موثر→مؤثر, مولفه→مؤلفه, موسسه→مؤسسه, مامور→مأمور, رییس→رئیس. \
Also flag the same defect with suffixes (مسیولیتها, تاثیرگذار).
14. furniture_dominated (source) — the chunk is nothing but page furniture \
(running head, printed page number, DOI/ISSN/classification block, author \
biography and affiliation) with no content line left; a title page is NOT this \
defect, its title and author names are content.
15. caption_only (source) — the chunk is nothing but figure/table captions \
(图4 …, 表 2 …, Fig. 3 …, Table 1 …) with no body text; a caption line inside \
a chunk that also has body text is NOT this defect.
16. short_pair (pair) — the source is too thin to teach anything, e.g. a label, \
a unit, a table header, a bare number or a name with its comma, with no sentence \
in it. Judge the source, not the Persian length.
17. table_only (source) — the chunk is nothing but flattened table cells (numbers, \
short cell labels, units in a column-like run) with no prose line; a table inside \
a chunk that also has a real sentence is NOT this defect.

Detector hints are unverified regex guesses: confirm or refute them, and add any \
issue they missed. Return JSON only:
{"issues": [{"id": "...", "field": "source|target|pair", "present": true, \
"confidence": 0.0-1.0, "evidence": "short quote from the row"}], "clean": bool, \
"summary": "one sentence"}"""

JUDGE_RESPONSE_FORMAT = {
    "type": "json_schema",
    "json_schema": {
        "name": "translation_quality_audit",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "issues": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "enum": list(AUDIT_ISSUES)},
                            "field": {
                                "type": "string",
                                "enum": [SOURCE, TARGET, PAIR],
                            },
                            "present": {"type": "boolean"},
                            "confidence": {"type": "number"},
                            "evidence": {"type": "string"},
                        },
                        "required": [
                            "id",
                            "field",
                            "present",
                            "confidence",
                            "evidence",
                        ],
                        "additionalProperties": False,
                    },
                },
                "clean": {"type": "boolean"},
                "summary": {"type": "string"},
            },
            "required": ["issues", "clean", "summary"],
            "additionalProperties": False,
        },
    },
}

_SALVAGE_ISSUE_RE = re.compile(r'"id"\s*:\s*"([a-z_]+)"')
_SALVAGE_CLEAN_RE = re.compile(r'"clean"\s*:\s*(true|false)')


def build_judge_user_content(record: dict[str, Any], row: dict[str, str]) -> str:
    """Render one row for the judge: clipped text, no prompt injection surface."""
    hints = [
        f"{hit['issue']} ({hit['field']}): " + "; ".join(hit.get("evidence") or [])
        for hit in record.get("hits", [])
    ]
    header_lines = record.get("repeated_header_lines") or []
    parts = [
        f"row id: {record['id']}",
        f"domain: {record.get('domain', '')}",
        (
            f"source chars: {record.get('source_chars', 0)}, "
            f"target chars: {record.get('target_chars', 0)}"
        ),
    ]
    if record.get("doc_chunk_count"):
        parts.append(f"document chunks: {record['doc_chunk_count']}")
    if header_lines:
        parts.append(
            "lines repeated across this document's chunks: "
            + " | ".join(_clip(line, 60) for line in header_lines[:4])
        )
    if hints:
        parts.append("detector hints (unverified):\n- " + "\n- ".join(hints[:8]))
    src = _clip_edges(row.get("en", ""))
    tgt = _clip_edges(row.get("fa", ""))
    parts.append("SOURCE (Chinese):\n<<<\n" + src + "\n>>>")
    parts.append("TARGET (Persian):\n<<<\n" + tgt + "\n>>>")
    return "\n\n".join(parts)


def _clip_edges(text: str, head: int = 2200, tail: int = 800) -> str:
    text = text or ""
    if len(text) <= head + tail:
        return text
    return (
        text[:head]
        + f"\n\n[… {len(text) - head - tail} characters omitted …]\n\n"
        + text[-tail:]
    )


def parse_judge_verdict(raw: str) -> dict[str, Any]:
    """Parse (and salvage) one judge response."""
    try:
        data = json.loads(raw)
        issues = [
            {
                "issue": str(item["id"]),
                "field": str(item.get("field", PAIR)),
                "present": bool(item.get("present", True)),
                "confidence": float(item.get("confidence", 0.5)),
                "evidence": str(item.get("evidence", ""))[:300],
            }
            for item in data.get("issues", [])
            if str(item.get("id")) in AUDIT_ISSUES and item.get("present", True)
        ]
        return {
            "issues": issues,
            "clean": bool(data.get("clean", not issues)),
            "summary": str(data.get("summary", ""))[:300],
            "raw_error": None,
        }
    except Exception as exc:  # noqa: BLE001 - malformed / truncated JSON
        ids = [issue for issue in _SALVAGE_ISSUE_RE.findall(raw or "") if issue in AUDIT_ISSUES]
        clean_match = _SALVAGE_CLEAN_RE.search(raw or "")
        if not ids and not clean_match:
            return {
                "issues": [],
                "clean": None,
                "summary": "",
                "raw_error": f"unparseable verdict: {exc}",
            }
        return {
            "issues": [
                {
                    "issue": issue_id,
                    "field": PAIR,
                    "present": True,
                    "confidence": 0.5,
                    "evidence": "salvaged from malformed JSON",
                }
                for issue_id in dict.fromkeys(ids)
            ],
            "clean": (clean_match.group(1) == "true") if clean_match else None,
            "summary": "salvaged from malformed JSON",
            "raw_error": f"salvaged: {exc}",
        }


class QualityJudge:
    """One judged row -> verdict dict, with sanitized logging."""

    def __init__(self, llm_cfg: dict, workers: int = 8, disable_thinking: bool = False):
        self.client = _make_client_for_env(
            llm_cfg, llm_cfg.get("api_key_env", "OPENAI_API_KEY_1")
        )
        self.model = str(llm_cfg.get("model", "judge"))
        self.max_retries = int(llm_cfg.get("max_retries", 3))
        self.max_tokens = llm_cfg.get("max_tokens", 4096)
        self.workers = max(1, int(workers))
        self.disable_thinking = disable_thinking

    def describe(self) -> str:
        thinking = "thinking=off" if self.disable_thinking else "thinking=default"
        return f"{self.model} (workers={self.workers}, {thinking})"

    def judge(self, record: dict[str, Any], row: dict[str, str]) -> dict[str, Any]:
        kwargs = {
            "model": self.model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": JUDGE_SYSTEM_PROMPT},
                {"role": "user", "content": build_judge_user_content(record, row)},
            ],
            "response_format": JUDGE_RESPONSE_FORMAT,
        }
        if self.disable_thinking:
            # sglang/vLLM chat-template switch for hybrid reasoning models: a
            # reasoning model can spend the whole completion cap on hidden
            # reasoning and return empty content (finish_reason=length).
            # `extra_body` is how the OpenAI SDK forwards vendor parameters.
            kwargs["extra_body"] = {
                "chat_template_kwargs": {"enable_thinking": False}
            }
        if self.max_tokens:
            kwargs["max_tokens"] = int(self.max_tokens)
        started = time.monotonic()
        try:
            result = with_api_retry(
                lambda: self.client.chat.completions.create(**kwargs),
                f"quality-audit {record['id']}",
                max_retries=self.max_retries,
            )
            raw = result.choices[0].message.content or ""
            if not raw.strip():
                finish = result.choices[0].finish_reason
                raise RuntimeError(
                    f"empty judge content (finish_reason={finish}); "
                    f"raise --judge-max-tokens if the model reasons to the cap"
                )
        except Exception as exc:  # noqa: BLE001 - one row must not stop the run
            logger.warning("judge call failed for %s: %s", record["id"], exc)
            return {
                "id": record["id"],
                "model": self.model,
                "error": str(exc)[:300],
                "elapsed_s": round(time.monotonic() - started, 2),
            }
        verdict = parse_judge_verdict(raw)
        verdict.update(
            {
                "id": record["id"],
                "model": self.model,
                "elapsed_s": round(time.monotonic() - started, 2),
            }
        )
        return verdict


# --------------------------------------------------------------------------
# Audit orchestration
# --------------------------------------------------------------------------


def load_rows(path: str) -> list[dict[str, str]]:
    # Chunks run to 20k characters, so the 128 KB default field cap is far too
    # small. Restore it afterwards: the limit is process-global and other code
    # in the same session (watcher's CSV reader, tests) reasons about it.
    previous_limit = csv.field_size_limit()
    csv.field_size_limit(min(sys.maxsize, 2**31 - 1))
    try:
        with open(path, "r", newline="", encoding="utf-8-sig") as handle:
            rows = list(csv.DictReader(handle))
    finally:
        csv.field_size_limit(previous_limit)
    missing = {"id", "en", "fa"} - set(rows[0].keys() if rows else [])
    if missing:
        raise SystemExit(f"input CSV missing required columns: {sorted(missing)}")
    return rows


def select_rows(
    rows: list[dict[str, str]],
    limit: int | None = None,
    sample: int | None = None,
    seed: int = 42,
    ids_file: str | None = None,
) -> list[dict[str, str]]:
    if ids_file:
        wanted = [
            line.strip()
            for line in Path(ids_file).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        wanted_set = set(wanted)
        rows = [row for row in rows if row.get("id") in wanted_set]
    if sample is not None and 0 <= sample < len(rows):
        rng = random.Random(seed)
        rows = rng.sample(rows, sample)
        rows.sort(key=lambda row: split_row_id(row["id"]))
    if limit is not None:
        rows = rows[:limit]
    return rows


def audit_rows(
    rows: list[dict[str, str]],
    cfg: dict | None,
    source_language: str,
    progress_every: int = 2000,
) -> list[dict[str, Any]]:
    contexts = build_doc_contexts(rows)
    records: list[dict[str, Any]] = []
    for position, row in enumerate(rows, start=1):
        ctx = contexts.get(row.get("id", ""))
        hits = detect_row(row, cfg, ctx, source_language)
        src = row.get("en", "") or ""
        tgt = row.get("fa", "") or ""
        doc, chunk_idx = split_row_id(row.get("id", ""))
        records.append(
            {
                "id": row.get("id", ""),
                "doc_id": doc,
                "chunk_idx": chunk_idx,
                "domain": row.get("domain", ""),
                "source_chars": len(src),
                "target_chars": len(tgt),
                "doc_chunk_count": ctx.doc_chunk_count if ctx else 0,
                "repeated_header_lines": sorted(ctx.repeated_lines)[:6] if ctx else [],
                "hits": hits,
            }
        )
        if progress_every and position % progress_every == 0:
            logger.info("deterministic pass: %d/%d rows", position, len(rows))
    return records


def merge_final_issues(record: dict[str, Any]) -> None:
    """Union of deterministic hits and judge-confirmed issues, by (issue, field)."""
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for hit in record.get("hits", []):
        by_key[(hit["issue"], hit["field"])] = {
            "issue": hit["issue"],
            "field": hit["field"],
            "detected_by": "deterministic",
            "score": hit["score"],
            "evidence": hit.get("evidence") or [],
        }
    llm = record.get("llm") or {}
    for item in llm.get("issues", []) or []:
        if not item.get("present", True):
            continue
        key = (item["issue"], item["field"])
        if key in by_key:
            by_key[key]["detected_by"] = "both"
            by_key[key]["llm_evidence"] = item.get("evidence", "")
            by_key[key]["llm_confidence"] = item.get("confidence")
        else:
            by_key[key] = {
                "issue": item["issue"],
                "field": item["field"],
                "detected_by": "llm",
                "score": None,
                "evidence": [item.get("evidence", "")],
                "llm_evidence": item.get("evidence", ""),
                "llm_confidence": item.get("confidence"),
            }
    record["final_issues"] = sorted(
        {key[0] for key in by_key}, key=AUDIT_ISSUES.index
    )
    record["issue_details"] = [by_key[key] for key in sorted(by_key)]
    record["clean"] = not by_key


def should_judge(record: dict[str, Any], mode: str) -> bool:
    if mode == "off":
        return False
    if mode == "all":
        return True
    return bool(record.get("hits"))


def load_llm_jsonl(path: Path) -> dict[str, dict[str, Any]]:
    verdicts: dict[str, dict[str, Any]] = {}
    if not path.exists():
        return verdicts
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if payload.get("id"):
                verdicts[payload["id"]] = payload
    return verdicts


def run_judge_stage(
    judge: QualityJudge,
    records: list[dict[str, Any]],
    rows_by_id: dict[str, dict[str, str]],
    mode: str,
    out_path: Path,
    judge_limit: int | None = None,
) -> dict[str, Any]:
    raw_existing = load_llm_jsonl(out_path)
    # A cached failed call is not a verdict: keep only usable verdicts so the
    # next run retries the rows whose call errored (timeout, 490, empty content).
    existing = {
        row_id: verdict
        for row_id, verdict in raw_existing.items()
        if not verdict.get("error")
    }
    retryable = len(raw_existing) - len(existing)
    pending = [record for record in records if should_judge(record, mode)]
    pending = [record for record in pending if record["id"] not in existing]
    if judge_limit is not None:
        pending = pending[:judge_limit]
    stats = {
        "mode": mode,
        "model": judge.model,
        "candidates": sum(1 for record in records if should_judge(record, mode)),
        "already_judged": len(existing),
        "retryable_errors": retryable,
        "queued": len(pending),
        "failed": 0,
        "unparseable": 0,
    }
    if not pending:
        logger.info("judge stage: nothing to do (%d cached verdicts)", len(existing))
        return {"stats": stats, "verdicts": existing}

    logger.info(
        "judge stage: %d rows with %s", len(pending), judge.describe()
    )
    write_lock = threading.Lock()
    done = 0
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("a", encoding="utf-8") as sink:

        def work(record: dict[str, Any]) -> None:
            nonlocal done
            verdict = judge.judge(record, rows_by_id[record["id"]])
            with write_lock:
                sink.write(json.dumps(verdict, ensure_ascii=False) + "\n")
                sink.flush()
                done += 1
                if done % 100 == 0:
                    logger.info("judge stage: %d/%d judged", done, len(pending))
            if verdict.get("error"):
                stats["failed"] += 1
            elif verdict.get("raw_error"):
                stats["unparseable"] += 1

        with ThreadPoolExecutor(max_workers=judge.workers) as pool:
            list(pool.map(work, pending))

    verdicts = load_llm_jsonl(out_path)
    return {"stats": stats, "verdicts": verdicts}


def attach_verdicts(
    records: list[dict[str, Any]], verdicts: dict[str, dict[str, Any]]
) -> None:
    for record in records:
        verdict = verdicts.get(record["id"])
        if verdict is not None:
            record["llm"] = verdict
        merge_final_issues(record)


def summarize(
    input_path: str,
    rows_total: int,
    records: list[dict[str, Any]],
    judge_stats: dict[str, Any] | None,
    cfg_path: str,
    source_language: str,
) -> dict[str, Any]:
    issue_counts: Counter[str] = Counter()
    issue_by_field: dict[str, Counter[str]] = defaultdict(Counter)
    # Per-row attribution: deterministic / llm / both. Counting detail rows
    # would let one row with two fields inflate these columns.
    issue_by_source: dict[str, Counter[str]] = defaultdict(Counter)
    domain_issue: dict[str, Counter[str]] = defaultdict(Counter)
    domain_rows: Counter[str] = Counter()
    examples: dict[str, list[dict[str, str]]] = defaultdict(list)
    hamza_forms: Counter[str] = Counter()
    header_lines: Counter[str] = Counter()

    for record in records:
        domain = record.get("domain") or "unknown"
        domain_rows[domain] += 1
        details_by_issue: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for detail in record.get("issue_details", []):
            issue = detail["issue"]
            issue_by_field[issue][detail["field"]] += 1
            details_by_issue[issue].append(detail)
        for issue, details in details_by_issue.items():
            issue_counts[issue] += 1
            domain_issue[domain][issue] += 1
            modes = {detail.get("detected_by") for detail in details}
            if modes == {"deterministic"}:
                issue_by_source[issue]["deterministic"] += 1
            elif modes == {"llm"}:
                issue_by_source[issue]["llm"] += 1
            else:
                issue_by_source[issue]["both"] += 1
        for issue in record.get("final_issues", []):
            if len(examples[issue]) < 3:
                detail = next(
                    (
                        item
                        for item in record["issue_details"]
                        if item["issue"] == issue
                    ),
                    {"evidence": []},
                )
                examples[issue].append(
                    {
                        "id": record["id"],
                        "domain": domain,
                        "detected_by": detail.get("detected_by", ""),
                        "evidence": " | ".join(
                            _clip(item, 160) for item in (detail.get("evidence") or [])[:2]
                        ),
                    }
                )
        for hit in record.get("hits", []):
            if hit["issue"] != ISSUE_PERSIAN_HAMZA_OMISSION:
                continue
            for item in hit.get("evidence", []):
                head = item.split(" (")[0]
                if " → " in head:
                    hamza_forms[head] += 1
        for line in record.get("repeated_header_lines", []):
            header_lines[line] += 1

    sha = hashlib.sha256()
    digest = None
    if os.path.exists(input_path):
        with open(input_path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                sha.update(chunk)
        digest = sha.hexdigest()

    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "input": {
            "path": os.path.abspath(input_path),
            "sha256": digest,
            "rows_in_file": rows_total,
            "rows_audited": len(records),
            "source_language": source_language,
            "config": os.path.abspath(cfg_path) if cfg_path else None,
        },
        "issues": {
            issue: {
                "label": ISSUE_LABELS[issue],
                "rows": issue_counts.get(issue, 0),
                "rate": round(issue_counts.get(issue, 0) / max(1, len(records)), 4),
                "by_field": dict(issue_by_field[issue]),
                "by_detector": dict(issue_by_source[issue]),
                "examples": examples.get(issue, []),
            }
            for issue in AUDIT_ISSUES
        },
        "domains": {
            domain: {
                "rows": count,
                "issues": dict(
                    domain_issue[domain].most_common()
                ),
            }
            for domain, count in domain_rows.most_common()
        },
        "hamza_top_forms": hamza_forms.most_common(20),
        "repeated_header_lines": header_lines.most_common(20),
        "judge": judge_stats,
        "clean_rows": sum(1 for record in records if record.get("clean")),
    }


def write_flagged_csv(path: Path, records: list[dict[str, Any]]) -> None:
    fieldnames = ["id", "doc_id", "chunk_idx", "domain", "issues", "clean", "detected_by"]
    fieldnames.extend(AUDIT_ISSUES)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for record in records:
            row = {
                "id": record["id"],
                "doc_id": record["doc_id"],
                "chunk_idx": record["chunk_idx"],
                "domain": record.get("domain", ""),
                "issues": ";".join(record.get("final_issues", [])),
                "clean": "1" if record.get("clean") else "0",
                "detected_by": ";".join(
                    f"{detail['issue']}:{detail['detected_by']}"
                    for detail in record.get("issue_details", [])
                ),
            }
            for issue in AUDIT_ISSUES:
                row[issue] = "1" if issue in record.get("final_issues", []) else "0"
            writer.writerow(row)


def _pct(value: float) -> str:
    return f"{value * 100:.1f}%"


def render_report(summary: dict[str, Any], records: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    info = summary["input"]
    judged = summary.get("judge") or {}
    total = max(1, info["rows_audited"])
    lines.append("# Translation quality audit — export")
    lines.append("")
    lines.append(f"- Generated: {summary['generated_at']}")
    lines.append(f"- Input: `{info['path']}`")
    lines.append(f"- SHA-256: `{info['sha256']}`")
    lines.append(f"- Rows in file: {info['rows_in_file']}; audited: {info['rows_audited']}")
    lines.append(f"- Source language: `{info['source_language']}`")
    lines.append(f"- Config: `{info['config']}`")
    if judged.get("model"):
        lines.append(
            f"- Judge: `{judged['model']}` mode={judged.get('mode')} "
            f"candidates={judged.get('candidates')} queued={judged.get('queued')} "
            f"failed={judged.get('failed')} unparseable={judged.get('unparseable')}"
        )
    else:
        lines.append("- Judge: disabled (`--llm-mode off`)")
    lines.append(
        f"- Clean rows: {summary['clean_rows']} / {info['rows_audited']} "
        f"({_pct(summary['clean_rows'] / total)})"
    )
    lines.append("")
    lines.append("## Issues")
    lines.append("")
    lines.append("| # | Issue | Rows | Rate | Detector | LLM | Both | Field split |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for index, (issue, data) in enumerate(summary["issues"].items(), start=1):
        by_detector = data.get("by_detector") or {}
        by_field = data.get("by_field") or {}
        field_split = ", ".join(f"{field}:{count}" for field, count in by_field.items())
        lines.append(
            f"| {index} | `{issue}` — {data['label']} | {data['rows']} | "
            f"{_pct(data['rows'] / total)} | {by_detector.get('deterministic', 0)} | "
            f"{by_detector.get('llm', 0)} | {by_detector.get('both', 0)} | "
            f"{field_split or '—'} |"
        )
    lines.append("")
    lines.append(
        "Rows: distinct rows carrying the issue. Detector / LLM / Both: row-level "
        "attribution (judge stage `--llm-mode`). Field split: (issue, field) pairs, "
        "so it can exceed the row count when both sides carry the issue."
    )
    lines.append("")
    lines.append("## Examples per issue")
    lines.append("")
    for issue, data in summary["issues"].items():
        if not data["examples"]:
            continue
        lines.append(f"### `{issue}` — {data['label']} ({data['rows']} rows)")
        lines.append("")
        for example in data["examples"]:
            lines.append(
                f"- `{example['id']}` ({example['domain']}, {example['detected_by']}): "
                f"{example['evidence'] or '—'}"
            )
        lines.append("")
    if summary["hamza_top_forms"]:
        lines.append("## Hamza forms seen (target)")
        lines.append("")
        lines.append("| Wrong form | Rows |")
        lines.append("|---|---|")
        for form, count in summary["hamza_top_forms"]:
            lines.append(f"| {form} | {count} |")
        lines.append("")
        lines.append(
            "Root cause: `preprocess_translations.PERSIAN_CHAR_MAP` folds "
            "`ئ→ی`, `ؤ→و`, `أ→ا`, `إ→ا` on every field, so the export cannot "
            "carry a hamza seat at all. See "
            "`docs/QUALITY_REVIEW_ZH_PAPERS_2026-12-16.md`."
        )
        lines.append("")
    if summary["repeated_header_lines"]:
        lines.append("## Lines repeated across a document's chunks")
        lines.append("")
        lines.append("| Line | Rows |")
        lines.append("|---|---|")
        for line, count in summary["repeated_header_lines"]:
            lines.append(f"| {_clip(line, 120)} | {count} |")
        lines.append("")
    lines.append("## Per-domain issue counts")
    lines.append("")
    domains = summary["domains"]
    lines.append("| Domain | Rows | Flagged | Top issues |")
    lines.append("|---|---|---|---|")
    for domain, data in domains.items():
        top = ", ".join(
            f"{issue}:{count}" for issue, count in list(data["issues"].items())[:4]
        )
        flagged = sum(1 for record in records if record.get("domain") == domain
                      and record.get("final_issues"))
        lines.append(
            f"| {domain} | {data['rows']} | {flagged} | {top or '—'} |"
        )
    lines.append("")
    return "\n".join(lines)


def write_outputs(
    out_dir: Path,
    records: list[dict[str, Any]],
    summary: dict[str, Any],
    write_flagged: bool,
) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    rows_path = out_dir / "quality_audit_rows.jsonl"
    with rows_path.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    written.append(rows_path)

    summary_path = out_dir / "quality_audit_summary.json"
    summary_path.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    written.append(summary_path)

    report_path = out_dir / "quality_audit_report.md"
    report_path.write_text(render_report(summary, records), encoding="utf-8")
    written.append(report_path)

    if write_flagged:
        flagged_path = out_dir / "quality_audit_flagged.csv"
        write_flagged_csv(flagged_path, records)
        written.append(flagged_path)
    return written


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def load_llm_config(config_path: str, name: str) -> dict:
    with open(config_path, "r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    section = data.get(name)
    if not isinstance(section, dict) or "base_url" not in section:
        raise SystemExit(
            f"llm config section {name!r} not found (or has no base_url) in {config_path}"
        )
    return dict(section)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read-only quality audit of a cleaned translation CSV: deterministic "
            "detectors on every row plus an optional LLM judge."
        )
    )
    parser.add_argument(
        "csv_path",
        nargs="?",
        default="preprocessed_translations.csv",
        help="cleaned export to audit (read-only)",
    )
    parser.add_argument(
        "--out-dir",
        default=None,
        help="output directory (default: scripts/out/quality_audit/<stem>_<ts>)",
    )
    parser.add_argument(
        "--config",
        default=str(REPO_ROOT / "preprocess_translations.yaml"),
        help="preprocess YAML whose thresholds the detectors reuse",
    )
    parser.add_argument(
        "--pipeline-config",
        default=str(REPO_ROOT / "config.yaml"),
        help="pipeline YAML (source language, llm_* sections)",
    )
    parser.add_argument(
        "--source-language",
        default=None,
        help="override translate.source_language from the pipeline config",
    )
    parser.add_argument("--limit", type=int, default=None, help="audit only N rows")
    parser.add_argument(
        "--sample",
        type=int,
        default=None,
        help="audit a random N-row sample instead of the whole file",
    )
    parser.add_argument("--seed", type=int, default=42, help="sample seed")
    parser.add_argument(
        "--ids-file",
        default=None,
        help="audit only the row ids listed in this file (one per line)",
    )
    parser.add_argument(
        "--llm-mode",
        choices=("off", "candidates", "all"),
        default="off",
        help=(
            "off (default): deterministic detectors only, no network; "
            "candidates: judge the rows a detector flagged; all: judge every row"
        ),
    )
    parser.add_argument(
        "--llm-config",
        default="local_deepseek",
        help="top-level llm_* section of --pipeline-config to use as judge",
    )
    parser.add_argument("--model", default=None, help="override the judge model id")
    parser.add_argument("--base-url", default=None, help="override the judge base URL")
    parser.add_argument("--api-key-env", default=None, help="env var holding the judge key")
    parser.add_argument("--workers", type=int, default=8, help="concurrent judge calls")
    parser.add_argument(
        "--thinking",
        choices=("auto", "off"),
        default="auto",
        help=(
            "off sends chat_template_kwargs={enable_thinking:false} to a hybrid "
            "reasoning model (sglang/vLLM); auto sends nothing"
        ),
    )
    parser.add_argument(
        "--judge-max-tokens",
        type=int,
        default=None,
        help=(
            "completion cap for one verdict; a reasoning model can spend the whole "
            "cap on reasoning and return empty content (default 4096)"
        ),
    )
    parser.add_argument(
        "--judge-limit",
        type=int,
        default=None,
        help="cap judge calls this run (cached verdicts still count)",
    )
    parser.add_argument(
        "--write-flagged",
        action="store_true",
        help="also write quality_audit_flagged.csv (one row per audited id)",
    )
    return parser


def resolve_out_dir(explicit: str | None, csv_path: str) -> Path:
    if explicit:
        return Path(explicit)
    stem = Path(csv_path).stem
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return REPO_ROOT / "scripts" / "out" / "quality_audit" / f"{stem}_{stamp}"


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not os.path.exists(args.csv_path):
        raise SystemExit(f"input CSV not found: {args.csv_path}")

    cfg = pp.load_config(args.config) if args.config else None
    pipeline_cfg: dict = {}
    if args.pipeline_config and os.path.exists(args.pipeline_config):
        with open(args.pipeline_config, "r", encoding="utf-8") as handle:
            pipeline_cfg = yaml.safe_load(handle) or {}
    source_language = (
        args.source_language
        or (pipeline_cfg.get("translate") or {}).get("source_language")
        or "zh"
    )

    rows = load_rows(args.csv_path)
    rows_total = len(rows)
    rows = select_rows(
        rows,
        limit=args.limit,
        sample=args.sample,
        seed=args.seed,
        ids_file=args.ids_file,
    )
    if not rows:
        raise SystemExit("no rows selected for audit")
    logger.info(
        "auditing %d/%d rows (source_language=%s)", len(rows), rows_total, source_language
    )

    records = audit_rows(rows, cfg, source_language)
    rows_by_id = {row.get("id", ""): row for row in rows}
    out_dir = resolve_out_dir(args.out_dir, args.csv_path)
    out_dir.mkdir(parents=True, exist_ok=True)
    llm_path = out_dir / "quality_audit_llm.jsonl"

    judge_stats: dict[str, Any] | None = None
    if args.llm_mode != "off":
        llm_cfg = load_llm_config(args.pipeline_config, args.llm_config)
        if args.model:
            llm_cfg["model"] = args.model
        if args.base_url:
            llm_cfg["base_url"] = args.base_url
        if args.api_key_env:
            llm_cfg["api_key_env"] = args.api_key_env
        if args.judge_max_tokens:
            llm_cfg["max_tokens"] = args.judge_max_tokens
        judge = QualityJudge(
            llm_cfg,
            workers=args.workers,
            disable_thinking=args.thinking == "off",
        )
        result = run_judge_stage(
            judge,
            records,
            rows_by_id,
            args.llm_mode,
            llm_path,
            judge_limit=args.judge_limit,
        )
        judge_stats = result["stats"]
        attach_verdicts(records, result["verdicts"])
    else:
        attach_verdicts(records, {})

    summary = summarize(
        args.csv_path,
        rows_total,
        records,
        judge_stats,
        args.config,
        source_language,
    )
    written = write_outputs(out_dir, records, summary, args.write_flagged)
    flagged = sum(1 for record in records if record.get("final_issues"))
    logger.info(
        "audit done: %d/%d rows flagged; %d clean",
        flagged,
        len(records),
        len(records) - flagged,
    )
    for path in written:
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
