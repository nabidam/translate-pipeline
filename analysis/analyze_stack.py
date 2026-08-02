"""Prototype — RECOMMENDED STACK (pymupdf4llm + lingua), analysis-only.

Measures the clean-useful-% lift from swapping the pipeline's extraction and
adding a real language filter, WITHOUT changing any pipeline code:

  - extraction: pymupdf4llm.to_markdown() instead of PyMuPDF get_text("text").
    Markdown keeps tables as `| ... |` pipe rows (so the EXISTING source_gate
    `table_like` rule finally fires) and headings as `#`, instead of linearizing
    columns into salad.
  - chunking: the SAME translate_text.split_into_chunks(max_chars=4000), so the
    comparison against the baseline is apples-to-apples.
  - gate: the SAME source_gate.source_gate_reason.
  - language: lingua-language-detector rejects non-English chunks (the bilingual
    en-fr / en-de blind spot). Applied only to chunks with >=MIN_LANG_WORDS words
    to avoid false positives on short headings/symbols.

Reports per-doc and aggregate clean-% and compares to the baseline gate_report.

Usage:  .venv/bin/python analysis/analyze_stack.py   (run analyze_gate.py first
        for the baseline comparison; falls back gracefully if absent)
"""

import glob
import json
import os
from collections import Counter

from lib_analysis import (
    OUT_DIR,
    MAX_CHARS,
    MIN_CHARS_PER_PAGE,
    GATE_CONFIG_PATH,
    discover_std_pdfs,
    llm_gap_flags,
)

import preprocess_translations as pp
# Exercise the SHIPPED code path: the pluggable extractor + markdown-aware
# (packing) chunker + sci-tag strip, not a hand-rolled prototype.
from extractors import extract as extract_document
from translate_text import split_markdown_into_chunks
from source_gate import source_gate_reason

from lingua import Language, LanguageDetectorBuilder

GATE_CFG = pp.load_config(GATE_CONFIG_PATH)
MATH_PROTECTION = True

# Languages plausibly present in these standards (ISO/IEC bilingual + neighbours).
_LANGS = [
    Language.ENGLISH,
    Language.FRENCH,
    Language.GERMAN,
    Language.SPANISH,
    Language.ITALIAN,
]
_DETECTOR = (
    LanguageDetectorBuilder.from_languages(*_LANGS)
    .with_preloaded_language_models()
    .build()
)
MIN_LANG_WORDS = 5  # don't language-judge very short headings/symbol strings


def is_non_english(text):
    """True when lingua's dominant language for a long-enough chunk isn't English."""
    if pp.word_count(text) < MIN_LANG_WORDS:
        return False
    lang = _DETECTOR.detect_language_of(text)
    return lang is not None and lang != Language.ENGLISH


def slug(rel_path):
    import re
    return re.sub(r"[^A-Za-z0-9]+", "_", rel_path).strip("_")[:80]


def _block_gate(text):
    return source_gate_reason(text, GATE_CFG, math_protection_enabled=MATH_PROTECTION)


def analyze_doc(rel_path, abs_path):
    md = extract_document(abs_path, "pymupdf4llm").text
    # Gate-aware packing: gate each markdown block, pack only gate-clean prose.
    chunks = split_markdown_into_chunks(md, MAX_CHARS, block_gate=_block_gate)

    gate_reasons = Counter()
    lang_rejected = 0
    passed = []
    for c in chunks:
        reason = source_gate_reason(c, GATE_CFG, math_protection_enabled=MATH_PROTECTION)
        if reason:
            gate_reasons[reason] += 1
            continue
        if is_non_english(c):
            lang_rejected += 1
            continue
        passed.append(c)

    # Residual junk the (gate + language) still lets through, by the same
    # advisory flags used on the baseline.
    residual = Counter()
    for c in passed:
        for fl in llm_gap_flags(c):
            residual[fl] += 1
    clean = sum(1 for c in passed if not llm_gap_flags(c))

    total = len(chunks)
    return {
        "rel_path": rel_path,
        "total_chunks": total,
        "gate_rejected": sum(gate_reasons.values()),
        "gate_reasons": dict(gate_reasons.most_common()),
        "lang_rejected": lang_rejected,
        "pass": len(passed),
        "residual_flags": dict(residual.most_common()),
        "clean_pass": clean,
        "clean_pass_pct": round(100 * clean / total, 1) if total else 0.0,
    }


def load_baseline():
    path = os.path.join(OUT_DIR, "gate_report.json")
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return {r["rel_path"]: r for r in json.load(f)}


def main():
    baseline = load_baseline()
    records = []
    agg_total = agg_clean = 0
    base_total = base_clean = 0

    for rel_path, abs_path in discover_std_pdfs():
        print(f"\n{'=' * 78}\nSTACK: {rel_path}")
        rec = analyze_doc(rel_path, abs_path)
        records.append(rec)
        agg_total += rec["total_chunks"]
        agg_clean += rec["clean_pass"]

        b = baseline.get(rel_path)
        base_str = ""
        if b:
            base_total += b["total_chunks"]
            base_clean += b["clean_pass"]
            base_str = (
                f"   (baseline {b['clean_pass']}/{b['total_chunks']} "
                f"= {b['clean_pass_pct']}%)"
            )
        print(f"  chunks={rec['total_chunks']}  gate_rej={rec['gate_rejected']}  "
              f"lang_rej={rec['lang_rejected']}  pass={rec['pass']}")
        print(f"  gate reasons: {rec['gate_reasons'] or '(none)'}")
        print(f"  residual junk flags: {rec['residual_flags'] or '(none)'}")
        approved = rec["pass"] or 1
        print(f"  CLEAN useful: {rec['clean_pass']}/{rec['total_chunks']} "
              f"({rec['clean_pass_pct']}%){base_str}")
        print(f"  quality of APPROVED (what gets translated): "
              f"{rec['clean_pass']}/{rec['pass']} "
              f"({round(100 * rec['clean_pass'] / approved, 1)}%)")

    print(f"\n{'=' * 78}\nSTACK SUMMARY")
    print(f"  clean useful overall: {agg_clean}/{agg_total} "
          f"({round(100 * agg_clean / agg_total, 1) if agg_total else 0}%)")
    if base_total:
        print(f"  baseline overall:     {base_clean}/{base_total} "
              f"({round(100 * base_clean / base_total, 1)}%)")

    with open(os.path.join(OUT_DIR, "stack_report.json"), "w", encoding="utf-8") as f:
        json.dump(records, f, ensure_ascii=False, indent=2)
    print(f"  report -> {os.path.join(OUT_DIR, 'stack_report.json')}")


if __name__ == "__main__":
    main()
