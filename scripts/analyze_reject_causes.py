#!/usr/bin/env python3
"""Diagnose WHY postprocess rejects so much of the standards translation set.

The rejection reasons from ``analyze_translation_rejections.py`` are symptoms.
This script measures the upstream conditions that produce them:

1. passthrough      -- fa is byte-identical (or near-identical) to en, i.e. the
                       translator returned the source untranslated. Such a pair
                       cannot carry Persian script, so it is rejected downstream
                       as ``low_persian_script_signal`` no matter the threshold.
2. glyph explosion  -- PDF text extracted one glyph per line ("S\\nt\\na\\nte").
                       The source gate sees plausible Latin characters and lets
                       it through; the translator cannot translate it.
3. gate replay      -- re-runs source_gate on the English side of every rejected
                       row to separate "the gate should have caught this" from
                       "the gate had no rule for this".
4. sensitivity      -- how many rejects each threshold change would actually
                       recover, so tuning effort goes where the mass is.

Read-only. Usage:
    python scripts/analyze_reject_causes.py --input final_translations_stds.csv
"""

import argparse
import csv
import json
import os
import re
import sys
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import preprocess_translations as pp  # noqa: E402

try:
    import source_gate
except Exception as exc:  # pragma: no cover - optional dependency (lingua)
    source_gate = None
    _GATE_IMPORT_ERROR = exc
else:
    _GATE_IMPORT_ERROR = None

csv.field_size_limit(10 * 1024 * 1024)

WS_RE = re.compile(r"\s+")
SAMPLE_CHARS = 200


def read_rows(path):
    with open(path, "r", newline="", encoding="utf-8-sig") as src:
        reader = csv.DictReader(src)
        mapping = pp.normalize_fieldnames(reader.fieldnames)
        for raw in reader:
            yield {c: raw.get(s, "") for c, s in mapping.items()}


def corpus_of(row_id):
    parts = str(row_id or "").split(":")
    return parts[0] if parts and parts[0] else "unknown"


def squash(text):
    return WS_RE.sub("", text)


def glyph_explosion_score(text):
    """Fraction of non-empty lines that hold a single character.

    pymupdf-style per-glyph extraction yields runs of one-character lines; real
    prose almost never does. Lines are counted before whitespace collapsing, so
    this must run on the raw CSV field, not the normalized text.
    """
    lines = [ln.strip() for ln in text.splitlines()]
    lines = [ln for ln in lines if ln]
    if not lines:
        return 0.0, 0
    singles = sum(1 for ln in lines if len(ln) == 1)
    return singles / len(lines), len(lines)


def mean_token_len(text):
    tokens = text.split()
    return sum(len(t) for t in tokens) / len(tokens) if tokens else 0.0


def classify(row):
    """Bucket a row by its dominant upstream defect. First match wins."""
    en_raw, fa_raw = row["en"], row["fa"]
    en_sq, fa_sq = squash(en_raw), squash(fa_raw)
    fa_arabic = pp.char_ratio(pp.ARABIC_RE, fa_raw)
    explosion, line_count = glyph_explosion_score(en_raw)

    if not en_sq or not fa_sq:
        bucket = "empty_side"
    elif en_sq == fa_sq:
        bucket = "passthrough_identical"
    elif fa_arabic == 0.0:
        bucket = "no_persian_at_all"
    elif fa_arabic < 0.25:
        bucket = "mostly_latin_target"
    else:
        bucket = "translated"

    return {
        "bucket": bucket,
        "fa_arabic_ratio": fa_arabic,
        "explosion": explosion,
        "exploded": explosion >= 0.5 and line_count >= 4,
        "line_count": line_count,
        "en_mean_token_len": mean_token_len(en_raw),
        "en_chars": len(en_sq),
    }


def gate_verdict(row, cfg):
    """Run the pre-translation source gate on the English side of a row."""
    if source_gate is None:
        return "gate_unavailable"
    for fn_name in ("source_gate_reason", "evaluate", "gate_reason", "reject_reason", "check"):
        fn = getattr(source_gate, fn_name, None)
        if callable(fn):
            try:
                result = fn(row["en"], cfg)
            except TypeError:
                try:
                    result = fn({"en": row["en"], "fa": row["fa"], "domain": row["domain"]}, cfg)
                except Exception as exc:
                    return f"gate_error:{type(exc).__name__}"
            except Exception as exc:
                return f"gate_error:{type(exc).__name__}"
            if result is None:
                return "gate_would_accept"
            if isinstance(result, str):
                return f"gate_would_reject:{result}"
            if isinstance(result, (tuple, list)) and result:
                return f"gate_would_reject:{result[0]}"
            return "gate_would_accept"
    return "gate_entrypoint_not_found"


def pct(part, whole):
    return round(100.0 * part / whole, 2) if whole else 0.0


