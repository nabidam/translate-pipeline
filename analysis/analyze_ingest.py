"""Analysis 1/2 — INGESTION.

Runs the real pipeline's ingestion path (PyMuPDF extract -> quarantine check ->
split_into_chunks) on every std PDF, WITHOUT touching the DB or chunk cache.
Reports, per document and in aggregate:

  - page count, extracted chars, chars/page, quarantine verdict,
  - chunk count and chunk-size distribution,
  - a few sample chunks.

It also dumps each document's chunks to analysis/out/<slug>.chunks.json so the
gate analysis (analyze_gate.py) can consume the exact same chunks.

Usage:  .venv/bin/python analysis/analyze_ingest.py
"""

import json
import os
import re
import statistics

from lib_analysis import (
    OUT_DIR,
    MAX_CHARS,
    MIN_CHARS_PER_PAGE,
    discover_std_pdfs,
)

# Reuse the exact pipeline code.
from pdf_ingester import extract_pdf_text
from translate_text import split_into_chunks


def slugify(rel_path):
    return re.sub(r"[^A-Za-z0-9]+", "_", rel_path).strip("_")[:80]


def size_buckets(sizes):
    b = {"<=200": 0, "201-1000": 0, "1001-3000": 0, "3001-4000": 0, ">4000": 0}
    for s in sizes:
        if s <= 200:
            b["<=200"] += 1
        elif s <= 1000:
            b["201-1000"] += 1
        elif s <= 3000:
            b["1001-3000"] += 1
        elif s <= 4000:
            b["3001-4000"] += 1
        else:
            b[">4000"] += 1
    return b


def analyze_one(rel_path, abs_path):
    full_text, page_count = extract_pdf_text(abs_path)
    text_len = len(full_text.strip())
    quarantined = page_count == 0 or text_len < MIN_CHARS_PER_PAGE * max(page_count, 1)

    chunks = [] if quarantined else split_into_chunks(full_text, MAX_CHARS)
    sizes = [len(c) for c in chunks]

    rec = {
        "rel_path": rel_path,
        "page_count": page_count,
        "chars": text_len,
        "chars_per_page": round(text_len / max(page_count, 1), 1),
        "quarantined": quarantined,
        "quarantine_reason": (
            f"no_text_layer ({text_len} chars over {page_count} pages)"
            if quarantined
            else None
        ),
        "chunk_count": len(chunks),
        "chunk_size_min": min(sizes) if sizes else 0,
        "chunk_size_med": round(statistics.median(sizes), 1) if sizes else 0,
        "chunk_size_max": max(sizes) if sizes else 0,
        "size_buckets": size_buckets(sizes),
        "sample_chunks": chunks[:3],
    }

    # Dump chunks for the gate pass.
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, slugify(rel_path) + ".chunks.json"), "w",
              encoding="utf-8") as f:
        json.dump({"rel_path": rel_path, "chunks": chunks}, f, ensure_ascii=False)
    return rec


def main():
    records = []
    for rel_path, abs_path in discover_std_pdfs():
        print(f"\n{'=' * 78}\nINGEST: {rel_path}")
        rec = analyze_one(rel_path, abs_path)
        records.append(rec)
        print(f"  pages={rec['page_count']}  chars={rec['chars']}  "
              f"chars/page={rec['chars_per_page']}  quarantined={rec['quarantined']}")
        if rec["quarantined"]:
            print(f"  -> {rec['quarantine_reason']}")
            continue
        print(f"  chunks={rec['chunk_count']}  size min/med/max="
              f"{rec['chunk_size_min']}/{rec['chunk_size_med']}/{rec['chunk_size_max']}")
        print(f"  size buckets: {rec['size_buckets']}")
        for i, c in enumerate(rec["sample_chunks"]):
            preview = c[:220].replace("\n", " ")
            print(f"  sample[{i}] ({len(c)} ch): {preview!r}")

    with open(os.path.join(OUT_DIR, "ingest_report.json"), "w", encoding="utf-8") as f:
        json.dump(records, f, ensure_ascii=False, indent=2)

    # Aggregate
    active = [r for r in records if not r["quarantined"]]
    print(f"\n{'=' * 78}\nINGEST SUMMARY")
    print(f"  docs={len(records)}  active={len(active)}  "
          f"quarantined={len(records) - len(active)}")
    print(f"  total chunks={sum(r['chunk_count'] for r in records)}")
    print(f"  report -> {os.path.join(OUT_DIR, 'ingest_report.json')}")


if __name__ == "__main__":
    main()
