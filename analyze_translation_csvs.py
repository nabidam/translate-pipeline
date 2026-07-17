"""Audit raw and cleaned translation CSVs against the preprocessing rules.

This is read-only.  It explains why rows would be removed and estimates the
effect of conservative YAML-only threshold changes before applying them.
"""

import argparse
import copy
import csv
from collections import Counter, defaultdict

import preprocess_translations as pp


def read_rows(path):
    with open(path, "r", newline="", encoding="utf-8-sig") as source:
        return list(csv.DictReader(source))


def rejection_reason(row, cfg, seen=None):
    for filter_fn in pp.FILTERS:
        reason = filter_fn(row, cfg)
        if reason:
            return reason
    return pp.dedup_reason(row, cfg, seen) if seen is not None else None


def audit_raw(rows, cfg):
    """Run the exact global preprocessing decision order without writing files."""
    seen = {"ids": set(), "exact_pairs": set(), "normalized_pairs": set()}
    reasons = Counter()
    examples = defaultdict(list)
    accepted = []

    for raw_row in rows:
        row = pp.canonicalize_row(raw_row, cfg)
        reason = rejection_reason(row, cfg, seen)
        if reason:
            reasons[reason] += 1
            if len(examples[reason]) < 3:
                examples[reason].append((row["id"], row["en"].replace("\n", " ")[:120]))
            continue
        accepted.append(row)
        pp.mark_seen(row, cfg, seen)

    return accepted, reasons, examples


def duplicate_summary(rows, key):
    groups = defaultdict(list)
    for row in rows:
        groups[key(row)].append(row)
    duplicate_groups = [group for group in groups.values() if len(group) > 1]
    return {
        "groups": len(duplicate_groups),
        "rows": sum(len(group) for group in duplicate_groups),
        "excess": sum(len(group) - 1 for group in duplicate_groups),
        "largest": max((len(group) for group in duplicate_groups), default=0),
    }


def set_cfg_value(cfg, path, value):
    node = cfg
    parts = path.split(".")
    for part in parts[:-1]:
        node = node.setdefault(part, {})
    node[parts[-1]] = value


def what_if_configs(base_cfg):
    """Threshold-only experiments; none changes the checked-in YAML."""
    cases = {
        "disable_markup_filter": {
            "filters.artifact_filter.reject_mostly_markup": False,
        },
        "line_ratio_0_90": {
            "filters.repetition_filter.max_duplicate_line_ratio": 0.90,
        },
        "persian_signal_0_15": {
            "filters.language_validation.min_fa_arabic_ratio": 0.15,
        },
        "combined_yaml_only": {
            "filters.artifact_filter.reject_mostly_markup": False,
            "filters.repetition_filter.max_duplicate_line_ratio": 0.90,
            "filters.language_validation.min_fa_arabic_ratio": 0.15,
        },
    }
    for name, changes in cases.items():
        cfg = copy.deepcopy(base_cfg)
        for path, value in changes.items():
            set_cfg_value(cfg, path, value)
        yield name, changes, cfg


def print_duplicate_summary(label, rows):
    source = duplicate_summary(rows, lambda row: pp.normalize_for_hash(row["en"]))
    pair = duplicate_summary(
        rows,
        lambda row: (
            pp.normalize_for_hash(row["en"]),
            pp.normalize_for_hash(row["fa"]),
        ),
    )
    print(
        f"{label}: normalized-source excess={source['excess']} "
        f"({source['groups']} groups, largest={source['largest']}); "
        f"normalized-pair excess={pair['excess']} "
        f"({pair['groups']} groups, largest={pair['largest']})"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("raw_csv", nargs="?", default="final_translations.csv")
    parser.add_argument("clean_csv", nargs="?", default="preprocessed_translations.csv")
    parser.add_argument("--config", default="preprocess_translations.yaml")
    parser.add_argument(
        "--what-if",
        action="store_true",
        help="Run conservative YAML-only alternatives (does not edit files).",
    )
    args = parser.parse_args()

    cfg = pp.load_config(args.config)
    raw_rows = read_rows(args.raw_csv)
    clean_rows = read_rows(args.clean_csv)
    raw_ids = {row["id"] for row in raw_rows}
    clean_ids = {row["id"] for row in clean_rows}
    accepted, reasons, examples = audit_raw(raw_rows, cfg)

    print(
        f"Rows: raw={len(raw_rows):,}, cleaned={len(clean_rows):,}, "
        f"dropped={len(raw_ids - clean_ids):,} "
        f"({len(raw_ids - clean_ids) / len(raw_rows):.1%})"
    )
    print(
        f"Global replay: accepted={len(accepted):,}, rejected={len(raw_rows) - len(accepted):,}"
    )
    print("\nRejection reasons:")
    for reason, count in reasons.most_common():
        example_text = "; ".join(f"{row_id}: {text!r}" for row_id, text in examples[reason])
        print(f"  {reason:<32} {count:>5,}  {example_text}")

    print("\nDuplicate exposure:")
    print_duplicate_summary("Raw", raw_rows)
    print_duplicate_summary("Cleaned", clean_rows)

    if args.what_if:
        baseline = len(accepted)
        print("\nYAML-only what-if (global replay; no files changed):")
        for name, changes, candidate_cfg in what_if_configs(cfg):
            candidate_accepted, _, _ = audit_raw(raw_rows, candidate_cfg)
            settings = ", ".join(f"{path}={value!r}" for path, value in changes.items())
            print(
                f"  {name:<24} accepted={len(candidate_accepted):,} "
                f"delta={len(candidate_accepted) - baseline:+,}  {settings}"
            )


if __name__ == "__main__":
    main()