def clip(text):
    flat = " ".join(text.split())
    return flat[:SAMPLE_CHARS] + ("..." if len(flat) > SAMPLE_CHARS else "")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", default="final_translations_stds.csv")
    parser.add_argument("--config", default="preprocess_translations.yaml")
    parser.add_argument("--out-dir", default="scripts/out")
    parser.add_argument(
        "--gate-replay",
        action="store_true",
        help="also re-run source_gate on rejected rows (slower)",
    )
    args = parser.parse_args()

    cfg = pp.load_config(args.config)

    total = 0
    buckets = Counter()
    bucket_by_corpus = defaultdict(Counter)
    bucket_by_domain = defaultdict(Counter)
    exploded = 0
    exploded_by_bucket = Counter()
    gate_counts = Counter()
    samples = defaultdict(list)
    corpus_rows = Counter()
    domain_rows = Counter()

    # Sensitivity: how many rejects would each single threshold relaxation save?
    recoverable = Counter()

    for projected in read_rows(args.input):
        total += 1
        row = pp.canonicalize_row(projected, cfg)
        raw = {"en": projected["en"], "fa": projected["fa"], "domain": row["domain"]}
        info = classify(raw)
        corpus = corpus_of(row["id"])
        buckets[info["bucket"]] += 1
        corpus_rows[corpus] += 1
        domain_rows[row["domain"]] += 1
        bucket_by_corpus[corpus][info["bucket"]] += 1
        bucket_by_domain[row["domain"]][info["bucket"]] += 1
        if info["exploded"]:
            exploded += 1
            exploded_by_bucket[info["bucket"]] += 1

        if len(samples[info["bucket"]]) < 6:
            samples[info["bucket"]].append(
                {
                    "id": row["id"],
                    "fa_arabic_ratio": round(info["fa_arabic_ratio"], 3),
                    "explosion": round(info["explosion"], 3),
                    "en": clip(projected["en"]),
                    "fa": clip(projected["fa"]),
                }
            )

        # A row rejected only for Persian-script ratio, whose target IS Persian
        # but sits under the threshold, is recoverable by tuning. One whose
        # target has zero Persian is not -- it was never translated.
        if info["bucket"] == "mostly_latin_target":
            recoverable["persian_ratio_threshold"] += 1
        elif info["bucket"] in ("passthrough_identical", "no_persian_at_all"):
            recoverable["needs_retranslation"] += 1

        if args.gate_replay and info["bucket"] != "translated":
            gate_counts[gate_verdict(raw, cfg)] += 1

    print(f"\n== translation outcome buckets ({total} rows) ==")
    print(f"{'bucket':<26}{'rows':>10}{'%':>8}")
    for bucket, count in buckets.most_common():
        print(f"{bucket:<26}{count:>10}{pct(count, total):>8}")

    print(f"\n== glyph-exploded source text ==")
    print(f"rows with >=50% single-char lines: {exploded} ({pct(exploded, total)}%)")
    for bucket, count in exploded_by_bucket.most_common():
        print(f"  in bucket {bucket:<24}{count:>8} ({pct(count, buckets[bucket])}% of bucket)")

    print(f"\n== per-domain outcome ==")
    print(f"{'domain':<44}{'rows':>8}{'translated%':>13}{'passthrough%':>14}")
    for domain, drows in domain_rows.most_common():
        b = bucket_by_domain[domain]
        print(
            f"{domain[:42]:<44}{drows:>8}"
            f"{pct(b['translated'], drows):>13}"
            f"{pct(b['passthrough_identical'], drows):>14}"
        )

    print(f"\n== worst corpora by untranslated share (>=100 rows) ==")
    ranked = [
        (c, n, bucket_by_corpus[c])
        for c, n in corpus_rows.items()
        if n >= 100
    ]
    ranked.sort(key=lambda t: (t[2]["translated"] / t[1]))
    print(f"{'corpus':<12}{'rows':>8}{'translated%':>13}{'passthrough%':>14}{'exploded-src':>14}")
    for corpus, n, b in ranked[:25]:
        print(
            f"{corpus:<12}{n:>8}{pct(b['translated'], n):>13}"
            f"{pct(b['passthrough_identical'], n):>14}"
            f"{pct(sum(v for k, v in b.items() if k != 'translated'), n):>14}"
        )

    print(f"\n== recoverability ==")
    for key, count in recoverable.most_common():
        print(f"{key:<28}{count:>10}{pct(count, total):>8}%")
    print(
        "  persian_ratio_threshold = target has some Persian but under "
        "min_fa_arabic_ratio -> tunable\n"
        "  needs_retranslation     = target has no Persian at all -> no "
        "threshold change helps"
    )

    if args.gate_replay:
        print(f"\n== source_gate replay on non-translated rows ==")
        if _GATE_IMPORT_ERROR is not None:
            print(f"  source_gate unavailable: {_GATE_IMPORT_ERROR}")
        for verdict, count in gate_counts.most_common(20):
            print(f"{verdict:<48}{count:>10}")

    print(f"\n== samples ==")
    for bucket, _ in buckets.most_common():
        print(f"\n--- {bucket} ---")
        for s in samples[bucket]:
            print(f"  [{s['id']}] fa_ar={s['fa_arabic_ratio']} explode={s['explosion']}")
            print(f"    en: {s['en']}")
            print(f"    fa: {s['fa']}")

    os.makedirs(args.out_dir, exist_ok=True)
    out_path = os.path.join(args.out_dir, "reject_causes.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "input": args.input,
                "rows": total,
                "buckets": dict(buckets),
                "exploded_source_rows": exploded,
                "exploded_by_bucket": dict(exploded_by_bucket),
                "bucket_by_domain": {d: dict(c) for d, c in bucket_by_domain.items()},
                "bucket_by_corpus": {c: dict(v) for c, v in bucket_by_corpus.items()},
                "recoverable": dict(recoverable),
                "gate_replay": dict(gate_counts),
                "samples": {b: s for b, s in samples.items()},
            },
            f,
            ensure_ascii=False,
            indent=2,
        )
    print(f"\nwrote {out_path}")


if __name__ == "__main__":
    main()
