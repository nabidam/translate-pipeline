#!/usr/bin/env python3
"""Replay the postprocess filters over a final translations CSV and explain rejections.

Read-only investigation tool: it imports the real filter functions from
``preprocess_translations`` and re-runs them row by row, so the attribution it
prints is exactly what the pipeline decided -- no reimplementation drift.

For every input row it records:

* ``first_reason``  -- the reason the pipeline actually used (first match wins).
* ``all_reasons``   -- every filter that would have fired, which shows whether a
  reason is a single strict threshold or a genuinely broken pair.

It also cross-checks the replay against an already produced preprocessed CSV so
a mismatch between "what the filters do now" and "what produced that file" is
visible instead of silently assumed away.

Usage:
    python scripts/analyze_translation_rejections.py \
        --input final_translations_stds.csv \
        --preprocessed preprocessed_translations_stds.csv \
        --config preprocess_translations.yaml \
        --out-dir scripts/out
"""

import argparse
import csv
import json
import os
import sys
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import preprocess_translations as pp  # noqa: E402

csv.field_size_limit(10 * 1024 * 1024)

SAMPLES_PER_REASON = 8
SAMPLE_CHARS = 220


def read_rows(path):
    with open(path, "r", newline="", encoding="utf-8-sig") as src:
        reader = csv.DictReader(src)
        mapping = pp.normalize_fieldnames(reader.fieldnames)
        missing = [c for c in pp.CANONICAL_COLUMNS if c not in mapping]
        if missing:
            raise ValueError(f"{path} missing columns: {missing} (has {reader.fieldnames})")
        for raw in reader:
            yield {canonical: raw.get(source, "") for canonical, source in mapping.items()}


def corpus_of(row_id):
    """Corpus key from an id. Handles both ``shard:corpus:idx`` and the
    two-field ``corpus:idx`` form the standards export actually emits."""
    parsed = pp.parse_id(row_id)
    if parsed is not None:
        return f"{parsed['shard']}:{parsed['corpus_id']}"
    parts = str(row_id or "").split(":")
    if len(parts) == 2 and parts[0]:
        return parts[0]
    return "unparsable_id"


def clip(text):
    flat = " ".join(text.split())
    return flat[:SAMPLE_CHARS] + ("..." if len(flat) > SAMPLE_CHARS else "")


def replay(input_path, cfg):
    """Run every filter on every row. Returns per-row verdicts plus aggregates."""
    seen = {"ids": set(), "exact_pairs": set(), "normalized_pairs": set()}
    verdicts = []
    first_counts = Counter()
    any_counts = Counter()
    reason_by_domain = defaultdict(Counter)
    reason_by_corpus = defaultdict(Counter)
    samples = defaultdict(list)
    accepted_ids = set()

    for projected in read_rows(input_path):
        row = pp.canonicalize_row(projected, cfg)
        matched = []
        for filter_fn in pp.FILTERS:
            reason = filter_fn(row, cfg)
            if reason:
                matched.append(reason)

        # Dedup is stateful: it must only observe rows the filters let through,
        # exactly as preprocess() sequences it.
        first = matched[0] if matched else None
        if first is None:
            first = pp.dedup_reason(row, cfg, seen)
            if first:
                matched.append(first)

        if first is None:
            pp.mark_seen(row, cfg, seen)
            accepted_ids.add(row["id"])
        else:
            first_counts[first] += 1
            reason_by_domain[row["domain"]][first] += 1
            reason_by_corpus[corpus_of(row["id"])][first] += 1
            for reason in matched:
                any_counts[reason] += 1
            if len(samples[first]) < SAMPLES_PER_REASON:
                samples[first].append(
                    {
                        "id": row["id"],
                        "domain": row["domain"],
                        "all_reasons": matched,
                        "en": clip(row["en"]),
                        "fa": clip(row["fa"]),
                        "en_chars": len(row["en"]),
                        "fa_chars": len(row["fa"]),
                    }
                )

        verdicts.append(
            {
                "id": row["id"],
                "domain": row["domain"],
                "corpus": corpus_of(row["id"]),
                "first_reason": first or "",
                "all_reasons": "|".join(matched),
                "en_chars": len(row["en"]),
                "fa_chars": len(row["fa"]),
                "en_words": pp.word_count(row["en"]),
                "fa_words": pp.word_count(row["fa"]),
            }
        )

    return {
        "verdicts": verdicts,
        "first_counts": first_counts,
        "any_counts": any_counts,
        "reason_by_domain": reason_by_domain,
        "reason_by_corpus": reason_by_corpus,
        "samples": samples,
        "accepted_ids": accepted_ids,
    }


def sole_reason_counts(verdicts):
    """Rows whose only firing filter is X -- relaxing X alone would recover them."""
    counts = Counter()
    for v in verdicts:
        reasons = [r for r in v["all_reasons"].split("|") if r]
        if len(reasons) == 1:
            counts[reasons[0]] += 1
    return counts


def cross_check(accepted_ids, preprocessed_path):
    actual = set()
    for projected in read_rows(preprocessed_path):
        actual.add((projected.get("id") or "").strip())
    return {
        "preprocessed_rows": len(actual),
        "replay_accepted": len(accepted_ids),
        "in_replay_not_in_file": len(accepted_ids - actual),
        "in_file_not_in_replay": len(actual - accepted_ids),
        "sample_in_file_not_in_replay": sorted(actual - accepted_ids)[:20],
        "sample_in_replay_not_in_file": sorted(accepted_ids - actual)[:20],
    }


def pct(part, whole):
    return round(100.0 * part / whole, 2) if whole else 0.0


