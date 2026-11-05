#!/usr/bin/env python3
"""Live canary evaluation for OpenAI Codex CLI per-chunk translation.

Translates real chunks using OpenAI Codex CLI (`codex exec`) with GPT-6 Luna
(with effort off/none or low) routed through the local proxy.
Measures:
1. Math protection masking, placeholder retention, and exact byte restoration.
2. Latency, token usage (prompt, completion, reasoning), and throughput.
3. Translation quality & Arabic/Persian character ratio.
4. Downstream postprocess filter pass/drop rates.

Usage:
    uv run python scripts/codex_translation_canary.py
    uv run python scripts/codex_translation_canary.py --effort off
    uv run python scripts/codex_translation_canary.py --effort low --workers 2
"""

from __future__ import annotations

import argparse
import copy
import csv
import json
import os
import sys
import tempfile
import time

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

import yaml
from codex_translator import CodexConfig, CodexTranslator, map_reasoning_effort
from extractors import extract
import math_protection as mp
import preprocess_translations as pp
from translate_batch import build_system_prompt
from translate_text import split_into_chunks

DEFAULT_PDF_DIR = "/home/dev/projects/scraper/data/pdfs/physics"
DEFAULT_PROXY = "http://127.0.0.1:10808"
DEFAULT_MODEL = "gpt-6-luna"

BUILTIN_SAMPLES = [
    (
        "ru_prose_builtin:0",
        "Настоящая работа посвящена исследованию влияния величины дозы предварительного "
        "облучения на спектрально-кинетические параметры уранового зеленого свечения в "
        "диапазоне 2,6...2,1 эВ при 300 К в кристаллах LiF. Актуальность исследований "
        "определяется широким использованием активированных кристаллов фторида лития в "
        "дозиметрии и лазерной физике.",
        "Physics",
    ),
    (
        "ru_math_builtin:1",
        r"Для описания кинетики релаксации используется экспоненциальная зависимость вида "
        r"\(I(t) = I_0 \exp(-t/\tau)\), где \(\tau = 240 \pm 15\) мкс представляет собой "
        r"характерное время затухания люминесценции, а \(I_0\) обозначает начальную "
        r"интенсивность свечения при \(T = 300\) К.",
        "Physics",
    ),
    (
        "ru_short_builtin:2",
        "Методика эксперимента и параметры детекторов",
        "Physics",
    ),
    (
        "en_ctrl_builtin:3",
        "The experimental setup consists of a pulsed nitrogen laser operating at a "
        "wavelength of 337.1 nm and a digital oscilloscope recording luminescence decay "
        "curves with high temporal resolution.",
        "Physics",
    ),
]


def _cyr_ratio(text: str) -> float:
    if not text:
        return 0.0
    cyr = sum(1 for c in text if "\u0400" <= c <= "\u04ff")
    return cyr / len(text)


