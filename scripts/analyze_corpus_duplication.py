#!/usr/bin/env python3
"""Find corpora that were ingested twice and quantify the duplicate rejections.

The postprocess dedup filter reports ``duplicate_exact_pair`` per row, which
hides the shape of the problem: whether duplicates are scattered near-repeats
inside one document, or whole documents ingested under two corpus ids. Those
need opposite fixes, so this script separates them.

For every corpus it hashes the ordered sequence of English chunks and groups
corpora whose content overlaps, then reports how many rows would disappear if
only one copy of each document were kept.

Read-only. Usage:
    python scripts/analyze_corpus_duplication.py --input final_translations_stds.csv
"""

import argparse
import csv
import hashlib
import json
import os
import sys
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import preprocess_translations as pp  # noqa: E402

csv.field_size_limit(10 * 1024 * 1024)


def read_rows(path):
    with open(path, "r", newline="", encoding="utf-8-sig") as src:
        reader = csv.DictReader(src)
        mapping = pp.normalize_fieldnames(reader.fieldnames)
        for raw in reader:
            yield {c: raw.get(s, "") for c, s in mapping.items()}


def corpus_of(row_id):
    parts = str(row_id or "").split(":")
    return parts[0] if parts and parts[0] else "unknown"


def chunk_hash(text):
    return hashlib.sha1(pp.normalize_for_hash(text).encode("utf-8")).hexdigest()[:16]


def pct(part, whole):
    return round(100.0 * part / whole, 2) if whole else 0.0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", default="final_translations_stds.csv")
    parser.add_argument("--out-dir", default="scripts/out")
    parser.add_argument("--min-rows", type=int, default=20)
    args = parser.parse_args()

    corpus_chunks = defaultdict(set)
    corpus_rows = Counter()
    corpus_domain = {}
    global_chunk_owners = defaultdict(set)

    for row in read_rows(args.input):
        corpus = corpus_of(row["id"])
        h = chunk_hash(row["en"])
        corpus_chunks[corpus].add(h)
        corpus_rows[corpus] += 1
        corpus_domain.setdefault(corpus, row.get("domain", ""))
        global_chunk_owners[h].add(corpus)

    total_rows = sum(corpus_rows.values())

    # Intra-corpus duplication: rows minus distinct chunks.
    print(f"\n== intra-corpus duplication (top 20 by duplicate rows) ==")
    print(f"{'corpus':<10}{'rows':>9}{'distinct':>10}{'dup_rows':>10}{'dup%':>8}")
    intra = [
        (c, corpus_rows[c], len(corpus_chunks[c]), corpus_rows[c] - len(corpus_chunks[c]))
        for c in corpus_rows
        if corpus_rows[c] >= args.min_rows
    ]
    intra.sort(key=lambda t: t[3], reverse=True)
    for corpus, rows, distinct, dup in intra[:20]:
        print(f"{corpus:<10}{rows:>9}{distinct:>10}{dup:>10}{pct(dup, rows):>8}")
    total_intra = sum(t[3] for t in intra)
    print(f"total intra-corpus duplicate rows: {total_intra} ({pct(total_intra, total_rows)}%)")

    # Cross-corpus duplication: corpora sharing most of their content.
    candidates = [c for c in corpus_rows if corpus_rows[c] >= args.min_rows]
    pairs = []
    for i, a in enumerate(candidates):
        for b in candidates[i + 1 :]:
            sa, sb = corpus_chunks[a], corpus_chunks[b]
            if not sa or not sb:
                continue
            overlap = len(sa & sb)
            if not overlap:
                continue
            jaccard = overlap / len(sa | sb)
            if jaccard >= 0.5:
                pairs.append(
                    {
                        "a": a,
                        "b": b,
                        "a_rows": corpus_rows[a],
                        "b_rows": corpus_rows[b],
                        "overlap_chunks": overlap,
                        "jaccard": round(jaccard, 4),
                        "domain_a": corpus_domain[a],
                        "domain_b": corpus_domain[b],
                    }
                )
    pairs.sort(key=lambda p: p["overlap_chunks"], reverse=True)

    print(f"\n== duplicated documents (corpus pairs with jaccard >= 0.5) ==")
    print(f"{'corpus_a':<10}{'corpus_b':<10}{'a_rows':>9}{'b_rows':>9}{'overlap':>9}{'jaccard':>9}")
    for p in pairs[:30]:
        print(
            f"{p['a']:<10}{p['b']:<10}{p['a_rows']:>9}{p['b_rows']:>9}"
            f"{p['overlap_chunks']:>9}{p['jaccard']:>9}"
        )
    redundant_rows = sum(min(p["a_rows"], p["b_rows"]) for p in pairs)
    print(
        f"rows in the smaller copy of each duplicated pair: {redundant_rows} "
        f"({pct(redundant_rows, total_rows)}% of input)"
    )

    multi = Counter(len(owners) for owners in global_chunk_owners.values())
    print(f"\n== distinct English chunks by number of owning corpora ==")
    for owners_count, n in sorted(multi.items()):
        print(f"  in {owners_count} corpora: {n} chunks")

    os.makedirs(args.out_dir, exist_ok=True)
    out_path = os.path.join(args.out_dir, "corpus_duplication.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "input": args.input,
                "total_rows": total_rows,
                "corpora": len(corpus_rows),
                "intra_corpus_duplicate_rows": total_intra,
                "duplicate_corpus_pairs": pairs,
                "redundant_rows_from_duplicate_corpora": redundant_rows,
                "chunks_by_owner_count": {str(k): v for k, v in sorted(multi.items())},
            },
            f,
            ensure_ascii=False,
            indent=2,
        )
    print(f"\nwrote {out_path}")


if __name__ == "__main__":
    main()