def print_report(result, total, sole, check):
    rejected = total - len(result["accepted_ids"])
    print(f"\n== totals ==")
    print(f"rows            {total}")
    print(f"accepted        {len(result['accepted_ids'])} ({pct(len(result['accepted_ids']), total)}%)")
    print(f"rejected        {rejected} ({pct(rejected, total)}%)")

    print(f"\n== rejection reasons (first match = what the pipeline recorded) ==")
    print(f"{'reason':<32}{'first':>10}{'%rows':>9}{'any':>10}{'sole':>8}")
    for reason, count in result["first_counts"].most_common():
        print(
            f"{reason:<32}{count:>10}{pct(count, total):>9}"
            f"{result['any_counts'][reason]:>10}{sole[reason]:>8}"
        )
    print(
        "\n  first = rows rejected by this filter (earlier filters had passed)\n"
        "  any   = rows this filter would reject regardless of ordering\n"
        "  sole  = rows where this is the ONLY firing filter (recoverable by "
        "relaxing it alone)"
    )

    print(f"\n== per-domain reject rate ==")
    domain_totals = Counter(v["domain"] for v in result["verdicts"])
    print(f"{'domain':<46}{'rows':>9}{'rejected':>10}{'%':>8}  top reason")
    for domain, dtotal in domain_totals.most_common():
        drej = sum(result["reason_by_domain"][domain].values())
        top = result["reason_by_domain"][domain].most_common(1)
        top_s = f"{top[0][0]} ({top[0][1]})" if top else "-"
        print(f"{domain[:44]:<46}{dtotal:>9}{drej:>10}{pct(drej, dtotal):>8}  {top_s}")

    print(f"\n== worst corpora (reject count) ==")
    corpus_totals = Counter(v["corpus"] for v in result["verdicts"])
    worst = sorted(
        corpus_totals,
        key=lambda c: sum(result["reason_by_corpus"][c].values()),
        reverse=True,
    )[:20]
    print(f"{'corpus':<26}{'rows':>8}{'rejected':>10}{'%':>8}  top reasons")
    for corpus in worst:
        ctotal = corpus_totals[corpus]
        crej = sum(result["reason_by_corpus"][corpus].values())
        tops = ", ".join(f"{r}={n}" for r, n in result["reason_by_corpus"][corpus].most_common(3))
        print(f"{corpus[:24]:<26}{ctotal:>8}{crej:>10}{pct(crej, ctotal):>8}  {tops}")

    if check:
        print(f"\n== cross-check vs preprocessed CSV ==")
        for key in (
            "preprocessed_rows",
            "replay_accepted",
            "in_replay_not_in_file",
            "in_file_not_in_replay",
        ):
            print(f"{key:<26}{check[key]}")
        if check["in_file_not_in_replay"] or check["in_replay_not_in_file"]:
            print(
                "  MISMATCH: current filters/config disagree with the run that "
                "produced the preprocessed CSV (config changed since, or a "
                "different input)."
            )

    print(f"\n== samples per reason ==")
    for reason, _ in result["first_counts"].most_common():
        print(f"\n--- {reason} ---")
        for s in result["samples"][reason]:
            print(f"  [{s['id']}] en({s['en_chars']}): {s['en']}")
            print(f"  {'':<{len(s['id']) + 4}}fa({s['fa_chars']}): {s['fa']}")
            if len(s["all_reasons"]) > 1:
                print(f"  {'':<{len(s['id']) + 4}}also: {', '.join(s['all_reasons'][1:])}")
            print()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", default="final_translations_stds.csv")
    parser.add_argument("--preprocessed", default="preprocessed_translations_stds.csv")
    parser.add_argument("--config", default="preprocess_translations.yaml")
    parser.add_argument("--out-dir", default="scripts/out")
    parser.add_argument("--limit", type=int, default=0, help="stop after N rows (0 = all)")
    args = parser.parse_args()

    cfg = pp.load_config(args.config)
    result = replay(args.input, cfg)
    if args.limit:
        result["verdicts"] = result["verdicts"][: args.limit]
    total = len(result["verdicts"])
    sole = sole_reason_counts(result["verdicts"])
    check = (
        cross_check(result["accepted_ids"], args.preprocessed)
        if args.preprocessed and os.path.exists(args.preprocessed)
        else None
    )

    print_report(result, total, sole, check)

    os.makedirs(args.out_dir, exist_ok=True)
    verdict_path = os.path.join(args.out_dir, "reject_verdicts.csv")
    with open(verdict_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(result["verdicts"][0].keys()))
        writer.writeheader()
        writer.writerows(result["verdicts"])

    summary_path = os.path.join(args.out_dir, "reject_summary.json")
    with open(summary_path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "input": args.input,
                "config": args.config,
                "rows": total,
                "accepted": len(result["accepted_ids"]),
                "rejected": total - len(result["accepted_ids"]),
                "reject_ratio": pct(total - len(result["accepted_ids"]), total),
                "first_match_reasons": dict(result["first_counts"]),
                "any_match_reasons": dict(result["any_counts"]),
                "sole_reason_reasons": dict(sole),
                "reason_by_domain": {d: dict(c) for d, c in result["reason_by_domain"].items()},
                "reason_by_corpus": {c: dict(v) for c, v in result["reason_by_corpus"].items()},
                "samples": {r: s for r, s in result["samples"].items()},
                "cross_check": check,
            },
            f,
            ensure_ascii=False,
            indent=2,
        )
    print(f"\nwrote {verdict_path}")
    print(f"wrote {summary_path}")


if __name__ == "__main__":
    main()
