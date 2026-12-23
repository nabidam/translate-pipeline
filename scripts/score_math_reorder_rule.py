"""Score the inline-reorder contract rule against a captured canary dump.

`math_contract_canary.py --dump cand --dump-raw` stores, for every chunk, the
candidate text the validator saw. This reads that dump, rebuilds each chunk's
manifest with `mask()`, and re-runs the *real* validator with
`allow_reorder=True` on every chunk the shipped rule rejected - so a rule change
is measured against the same sample, with no new requests and no
re-implementation of the validator to drift from it.

    python scripts/math_contract_canary.py --ocr-text doc.txt --workers 6 \\
        --dump cand --dump-raw --base-url ... --model ...
    python scripts/score_math_reorder_rule.py cand.jsonl doc.txt fr

It reports, per recovered chunk, how many placeholders moved and how far, plus
the reject rate before and after. Writes nothing; prints a report.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import translate_text as tt
from math_protection import (
    _is_display_raw,
    mask,
    validate_protected,
)

ORDINAL = re.compile(r"__QP_MATH_[0-9a-f]{16}_([0-9]{4})__")


def ordinals(candidate):
    return [int(m.group(1)) for m in ORDINAL.finditer(candidate or "")]


def main(dump_path, text_path, language="fr"):
    with open(dump_path, encoding="utf-8") as handle:
        rows = [json.loads(line) for line in handle]
    with open(text_path, encoding="utf-8") as handle:
        text = handle.read()
    chunks = tt.split_into_chunks(text, 4000, language)
    assert len(chunks) == len(rows), (len(chunks), len(rows))

    failing = [r for r in rows if not r["ok"]]
    print(f"{len(rows)} chunks, {len(failing)} rejected by the shipped rule")

    outcomes = Counter()
    displacements = Counter()
    moved_kinds = Counter()
    recovered = []
    for row in failing:
        chunk = chunks[row["idx"]]
        manifest = mask(chunk).manifest
        if manifest is None:
            outcomes["no_manifest"] += 1
            continue
        candidate = row.get("raw_fa") or ""
        result = validate_protected(candidate, manifest, allow_reorder=True)
        if not result.accepted:
            outcomes[result.reason] += 1
            print(f"  chunk {row['idx']:>3} {row['reason']:<22} -> {result.reason}")
            continue
        recovered.append(row["idx"])
        observed = ordinals(candidate)
        for pos, ordinal in enumerate(observed):
            if pos == ordinal:
                continue
            displacements[pos - ordinal] += 1
            moved_kinds[
                "display" if _is_display_raw(manifest.spans[ordinal].raw) else "inline"
            ] += 1
            # Would the shipped rule have let this slot move?
            if _is_display_raw(manifest.spans[ordinal].raw) != _is_display_raw(
                manifest.spans[pos].raw
            ):
                moved_kinds["crossed-display"] += 1
        print(
            f"  chunk {row['idx']:>3} {row['reason']:<22} -> accepted, "
            f"{sum(1 for p, o in enumerate(observed) if p != o)}/{len(manifest.spans)} "
            f"moved, max |d| {max((abs(p - o) for p, o in enumerate(observed) if p != o), default=0)}"
        )

    print("\noutcomes:", dict(outcomes))
    print("recovered chunks:", recovered)
    print("displacement histogram:", dict(sorted(displacements.items())))
    print("moved span kinds:", dict(moved_kinds))
    if failing:
        left = len(failing) - len(recovered)
        print(
            f"\nreject rate {len(failing)}/{len(rows)} = "
            f"{100.0 * len(failing) / len(rows):.1f}% -> {left}/{len(rows)} = "
            f"{100.0 * left / len(rows):.1f}% ({len(recovered)} recovered)"
        )


if __name__ == "__main__":
    main(*sys.argv[1:])