def pick_chunks_from_pdfs(pdf_dir: str, max_chars: int = 4000) -> list[tuple[str, str, str]]:
    """Select representative chunks: Russian prose, Russian with math, short heading, English control."""
    if not os.path.isdir(pdf_dir):
        return []

    picks = []
    ru_prose, ru_math, ru_short = None, None, None

    for name in ("000004.pdf", "000005.pdf", "000001.pdf", "000007.pdf", "000011.pdf"):
        path = os.path.join(pdf_dir, name)
        if not os.path.exists(path):
            continue
        try:
            text = extract(path, "plain", {}).text
        except Exception:
            continue

        for idx, chunk in enumerate(split_into_chunks(text, max_chars)):
            cyr = _cyr_ratio(chunk)
            if cyr < 0.4:
                continue
            words = pp.word_count(chunk)
            if ru_math is None and ("$" in chunk or r"\(" in chunk or "=" in chunk) and words >= 15:
                ru_math = (f"ru_math_{name}:{idx}", chunk, "Physics")
            elif ru_prose is None and words >= 40:
                ru_prose = (f"ru_prose_{name}:{idx}", chunk, "Physics")
            elif ru_short is None and 4 <= words <= 12:
                ru_short = (f"ru_short_{name}:{idx}", chunk, "Physics")

        if ru_prose and ru_math and ru_short:
            break

    en_ctrl = None
    for name in ("000003.pdf", "000018.pdf", "000020.pdf"):
        path = os.path.join(pdf_dir, name)
        if not os.path.exists(path):
            continue
        try:
            text = extract(path, "plain", {}).text
        except Exception:
            continue

        for idx, chunk in enumerate(split_into_chunks(text, max_chars)):
            if _cyr_ratio(chunk) < 0.05 and pp.word_count(chunk) >= 30:
                en_ctrl = (f"en_ctrl_{name}:{idx}", chunk, "Physics")
                break
        if en_ctrl:
            break

    for p in (ru_prose, ru_math, ru_short, en_ctrl):
        if p:
            picks.append(p)

    return picks


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pdf-dir", default=DEFAULT_PDF_DIR, help="Path to sample PDF directory")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Model name (default: gpt-6-luna)")
    parser.add_argument("--effort", default="low", help="Reasoning effort: 'off', 'none', 'low', 'medium' (default: low)")
    parser.add_argument("--proxy", default=DEFAULT_PROXY, help="HTTP/HTTPS proxy URL")
    parser.add_argument("--workers", type=int, default=2, help="Concurrency for chunk translation (default: 2)")
    parser.add_argument("--timeout", type=float, default=120.0, help="Per-chunk timeout in seconds (default: 120)")
    parser.add_argument("--limit", type=int, default=4, help="Max chunks to evaluate (default: 4)")
    parser.add_argument("--source-lang", default="ru", help="Source language for prompt: 'ru' or 'en' (default: ru)")
    parser.add_argument("--no-math-protection", action="store_true", help="Disable math protection masking")
    parser.add_argument("--out", default=None, help="Output CSV path (defaults to scripts/out/codex_canary_*.csv)")
    args = parser.parse_args()

    print("=" * 70)
    print("OpenAI Codex CLI Translation Canary Run (Per-Chunk)")
    print(f"Model           : {args.model}")
    print(f"Reasoning effort: {args.effort} (mapped to: '{map_reasoning_effort(args.effort)}')")
    print(f"Proxy           : {args.proxy}")
    print(f"Workers         : {args.workers}")
    print(f"Math Protection : {not args.no_math_protection}")
    print(f"Source Language : {args.source_lang}")
    print("=" * 70)

    # 1. Select Chunks
    picks = pick_chunks_from_pdfs(args.pdf_dir)
    if picks:
        print(f"Selected {len(picks)} chunks from real PDFs in {args.pdf_dir}")
    else:
        print("Using built-in representative Russian/English academic sample chunks")
        picks = list(BUILTIN_SAMPLES)

    picks = picks[:args.limit]
    print(f"Running evaluation on {len(picks)} chunks...")

    # 2. Configure Translator
    codex_cfg = CodexConfig(
        model=args.model,
        reasoning_effort=args.effort,
        proxy=args.proxy,
        timeout=args.timeout,
        workers=args.workers,
        max_retries=2,
    )

    sys_prompt = build_system_prompt(
        fail_key="__TRANSLATION_FAILED__",
        math_contract_version=1 if not args.no_math_protection else None,
        source_language=args.source_lang,
    )

    translator = CodexTranslator(
        config=codex_cfg,
        system_prompt=sys_prompt,
        math_protection=not args.no_math_protection,
        contract_version=1,
    )

    items = [(cid, text) for cid, text, _ in picks]
    domain_by_id = {cid: dom for cid, _, dom in picks}

    t_start = time.time()
    results = translator.translate_many(items)
    total_duration = time.time() - t_start

    rows = []
    print("\n--- Translation Results ---")
    for r in results:
        cid = str(r.chunk_id)
        domain = domain_by_id.get(cid, "Physics")
        fa = r.fa_text or ""
        raw_fa = r.raw_fa or ""
        span_count = len(r.manifest.spans) if r.manifest else 0
        fa_ar = pp.char_ratio(pp.ARABIC_RE, fa) if fa else 0.0

        p_tok = r.tokens.get("prompt", 0)
        c_tok = r.tokens.get("completion", 0)
        r_tok = r.tokens.get("reasoning", 0)

        rows.append({
            "id": cid,
            "en": r.source_text,
            "fa": fa,
            "domain": domain,
            "_success": r.success,
            "_error": r.error_reason,
            "_mode": r.protection_mode,
            "_spans": span_count,
            "_fa_ar": round(fa_ar, 3),
            "_duration": r.duration_sec,
            "_p_tok": p_tok,
            "_c_tok": c_tok,
            "_r_tok": r_tok,
        })

        status_str = "SUCCESS" if r.success else f"FAILED ({r.error_reason})"
        print(f"\n[{cid}] Status: {status_str} | Spans: {span_count} | Duration: {r.duration_sec:.1f}s | Tokens: in={p_tok}, out={c_tok}, reasoning={r_tok} | Arabic Ratio: {fa_ar:.3f}")
        print(f"  SRC: {r.source_text[:120]!r}")
        print(f"  RAW: {raw_fa[:120]!r}")
        print(f"  FA : {fa[:120]!r}")

    # 3. Save CSV
    out_dir = os.path.join(REPO_ROOT, "scripts", "out")
    os.makedirs(out_dir, exist_ok=True)
    out_path = args.out or os.path.join(
        out_dir, f"codex_canary_{time.strftime('%Y%m%d_%H%M%S')}.csv"
    )

    with open(out_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["id", "en", "fa", "domain"])
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r[k] for k in ("id", "en", "fa", "domain")})
    print(f"\nCSV written to: {out_path}")

    # 4. Replay Postprocess Validation
    cfg_pp_path = os.path.join(REPO_ROOT, "preprocess_translations.yaml")
    if os.path.exists(cfg_pp_path):
        with open(cfg_pp_path, "r", encoding="utf-8") as f:
            cfg_pp = yaml.safe_load(f)

        def run_pp(cfg, relaxed: bool):
            original = pp.FILTERS
            if relaxed:
                try:
                    import analyze_russian_probe as probe
                    pp.FILTERS = tuple(
                        probe.relaxed_reject_language if f is pp.reject_language else f
                        for f in pp.FILTERS
                    )
                except ImportError:
                    pass
            try:
                with tempfile.TemporaryDirectory(prefix="canary-codex-pp-") as directory:
                    c = copy.deepcopy(cfg)
                    c.setdefault("output", {})
                    c["output"].update({
                        "directory": directory,
                        "prefix": "cleaned",
                        "report_prefix": "rep",
                    })
                    c.setdefault("logging", {}).setdefault("progress", {})["enabled"] = False
                    _csv, _rep, report = pp.preprocess(out_path, c)
                return {
                    "accepted": report["summary"]["accepted"],
                    "rejected": report["summary"]["rejected"],
                    "reasons": {
                        item["reason"]: item["count"]
                        for item in report.get("rejection_reasons", [])
                    },
                }
            finally:
                pp.FILTERS = original

        pp_standard = run_pp(cfg_pp, relaxed=False)
        pp_script_aware = run_pp(cfg_pp, relaxed=True)
        print("\n--- Postprocess Validation ---")
        print(f"Standard Filters     : {pp_standard}")
        print(f"Script-Aware Filters : {pp_script_aware}")

    # 5. Summary Metrics
    total_prompt = sum(r["_p_tok"] for r in rows)
    total_completion = sum(r["_c_tok"] for r in rows)
    total_reasoning = sum(r["_r_tok"] for r in rows)
    successful_count = sum(1 for r in rows if r["_success"])

    print("\n" + "=" * 70)
    print("CANARY SUMMARY")
    print(f"Chunks Tested   : {len(rows)}")
    print(f"Success Count   : {successful_count}/{len(rows)} ({successful_count / len(rows) * 100:.1f}%)")
    print(f"Total Wall Clock: {total_duration:.2f}s (avg {total_duration / len(rows):.2f}s per chunk with {args.workers} worker(s))")
    print(f"Tokens Used     : prompt={total_prompt}, completion={total_completion}, reasoning={total_reasoning}")
    print(f"Output File     : {out_path}")
    print("=" * 70)
    return 0 if successful_count == len(rows) else 1


if __name__ == "__main__":
    sys.exit(main())
