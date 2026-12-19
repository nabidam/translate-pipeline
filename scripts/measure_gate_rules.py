#!/usr/bin/env python3
"""Measure the source gate's own flags: pass rate, char share, judged precision.

Roadmap phase 2 (`docs/ROADMAP_ZH_PAPERS_QUALITY_2026-06-19.md` §4) requires, per
rule, a judged sample drawn from the *gate's* rejects, a precision with a Wilson
interval, and the share of the corpus the rule removes. The detector precision
numbers cannot be reused: the detector and the gate fire on different objects
(a chunk is not a row). This is the harness that answers those three questions
from chunk text the gate actually sees.

Corpora, all read-only:

  --served-csv PATH --served-language zh
      A served pipeline CSV (`en` is the chunk text that was approved). For a
      rule that is new at the gate this is the population the rule will act on;
      for a rule moved earlier it is a re-measurement on canonical text.
  --run-dir DIR --chunk-sizes 2000,4000
      An `ocr_vs_digital_chunks.py` run directory. Rebuilds the ingestion arm
      (`normalize_document_text` then `split_into_chunks`) and the raw arm from
      the cached pages, so a Phase-1-normalized chunk corpus is measured
      without re-extracting anything.
  --csv PATH --csv-language en
      Any `id,en,fa` export, raw (pre-cleaner) or served.

Outputs under `--out-dir`:

  rules.json / rules.md   per-rule flags, first-hit counts and character share,
                          gate pass before/after, per-corpus split
  samples/<rule>.jsonl    the judged sample (fixed seed, round-robin corpora)
  verdicts.jsonl          judge verdicts, resumable, one per line
  precision.json / .md    precision + Wilson 95% interval per rule

Judging:

  --judge                 call an OpenAI-compatible judge (same prompt shape as
                          `measure_detector_precision.py`)
  --verdicts PATH         score verdicts produced elsewhere (a human judging
                          `samples/*.jsonl`, which is what the local Phase 2
                          measurement did when no judge budget was available)

Usage:
    .venv-local/bin/python scripts/measure_gate_rules.py \
        --served-csv zh_papers_clean_translations.csv --served-language zh \
        --run-dir scripts/out/ocr_vs_digital/run_20261220_30docs \
        --chunk-sizes 2000,4000 \
        --out-dir scripts/out/phase2_gate --sample-per-rule 50
"""

from __future__ import annotations

