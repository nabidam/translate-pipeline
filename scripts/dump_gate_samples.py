#!/usr/bin/env python3
"""Dump sample chunks per gate verdict so a human can eyeball what is kept/dropped.

The smoke test says pymupdf4llm approves only 3-8% of chunks on the IEV
vocabularies. That is either correct (these documents really are mostly
tables, symbols and trilingual entries) or a gate mistuned for markdown
chunks -- and no aggregate number can tell the difference. This prints the
actual text.

Writes one file per (backend, reason) plus the approved set, and prints a
size-stratified sample so short junk and long prose are both visible.

Read-only. Usage:
    python scripts/dump_gate_samples.py \
        --pdf "stds/.../IEC 60050-321.pdf" --backend pymupdf4llm --per-reason 6
"""

import argparse
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import extractors  # noqa: E402
import preprocess_translations as pp  # noqa: E402
from source_gate import source_gate_reason  # noqa: E402
from translate_text import split_into_chunks, split_markdown_into_chunks  # noqa: E402

PREVIEW = 400


def clip(text, limit=PREVIEW):
    flat = " ".join(text.split())
    return flat[:limit] + ("..." if len(flat) > limit else "")


def stratified(chunks, n):
    """Sample across the size range, not just the head of the document."""
    if len(chunks) <= n:
        return chunks
    ordered = sorted(chunks, key=len)
    step = len(ordered) / n
    return [ordered[int(i * step)] for i in range(n)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pdf", required=True)
    parser.add_argument("--backend", default="pymupdf4llm")
    parser.add_argument("--gate-config", default="preprocess_translations.yaml")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--per-reason", type=int, default=6)
    parser.add_argument("--out-dir", default="scripts/out/samples")
    args = parser.parse_args()

    cfg = pp.load_config(args.gate_config)
    with open(args.config, "r", encoding="utf-8") as f:
        import yaml

        max_chars = int(
            (yaml.safe_load(f).get("translate", {}) or {}).get("max_chars", 4000)
        )

    gate = lambda text: source_gate_reason(text, cfg)  # noqa: E731
    result = extractors.extract(args.pdf, args.backend)
    chunks = (
        split_markdown_into_chunks(result.text, max_chars, block_gate=gate)
        if result.is_markdown
        else split_into_chunks(result.text, max_chars)
    )

    by_verdict = defaultdict(list)
    for chunk in chunks:
        by_verdict[gate(chunk) or "APPROVED"].append(chunk)

    print(f"{os.path.basename(args.pdf)} via {args.backend}: {len(chunks)} chunks\n")
    print(f"{'verdict':<30}{'chunks':>8}{'%':>7}{'dense_chars':>13}{'median':>8}")
    for verdict, group in sorted(by_verdict.items(), key=lambda kv: -len(kv[1])):
        dense = sum(len("".join(c.split())) for c in group)
        median = sorted(len(c) for c in group)[len(group) // 2]
        print(
            f"{verdict:<30}{len(group):>8}"
            f"{round(100.0 * len(group) / len(chunks), 1):>7}{dense:>13}{median:>8}"
        )

    os.makedirs(args.out_dir, exist_ok=True)
    stem = os.path.splitext(os.path.basename(args.pdf))[0][:40].replace(" ", "_")
    for verdict, group in by_verdict.items():
        print(f"\n{'=' * 70}\n{verdict}  ({len(group)} chunks)\n{'=' * 70}")
        for chunk in stratified(group, args.per_reason):
            print(f"\n  [{len(chunk)} chars] {clip(chunk)}")

        safe = verdict.replace("/", "_")
        path = os.path.join(args.out_dir, f"{stem}.{args.backend}.{safe}.txt")
        with open(path, "w", encoding="utf-8") as f:
            for chunk in group:
                f.write(chunk + "\n\n---8<---\n\n")

    print(f"\nfull text per verdict written under {args.out_dir}/")


if __name__ == "__main__":
    main()
