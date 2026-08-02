"""Analysis 2/2 — SOURCE_GATE + LLM-GAP.

Consumes the chunks dumped by analyze_ingest.py and runs, per document and in
aggregate:

  1. the REAL deterministic source_gate (source_gate.source_gate_reason) with the
     same config the pipeline loads (preprocess_translations.yaml,
     math_protection enabled per config.yaml) -> reject-reason breakdown,
  2. advisory LLM-gap flags on the chunks that PASS the gate -> the junk that
     would reach translation in prod today (LLM approval is disabled), so we can
     judge whether the gate alone is enough for standards PDFs.

Usage:  .venv/bin/python analysis/analyze_gate.py   (run analyze_ingest.py first)
"""

import glob
import json
import os
from collections import Counter

from lib_analysis import OUT_DIR, GATE_CONFIG_PATH, llm_gap_flags

import preprocess_translations as pp
from source_gate import source_gate_reason, GATE_REASONS

GATE_CFG = pp.load_config(GATE_CONFIG_PATH)
# math_protection.enabled is true in config.yaml -> mirror it here.
MATH_PROTECTION = True


def analyze_doc(rel_path, chunks):
    gate_reasons = Counter()
    passed = []
    for c in chunks:
        reason = source_gate_reason(c, GATE_CFG, math_protection_enabled=MATH_PROTECTION)
        if reason:
            gate_reasons[reason] += 1
        else:
            passed.append(c)

    gap = Counter()
    gap_samples = {}
    for c in passed:
        flags = llm_gap_flags(c)
        for fl in flags:
            gap[fl] += 1
            gap_samples.setdefault(fl, c[:260].replace("\n", " "))

    total = len(chunks)
    gated = sum(gate_reasons.values())
    clean = len(passed) - sum(1 for c in passed if llm_gap_flags(c))
    return {
        "rel_path": rel_path,
        "total_chunks": total,
        "gate_rejected": gated,
        "gate_pass": len(passed),
        "gate_reasons": dict(gate_reasons.most_common()),
        "passed_but_flagged": total and sum(1 for c in passed if llm_gap_flags(c)),
        "llm_gap_flags": dict(gap.most_common()),
        "llm_gap_samples": gap_samples,
        "clean_pass": clean,
        "clean_pass_pct": round(100 * clean / total, 1) if total else 0.0,
    }


def main():
    files = sorted(glob.glob(os.path.join(OUT_DIR, "*.chunks.json")))
    if not files:
        raise SystemExit("No chunk dumps found. Run analyze_ingest.py first.")

    agg_gate = Counter()
    agg_gap = Counter()
    agg_total = 0
    agg_pass = 0
    agg_clean = 0
    records = []

    for path in files:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not data["chunks"]:
            continue
        rec = analyze_doc(data["rel_path"], data["chunks"])
        records.append(rec)
        agg_gate.update(rec["gate_reasons"])
        agg_gap.update(rec["llm_gap_flags"])
        agg_total += rec["total_chunks"]
        agg_pass += rec["gate_pass"]
        agg_clean += rec["clean_pass"]

        print(f"\n{'=' * 78}\nGATE: {rec['rel_path']}")
        print(f"  chunks={rec['total_chunks']}  gate_rejected={rec['gate_rejected']}  "
              f"gate_pass={rec['gate_pass']}")
        print(f"  gate reasons: {rec['gate_reasons'] or '(none)'}")
        print(f"  PASSED-but-flagged (gate misses)={rec['passed_but_flagged']}  "
              f"-> {rec['llm_gap_flags'] or '(none)'}")
        print(f"  CLEAN useful chunks: {rec['clean_pass']}/{rec['total_chunks']} "
              f"({rec['clean_pass_pct']}%)")
        for fl, sample in rec["llm_gap_samples"].items():
            print(f"    [{fl}] e.g.: {sample!r}")

    print(f"\n{'=' * 78}\nGATE SUMMARY (all docs)")
    print(f"  total chunks={agg_total}")
    print(f"  gate-rejected={sum(agg_gate.values())}  "
          f"({dict(agg_gate.most_common())})")
    print(f"  reasons NEVER fired: "
          f"{[r for r in GATE_REASONS if r not in agg_gate]}")
    print(f"  gate-pass={agg_pass}")
    print(f"  passed-but-flagged (reach translation as junk today): "
          f"{sum(agg_gap.values())}  {dict(agg_gap.most_common())}")
    print(f"  CLEAN useful chunks overall: {agg_clean}/{agg_total} "
          f"({round(100 * agg_clean / agg_total, 1) if agg_total else 0}%)")

    with open(os.path.join(OUT_DIR, "gate_report.json"), "w", encoding="utf-8") as f:
        json.dump(records, f, ensure_ascii=False, indent=2)
    print(f"  report -> {os.path.join(OUT_DIR, 'gate_report.json')}")


if __name__ == "__main__":
    main()