import argparse
import collections
import csv
import glob
import json
import logging
import os
import random
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = Path(__file__).resolve().parent
for _p in (str(PROJECT_ROOT), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import preprocess_translations as pp
import translate_text as tt
from source_gate import source_gate_reason, source_gate_rule_hits

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("gate_rules")

# The six rules Phase 2 adds, in gate order, and the audit issue each answers.
# `reference_list` is deliberately absent: the roadmap makes it measurement-only
# (the gate's own `reference_like` flags are sampled, no new rule is added).
RULES: dict[str, str] = {
    "furniture_dominated": "furniture_dominated",
    "caption_only": "caption_only",
    "short_pair": "short_pair",
    "table_only": "table_only",
    "publication_metadata": "publication_metadata",
    "author_info": "author_info",
}
# Rules the phase measures and explicitly does not add. Measured with the same
# protocol, reported in the same table, and never in the before/after pass rate
# because there is no switch to flip: the rule already runs.
MEASURE_ONLY: dict[str, str] = {
    "reference_like": "reference_list",
}
# Every rule the report covers; `--measure-only` adds the second group.
ACTIVE_RULES: dict[str, str] = dict(RULES)

# Config blocks that switch each rule off, for the before/after pass rate.
RULE_SWITCHES: dict[str, str] = {
    "furniture_dominated": "filters.furniture_dominated.enabled",
    "caption_only": "filters.caption_only.enabled",
    "short_pair": "filters.short_pair.enabled",
    "table_only": "filters.table_only.enabled",
    "publication_metadata": "filters.publication_metadata.enabled",
    "author_info": "filters.author_info.enabled",
}


def set_path(cfg: dict, dotted: str, value) -> None:
    node = cfg
    parts = dotted.split(".")
    for part in parts[:-1]:
        node = node.setdefault(part, {})
    node[parts[-1]] = value


def base_cfg(gate_config: str, language: str) -> dict:
    cfg = pp.load_config(gate_config)
    # The worker injects the pipeline's source language; without it the gate
    # applies the English Latin floor and rejects a Chinese corpus wholesale.
    cfg["source_language"] = language
    return cfg


def without_phase2(cfg: dict) -> dict:
    clone = json.loads(json.dumps(cfg))
    for dotted in RULE_SWITCHES.values():
        set_path(clone, dotted, False)
    return clone


# ------------------------------------------------------------------- corpora


def load_served_csv(path: str, language: str):
    with open(path, newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            text = row.get("en") or ""
            if text.strip():
                yield {
                    "corpus": Path(path).name,
                    "language": language,
                    "doc": str(row.get("id") or "").partition(":")[0],
                    "row": str(row.get("id") or ""),
                    "text": text,
                }


def load_csv(path: str, language: str):
    """An `id,en,fa` export: the pre-cleaner corpus has rows the gate rejects."""
    yield from load_served_csv(path, language)


def load_run_dir(path: str, sizes: list[int], cfg: dict):
    pattern = os.path.join(path, "*.digital.pages.json")
    for page_file in sorted(glob.glob(pattern)):
        payload = json.load(open(page_file, encoding="utf-8"))
        doc = os.path.basename(page_file).replace(".digital.pages.json", "")
        raw = "\n\n".join(payload.get("pages") or [])
        normalized = pp.normalize_document_text(raw, cfg).text
        for arm, text in (("raw", raw), ("norm", normalized)):
            for size in sizes:
                for index, chunk in enumerate(tt.split_into_chunks(text, size, "zh")):
                    if not chunk.strip():
                        continue
                    yield {
                        "corpus": f"run/{arm}/{size}",
                        "language": "zh",
                        "doc": doc,
                        "row": f"{doc}:{size}:{index}",
                        "text": chunk,
                    }


def load_chunks_jsonl(path: str, cfg: dict):
    """The experiment's cleaned chunks: the arm acceptance is stated against.

    `ocr_vs_digital_chunks.py` writes one record per cleaned chunk with its
    arm; loading it directly measures the chunks ingestion would have produced
    after Phase 1, not a re-derivation of them.
    """
    with open(path, "r", encoding="utf-8") as handle:
        for index, line in enumerate(handle):
            line = line.strip()
            if not line:
                continue
            record = json.loads(line)
            text = record.get("text") or ""
            if not text.strip():
                continue
            arm = record.get("arm") or "clean"
            yield {
                "corpus": f"chunks/{arm}",
                "language": "zh",
                "doc": str(record.get("doc") or ""),
                "row": f"{record.get('doc') or ''}:{index}",
                "text": text,
            }


def dedupe(items, seen: set[str]):
    for item in items:
        key = pp.stable_hash(item["text"])
        if key in seen:
            continue
        seen.add(key)
        item["key"] = key
        yield item


# ------------------------------------------------------------------ measurement


def measure(items, cfgs: dict, before_cfgs: dict) -> tuple[dict, list[dict]]:
    stats: dict[str, dict] = {
        rule: {
            "any_hits": 0,
            "first_hits": 0,
            "first_chars": 0,
            "any_chars": 0,
            "corpora": collections.Counter(),
        }
        for rule in ACTIVE_RULES
    }
    totals = {
        "chunks": 0,
        "chars": 0,
        "passed": 0,
        "before_passed": 0,
        "rejected": 0,
        "before_chars": 0,
    }
    outcomes: list[dict] = []
    for item in items:
        text = item["text"]
        cfg = cfgs[item["language"]]
        before_cfg = before_cfgs[item["language"]]
        totals["chunks"] += 1
        totals["chars"] += len(text)
        before = source_gate_reason(text, before_cfg, math_protection_enabled=True)
        hits = source_gate_rule_hits(text, cfg, math_protection_enabled=True)
        outcomes.append(
            {
                "corpus": item["corpus"],
                "language": item["language"],
                "text": text,
                "before_pass": not before,
                "after_pass": not hits,
            }
        )
        if not before:
            totals["before_passed"] += 1
            totals["before_chars"] += len(text)
        if not hits:
            totals["passed"] += 1
            continue
        totals["rejected"] += 1
        for rule in hits:
            if rule not in stats:
                continue
            stats[rule]["any_hits"] += 1
            stats[rule]["any_chars"] += len(text)
            stats[rule]["corpora"][item["corpus"]] += 1
        first = hits[0]
        if first in stats:
            stats[first]["first_hits"] += 1
            stats[first]["first_chars"] += len(text)
    return {"totals": totals, "rules": stats}, outcomes


def exposure(outcomes, cfg: dict) -> dict:
    """Char-weighted issue exposure over the chunks the gate keeps, before/after.

    This is the roadmap's second acceptance number. The audit's own aggregation
    lives in `audit_ocr_vs_digital_issues`; the sum is over the source-side
    issues it defines, so the figures are comparable with the canary report.
    """
    import audit_ocr_vs_digital_issues as ocr

    groups: dict[str, dict[str, list[str]]] = collections.defaultdict(
        lambda: {"before": [], "after": []}
    )
    for outcome in outcomes:
        if outcome["language"] != "zh":
            continue
        bucket = groups[outcome["corpus"]]
        if outcome["before_pass"]:
            bucket["before"].append(outcome["text"])
        if outcome["after_pass"]:
            bucket["after"].append(outcome["text"])
    report: dict[str, dict] = {}
    for corpus, arms in sorted(groups.items()):
        entry: dict[str, dict] = {}
        for arm, chunks in arms.items():
            if not chunks:
                continue
            stats = ocr.audit_chunks(corpus, chunks, cfg)
            total = max(stats["chars"], 1)
            entry[arm] = {
                "rows": stats["rows"],
                "chars": stats["chars"],
                "sum": round(
                    sum(stats["char_counts"][i] for i in ocr.SOURCE_ISSUES) / total, 3
                ),
                "issues": {
                    issue: round(stats["char_counts"][issue] / total, 3)
                    for issue in ocr.SOURCE_ISSUES
                    if stats["char_counts"][issue]
                },
            }
        report[corpus] = entry
    return report


def snapshot(cfg: dict, language: str) -> dict:
    """The gate config actually holding still for a moment, for attribution."""
    return {
        "source_language": language,
        "rules": {
            rule: bool(pp.is_enabled(cfg, RULE_SWITCHES[rule])) for rule in RULES
        },
        "measure_only": sorted(MEASURE_ONLY),
    }


# --------------------------------------------------------------------- sampling


def sample(items: list[dict], per_rule: int, seed: int) -> list[dict]:
    """Fixed-seed sample of each rule's flags, round-robin across corpora."""
    rng = random.Random(seed)
    buckets: dict[str, dict[str, list[dict]]] = {
        rule: collections.defaultdict(list) for rule in ACTIVE_RULES
    }
    for item in items:
        for rule in item["hits"]:
            if rule in buckets:
                buckets[rule][item["corpus"]].append(item)
    cases: list[dict] = []
    for rule, by_corpus in buckets.items():
        for bucket in by_corpus.values():
            bucket.sort(key=lambda case: case["key"])
            rng.shuffle(bucket)
        picked: list[dict] = []
        keys = sorted(by_corpus)
        while len(picked) < per_rule and any(by_corpus[k] for k in keys):
            for key in keys:
                if by_corpus[key] and len(picked) < per_rule:
                    case = by_corpus[key].pop()
                    picked.append(
                        {
                            "key": f"{rule}:{case['key'][:12]}",
                            "rule": rule,
                            "corpus": case["corpus"],
                            "doc": case["doc"],
                            "row": case["row"],
                            "chars": len(case["text"]),
                            "text": case["text"],
                        }
                    )
        logger.info(
            "%s: %d sampled from %d flags",
            rule,
            len(picked),
            sum(len(b) for b in by_corpus.values()) + len(picked),
        )
        cases.extend(picked)
    return cases


def judge_question(rule: str) -> str:
    import measure_detector_precision as mdp

    issue = ACTIVE_RULES[rule]
    return mdp.ISSUE_QUESTIONS.get(issue, "Is the claim true?")


def judge_user_content(rule: str, text: str) -> str:
    limit = 4000
    body = text if len(text) <= limit else text[: limit // 2] + "\n…\n" + text[-limit // 2 :]
    return "\n".join(
        [
            f"CLAIM: this chunk should be dropped from a Chinese-to-Persian "
            f"translation corpus because it is `{rule}`.",
            "",
            "QUESTION: " + judge_question(rule),
            "",
            "CHUNK SOURCE TEXT (the whole chunk; no translation exists yet):",
            body,
        ]
    )


def run_judge(cases: list[dict], verdicts_path: Path, args) -> None:
    import audit_translation_quality as audit
    import measure_detector_precision as mdp

    existing = load_verdicts(verdicts_path)
    pending = [case for case in cases if case["key"] not in existing]
    if not pending:
        logger.info("no pending samples to judge")
        return
    llm_cfg = audit.load_llm_config(args.llm_config, args.llm_section)
    llm_cfg["model"] = args.model or llm_cfg.get("model")
    if args.base_url:
        llm_cfg["base_url"] = args.base_url
    client = audit._make_client_for_env(
        llm_cfg, llm_cfg.get("api_key_env", "OPENAI_API_KEY_1")
    )
    model = str(llm_cfg.get("model", "judge"))
    retries = int(llm_cfg.get("max_retries", 3))
    with verdicts_path.open("a", encoding="utf-8") as sink:
        for index, case in enumerate(pending, 1):
            kwargs = {
                "model": model,
                "temperature": 0,
                "messages": [
                    {"role": "system", "content": mdp.SYSTEM_PROMPT},
                    {"role": "user", "content": judge_user_content(case["rule"], case["text"])},
                ],
                "response_format": mdp.RESPONSE_FORMAT,
                "max_tokens": args.judge_max_tokens,
            }
            if args.thinking == "off":
                kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False}}
            record = {"key": case["key"], "rule": case["rule"], "model": model}
            try:
                result = audit.with_api_retry(
                    lambda: client.chat.completions.create(**kwargs),
                    f"gate precision {case['key']}",
                    max_retries=retries,
                )
                data = json.loads(result.choices[0].message.content or "{}")
                label = str(data.get("label", "")).strip().lower()
                if label not in {"true", "false"}:
                    raise ValueError(f"bad label: {label!r}")
                record["label"] = label
                record["reason"] = str(data.get("reason", ""))[:300]
            except Exception as exc:  # noqa: BLE001 - one sample must not stop the run
                record["error"] = str(exc)[:300]
            sink.write(json.dumps(record, ensure_ascii=False) + "\n")
            sink.flush()
            if index % 25 == 0 or index == len(pending):
                logger.info("judged %d/%d", index, len(pending))


def load_verdicts(path: Path) -> dict[str, dict]:
    verdicts: dict[str, dict] = {}
    if not path.is_file():
        return verdicts
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if item.get("error") or not item.get("label"):
                continue
            verdicts[item["key"]] = item
    return verdicts


def precision_table(cases: list[dict], verdicts: dict[str, dict]) -> dict:
    import measure_detector_precision as mdp

    by_rule: dict[str, dict] = {}
    for rule in ACTIVE_RULES:
        rule_cases = [case for case in cases if case["rule"] == rule]
        labelled = [verdicts[case["key"]] for case in rule_cases if case["key"] in verdicts]
        confirmed = sum(1 for item in labelled if item["label"] == "true")
        low, high = mdp.wilson_interval(confirmed, len(labelled))
        by_rule[rule] = {
            "sampled": len(labelled),
            "confirmed": confirmed,
            "precision": round(confirmed / len(labelled), 3) if labelled else None,
            "precision_ci95": [round(low, 3), round(high, 3)],
            "ships": (
                None
                if rule in MEASURE_ONLY
                else bool(labelled and confirmed / len(labelled) >= 0.90 and low >= 0.80)
            ),
            "false_positives": [
                {
                    "key": item["key"],
                    "reason": item.get("reason", ""),
                    "text": next(
                        (case["text"][:600] for case in rule_cases if case["key"] == item["key"]),
                        "",
                    ),
                }
                for item in labelled
                if item["label"] == "false"
            ][:10],
        }
    return by_rule


# ---------------------------------------------------------------------- output


def render_md(report: dict, precision: dict | None) -> str:
    totals = report["totals"]
    chunks = max(totals["chunks"], 1)
    chars = max(totals["chars"], 1)
    lines = [
        "# Gate rule measurement",
        "",
        f"Corpora: {', '.join(report['corpora'])}.",
        "",
        "| Rule | any-hit chunks | first-hit chunks | chars removed (first hit) | char share |",
        "|---|---:|---:|---:|---:|",
    ]
    for rule, stats in report["rules"].items():
        lines.append(
            f"| `{rule}` | {stats['any_hits']} | {stats['first_hits']} | "
            f"{stats['first_chars']:,} | {100 * stats['first_chars'] / chars:.3f}% |"
        )
    lines += [
        "",
        f"Chunks: {totals['chunks']:,} ({totals['chars']:,} chars). "
        f"Gate pass before: {totals['before_passed'] / chunks:.3f}; "
        f"after: {totals['passed'] / chunks:.3f}.",
        "",
    ]
    if report.get("exposure"):
        lines += [
            "## Exposure on the chunks the gate keeps",
            "",
            "Char-weighted source-issue exposure (`audit_ocr_vs_digital_issues` "
            "detectors, sum over its source-side issues).",
            "",
            "| Corpus | rows before | rows after | chars before | chars after "
            "| exposure before | exposure after |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
        for corpus, arms in report["exposure"].items():
            before = arms.get("before") or {}
            after = arms.get("after") or {}
            lines.append(
                f"| `{corpus}` | {before.get('rows', 0)} | {after.get('rows', 0)} | "
                f"{before.get('chars', 0):,} | {after.get('chars', 0):,} | "
                f"{before.get('sum', 0):.3f} | **{after.get('sum', 0):.3f}** |"
            )
        lines.append("")
    if precision:
        lines += [
            "| Rule | sampled | confirmed | precision | Wilson 95% | ships |",
            "|---|---:|---:|---:|---|---|",
        ]
        for rule, stats in precision.items():
            if not stats["sampled"]:
                lines.append(f"| `{rule}` | 0 | 0 | n/a | n/a | no sample |")
                continue
            lines.append(
                f"| `{rule}` | {stats['sampled']} | {stats['confirmed']} | "
                f"{stats['precision']:.3f} | "
                f"{stats['precision_ci95'][0]:.3f}-{stats['precision_ci95'][1]:.3f} | "
                f"{'measure only' if stats['ships'] is None else ('yes' if stats['ships'] else '**no**')} |"
            )
        lines.append("")
        for rule, stats in precision.items():
            if not stats["false_positives"]:
                continue
            lines += [f"## `{rule}` false positives", ""]
            for example in stats["false_positives"]:
                lines.append(f"- `{example['key']}`: {example['reason']}")
                lines.append("")
                lines.append("  ```")
                lines.append("  " + example["text"].replace("\n", "\n  ")[:600])
                lines.append("  ```")
            lines.append("")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--gate-config", default="preprocess_translations.yaml")
    parser.add_argument("--served-csv", action="append", default=[])
    parser.add_argument("--served-language", default="zh")
    parser.add_argument("--csv", action="append", default=[])
    parser.add_argument("--csv-language", default="en")
    parser.add_argument("--run-dir", default=None)
    parser.add_argument(
        "--chunks",
        default=None,
        help="a chunks.jsonl from ocr_vs_digital_chunks.py (the cleaned arm)",
    )
    parser.add_argument("--chunk-sizes", default="2000,4000")
    parser.add_argument("--out-dir", default="scripts/out/phase2_gate")
    parser.add_argument("--sample-per-rule", type=int, default=50)
    parser.add_argument("--seed", type=int, default=20261220)
    parser.add_argument("--verdicts", default=None, help="score verdicts produced elsewhere")
    parser.add_argument(
        "--measure-only",
        default="",
        help=(
            "comma-separated rules to measure without shipping "
            f"(available: {', '.join(MEASURE_ONLY) or 'none'})"
        ),
    )
    parser.add_argument("--judge", action="store_true", help="judge the sample with an LLM")
    parser.add_argument("--llm-config", default="config.yaml")
    parser.add_argument("--llm-section", default="local_deepseek")
    parser.add_argument("--model", default=None)
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--judge-max-tokens", type=int, default=1024)
    parser.add_argument("--thinking", choices=["auto", "off"], default="off")
    return parser


def main(argv: list[str] | None = None) -> int:
    global ACTIVE_RULES
    args = build_parser().parse_args(argv)
    ACTIVE_RULES = dict(RULES)
    for name in filter(None, (part.strip() for part in args.measure_only.split(","))):
        if name not in MEASURE_ONLY:
            raise SystemExit(f"unknown measure-only rule: {name}")
        ACTIVE_RULES[name] = MEASURE_ONLY[name]
    if not (args.served_csv or args.csv or args.run_dir or args.chunks):
        raise SystemExit(
            "give at least one corpus: --served-csv, --csv, --run-dir or --chunks"
        )

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    corpora: list[str] = []
    items: list[dict] = []
    run_cfg = base_cfg(args.gate_config, "zh")
    if args.run_dir:
        sizes = [int(part) for part in args.chunk_sizes.split(",") if part.strip()]
        items.extend(load_run_dir(args.run_dir, sizes, run_cfg))
        corpora.append(f"run-dir ({Path(args.run_dir).name}; raw+norm at {args.chunk_sizes})")
    if args.chunks:
        items.extend(load_chunks_jsonl(args.chunks, run_cfg))
        corpora.append(f"chunks.jsonl ({Path(args.chunks).name})")
    for path in args.served_csv:
        items.extend(load_served_csv(path, args.served_language))
        corpora.append(f"{Path(path).name} ({args.served_language})")
    for path in args.csv:
        items.extend(load_csv(path, args.csv_language))
        corpora.append(f"{Path(path).name} ({args.csv_language})")

    items = list(dedupe(items, set()))
    logger.info("%d unique chunks from %d corpora", len(items), len(corpora))

    languages = sorted({item["language"] for item in items})
    cfgs = {lang: base_cfg(args.gate_config, lang) for lang in languages}
    before_cfgs = {lang: without_phase2(cfg) for lang, cfg in cfgs.items()}
    report, outcomes = measure(items, cfgs, before_cfgs)
    exposures = exposure(outcomes, cfgs.get("zh") or next(iter(cfgs.values())))
    report["corpora"] = corpora
    report["exposure"] = exposures
    report["gate_config"] = args.gate_config
    report["rules_enabled"] = snapshot(cfgs[languages[0]], languages[0])["rules"]
    (out_dir / "rules.json").write_text(
        json.dumps(
            {
                **report,
                "rules": {
                    rule: {**stats, "corpora": dict(stats["corpora"])}
                    for rule, stats in report["rules"].items()
                },
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    # The judged sample needs each chunk's full rule list, not just the verdict.
    for item in items:
        item["hits"] = source_gate_rule_hits(
            item["text"], cfgs[item["language"]], math_protection_enabled=True
        )
    cases = sample(items, args.sample_per_rule, args.seed)
    samples_dir = out_dir / "samples"
    samples_dir.mkdir(parents=True, exist_ok=True)
    for rule in ACTIVE_RULES:
        with (samples_dir / f"{rule}.jsonl").open("w", encoding="utf-8") as handle:
            for case in cases:
                if case["rule"] != rule:
                    continue
                handle.write(json.dumps(case, ensure_ascii=False) + "\n")
    (out_dir / "samples.json").write_text(
        json.dumps(
            [{k: v for k, v in case.items() if k != "text"} for case in cases],
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    verdicts_path = Path(args.verdicts) if args.verdicts else out_dir / "verdicts.jsonl"
    if args.judge:
        run_judge(cases, out_dir / "verdicts.jsonl", args)
    verdicts = load_verdicts(verdicts_path)
    precision = precision_table(cases, verdicts) if verdicts else None
    if precision:
        (out_dir / "precision.json").write_text(
            json.dumps(precision, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    (out_dir / "rules.md").write_text(render_md(report, precision), encoding="utf-8")
    print(out_dir / "rules.md")
    if precision:
        print(out_dir / "precision.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
