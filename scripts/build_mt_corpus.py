"""Build a trainable MT corpus from a raw ``final_translations.csv``.

Why this exists (measured 2026-12-25, see docs/REVIEW_RESULTS_MT_CORPUS_2026-12-25.md):

1. ``preprocessed_translations.csv`` is written by
   ``translation_postprocess.TranslationPostprocessor`` **one committed batch at a
   time**, so the corpus-level checks inside ``preprocess()`` -- the exact-pair
   dedup set and ``build_repetition_index`` -- only ever see a single cycle.
   Measured on the 2026-12-22 exports, 105 exact duplicate pairs and 6
   furniture-dominated rows survived for that reason alone.
2. The file is append-only and deduplicated by ``id``. A row is filtered once, at
   commit time, and never re-examined, so any later filter or config improvement
   cannot retroactively remove it.
3. The residual-Han gate in ``reject_language`` only fires on a Han run longer
   than ``filters.language_validation.max_target_han_span`` (12). Short
   untranslated Chinese words therefore pass by design: 2,361 zh_papers and 649
   zh_books rows that survive ``preprocessed_translations.csv`` still carry a
   Han run in ``fa``, and the gate rejects 0 of them.

This script rebuilds the served file from the raw export in a single pass, so the
dedup and repetition checks see the whole corpus, and then applies the one rule
the pipeline does not have: any Han run of ``--han-min`` or more characters left
in the Persian target, after removing math spans, URLs and quoted glosses.

The input is never modified. Outputs under ``--out-dir``:

* ``train.csv``   -- trainable rows, ``id,en,fa,domain,source_sha256``
* ``drops.csv``   -- ``id,rule,detail`` for every rejected row
* ``report.json`` -- counts, thresholds, and the provenance hashes

Read-only in spirit: it writes only inside ``--out-dir``.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
from collections import Counter
from datetime import UTC, datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import preprocess_translations as pp

logger = logging.getLogger("build_mt_corpus")

TRAIN_COLUMNS = ["id", "en", "fa", "domain", "source_sha256"]

# Friendly names for the config keys behind the shipped filters. The review of
# 2026-12-25 argued three of them over-drop (C++/HTML blocks, a unit calculation,
# statistical prose), so --skip-filter exists to leave them out without editing
# the shared config.
FILTER_KEYS = {
    "artifacts": "artifact_filter",
    "author_info": "author_info",
    "caption_only": "caption_only",
    "foreign_language": "foreign_language_filter",
    "furniture": "furniture_dominated",
    "language": "language_validation",
    "length": "length_filter",
    "math": "math_policy",
    "pair_consistency": "pair_consistency",
    "publication_metadata": "publication_metadata",
    "references": "reference_filter",
    "repetition": "repetition_filter",
    "required_fields": "required_fields",
    "short_pair": "short_pair",
    "short_text": "short_text_policy",
    "table_only": "table_only",
}
DROP_COLUMNS = ["id", "rule", "detail"]
# Same Han class the shipped gate uses, but any run length we choose.
HAN_CLASS = "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
QUOTED_RE = re.compile(
    r"«[^»]*»"
    r"|“[^”]*”"
    r'|"[^"]*"'
    r"|（[^）]*）"
    r"|\([^)]*\)"
    r"|\[[^\]]*\]",
    re.DOTALL,
)


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_csv(path: str) -> tuple[list[str], list[dict]]:
    with open(path, "r", newline="", encoding="utf-8-sig") as source:
        reader = csv.DictReader(source)
        header = list(reader.fieldnames or [])
        return header, list(reader)


def write_csv(path: str, columns: list[str], rows: list[dict]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def strip_translatable_noise(text: str, keep_quoted: bool) -> str:
    """Remove the spans where Han characters are legitimate, not a leak.

    Math and URLs are removed because a formula label or a URL slug may carry
    Han by contract. Quoted and parenthesised text is removed as well, unless
    ``keep_quoted``: a linguistics paper quoting 「個」 is not a defect, while an
    untranslated word in running prose is.
    """
    text = pp.MATH_SPAN_RE.sub(" ", text or "")
    text = pp._INLINE_URL_RE.sub(" ", text)
    if not keep_quoted:
        text = QUOTED_RE.sub(" ", text)
    return text


def residual_han_run(text: str, min_run: int, keep_quoted: bool) -> str | None:
    """Return the first Han run at or above ``min_run`` characters, if any."""
    cleaned = strip_translatable_noise(text, keep_quoted)
    match = re.search(f"[{HAN_CLASS}]{{{min_run},}}", cleaned)
    return match.group(0) if match else None


def build_corpus(
    final_path: str,
    lang: str,
    out_dir: str,
    config_path: str,
    han_min: int,
    keep_quoted: bool,
    dry_run: bool,
    skip_filters: tuple[str, ...] = (),
) -> dict:
    header, rows = read_csv(final_path)
    for column in ("id", "en", "fa", "domain"):
        if column not in header:
            raise ValueError(
                f"{final_path} is missing column {column!r}; found {header}. "
                "This expects a raw final_translations.csv export."
            )

    cfg = pp.load_config(config_path)
    if lang:
        cfg["source_language"] = lang
    skipped: list[str] = []
    for name in skip_filters:
        key = FILTER_KEYS.get(name, name)
        cfg.setdefault("filters", {}).setdefault(key, {})["enabled"] = False
        skipped.append(key)
    cfg.setdefault("logging", {}).setdefault("progress", {})["enabled"] = False

    report: dict = {
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "instance": os.path.basename(
            os.path.dirname(os.path.abspath(final_path)).rstrip("/")
        ),
        "source_language": pp.source_language_of(cfg),
        "skipped_filters": skipped,
        "config": {"path": config_path, "sha256": sha256_file(config_path)},
        "input": {
            "path": final_path,
            "sha256": sha256_file(final_path),
            "rows": len(rows),
            "columns": header,
        },
        "han_rule": {
            "min_run": han_min,
            "keep_quoted": keep_quoted,
            "applies": han_min > 0
            and pp.source_language_of(cfg) in pp.ZH_SOURCE_ALIASES,
        },
    }

    # 1) The shipped filter set, in one whole-corpus pass. This is the same code
    #    the pipeline runs, but with the dedup set and repetition index covering
    #    every row instead of a single batch.
    with tempfile.TemporaryDirectory(prefix="mt-corpus-") as workdir:
        cfg.setdefault("output", {})
        cfg["output"].update(
            {
                "directory": workdir,
                "prefix": "clean",
                "report_prefix": "preprocess_report",
            }
        )
        accepted_path, _report_path, preprocess_report = pp.preprocess(final_path, cfg)
        accepted_header, accepted = read_csv(accepted_path)

    summary = preprocess_report["summary"]
    # Reasons live beside the summary as a list of {reason, count, pct_of_rejected}.
    reasons = preprocess_report.get("rejection_reasons") or []
    if isinstance(reasons, dict):
        reason_counts = dict(reasons)
    else:
        reason_counts = {
            str(item.get("reason")): int(item.get("count") or 0)
            for item in reasons
            if isinstance(item, dict)
        }
    report["preprocess"] = {
        "accepted": summary["accepted"],
        "rejected": summary["rejected"],
        "rejection_reasons": reason_counts,
        "columns": accepted_header,
    }

    # 2) The rule the pipeline does not have: short Han left in the target.
    source_sha = {row["id"]: row.get("source_sha256", "") for row in rows}
    train_rows: list[dict] = []
    drops: list[dict] = []
    han_drops = Counter()
    quoted_exempt = 0
    for row in accepted:
        row_id = row.get("id") or ""
        if report["han_rule"]["applies"]:
            run = residual_han_run(row.get("fa", ""), han_min, keep_quoted)
            if run:
                han_drops[row_id] = run
                drops.append(
                    {"id": row_id, "rule": "residual_han_short", "detail": run}
                )
                continue
            if not keep_quoted and residual_han_run(row.get("fa", ""), han_min, True):
                quoted_exempt += 1
        train_rows.append(
            {
                "id": row_id,
                "en": row.get("en", ""),
                "fa": row.get("fa", ""),
                "domain": row.get("domain", ""),
                "source_sha256": source_sha.get(row_id, ""),
            }
        )

    report["han_rule"]["dropped"] = len(han_drops)
    report["han_rule"]["quoted_exempt"] = quoted_exempt
    report["han_rule"]["top_runs"] = Counter(han_drops.values()).most_common(10)
    report["output"] = {
        "train_rows": len(train_rows),
        "retained_share": round(len(train_rows) / len(rows), 6) if rows else 0.0,
        "drop_rows": len(drops),
        "domains": dict(Counter(row["domain"] for row in train_rows).most_common()),
    }

    if dry_run:
        report["dry_run"] = True
        return report

    os.makedirs(out_dir, exist_ok=True)
    write_csv(os.path.join(out_dir, "train.csv"), TRAIN_COLUMNS, train_rows)
    write_csv(os.path.join(out_dir, "drops.csv"), DROP_COLUMNS, drops)
    report["output"]["train_path"] = os.path.abspath(os.path.join(out_dir, "train.csv"))
    report["output"]["drops_path"] = os.path.abspath(os.path.join(out_dir, "drops.csv"))
    with open(os.path.join(out_dir, "report.json"), "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
    return report


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Rebuild a trainable corpus from a raw final_translations.csv."
    )
    parser.add_argument("final", help="raw final_translations.csv (never modified)")
    parser.add_argument(
        "--lang",
        default="",
        choices=["", "zh", "fr"],
        help="source language; empty keeps the config value",
    )
    parser.add_argument(
        "--out-dir", required=True, help="directory for train/drops/report"
    )
    parser.add_argument(
        "--config",
        default=os.path.join(ROOT, "preprocess_translations.yaml"),
        help="preprocess config whose filters and thresholds are reused",
    )
    parser.add_argument(
        "--han-min",
        type=int,
        default=2,
        help="drop a row with this many contiguous Han chars in fa (0 disables)",
    )
    parser.add_argument(
        "--keep-quoted",
        action="store_true",
        help="count Han inside quotes and parentheses as a leak too",
    )
    parser.add_argument(
        "--skip-filter",
        action="append",
        default=[],
        metavar="NAME",
        help=f"disable a shipped filter for this build: {', '.join(sorted(FILTER_KEYS))}",
    )
    parser.add_argument("--dry-run", action="store_true", help="report without writing")
    parser.add_argument("--quiet", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.WARNING if args.quiet else logging.INFO,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    )
    report = build_corpus(
        args.final,
        args.lang,
        args.out_dir,
        args.config,
        args.han_min,
        args.keep_quoted,
        args.dry_run,
        tuple(args.skip_filter),
    )
    for line in render_report(report):
        print(line)
    return 0


def render_report(report: dict) -> list[str]:
    source = report["input"]
    pre = report["preprocess"]
    han = report["han_rule"]
    out = report["output"]
    lines = [
        f"{report['instance']} ({report['source_language']}->fa)",
        f"  input        {source['rows']:,} rows  sha256={source['sha256'][:12]}",
        f"  preprocess   accepted={pre['accepted']:,} rejected={pre['rejected']:,}",
    ]
    top = list(pre["rejection_reasons"].items())[:5]
    if top:
        lines.append(
            "               " + ", ".join(f"{name}={count:,}" for name, count in top)
        )
    if han["applies"]:
        lines.append(
            f"  han>={han['min_run']}      dropped={han['dropped']:,} "
            f"(quoted-only exempt={han['quoted_exempt']:,})"
        )
    lines += [
        f"  train        {out['train_rows']:,} rows ({out['retained_share']:.2%} of input)",
        f"  drops        {out['drop_rows']:,}",
    ]
    return lines


if __name__ == "__main__":
    raise SystemExit(main())
