"""Live translation canary for Russian sources (4 chunks, < $0.01).

Sends a handful of real chunks from the CyberLeninka sample corpus through
the PRODUCTION request path (translate_batch.prepare_protected_batch_line:
same system prompt, same JSON payload shape, same response schema) with the
active account key, then replays the real postprocess pass over the REAL
model outputs — under the current config and under the proposed script-aware
fix — to measure the true post-translation drop rate and translation quality.

Network goes through the configured proxy. Writes only under scripts/out/.

Usage:
    uv run python scripts/russian_translation_canary.py \
        --pdf-dir /home/dev/projects/scraper/data/pdfs/physics
"""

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

import yaml  # noqa: E402

import preprocess_translations as pp  # noqa: E402
import translate_batch  # noqa: E402
from extractors import extract  # noqa: E402
from math_protection import mask  # noqa: E402
from translate_text import split_into_chunks  # noqa: E402
import analyze_russian_probe as probe  # noqa: E402

PROXY = "http://127.0.0.1:10808"


def pick_chunks(pdf_dir, cfg):
    """Deterministic selection: Russian prose, Russian with math, a short
    Russian heading chunk, and an English control chunk."""
    max_chars = int(cfg["max_chars"])
    picks = []
    ru_prose, ru_math, ru_short = None, None, None
    for name in ("000004.pdf", "000005.pdf", "000001.pdf", "000011.pdf"):
        path = os.path.join(pdf_dir, name)
        if not os.path.exists(path):
            continue
        text = extract(path, "plain", {}).text
        for idx, chunk in enumerate(split_into_chunks(text, max_chars)):
            cyr = probe._cyr_ratio(chunk)
            if cyr < 0.5:
                continue
            words = pp.word_count(chunk)
            if ru_math is None and "$" in chunk and words >= 5:
                ru_math = (f"ru_math_{name}:{idx}", chunk)
            elif ru_prose is None and words >= 40:
                ru_prose = (f"ru_prose_{name}:{idx}", chunk)
            elif ru_short is None and 5 <= words <= 15:
                ru_short = (f"ru_short_{name}:{idx}", chunk)
        if ru_prose and ru_math and ru_short:
            break
    en_ctrl = None
    for name in ("000003.pdf", "000018.pdf", "000020.pdf"):
        path = os.path.join(pdf_dir, name)
        if not os.path.exists(path):
            continue
        text = extract(path, "plain", {}).text
        for idx, chunk in enumerate(split_into_chunks(text, max_chars)):
            if probe._cyr_ratio(chunk) < 0.05 and pp.word_count(chunk) >= 40:
                en_ctrl = (f"en_ctrl_{name}:{idx}", chunk)
                break
        if en_ctrl:
            break
    for p in (ru_prose, ru_math, ru_short, en_ctrl):
        if p:
            picks.append(p)
    return picks


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--pdf-dir", required=True)
    ap.add_argument("--key-env", default="OPENAI_API_KEY_2")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    from dotenv import load_dotenv

    load_dotenv(os.path.join(REPO_ROOT, ".env"))
    api_key = os.environ.get(args.key_env)
    if not api_key:
        print(f"missing {args.key_env}", file=sys.stderr)
        return 2
    with open(os.path.join(REPO_ROOT, "config.yaml"), "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    translate_cfg = cfg["translate"]
    llm = translate_cfg["llm"]
    math_enabled = bool((translate_cfg.get("math_protection", {}) or {}).get("enabled", False))
    fail_key = translate_cfg.get("fail_key", "__TRANSLATION_FAILED__")

    import openai

    client = openai.OpenAI(
        api_key=api_key,
        base_url=llm.get("base_url", "https://api.openai.com/v1"),
        http_client=_httpx_client(),
    )
    system_prompt = translate_batch.build_system_prompt(fail_key, math_contract_version=1)

    picks = pick_chunks(args.pdf_dir, translate_cfg)
    if not picks:
        print("no chunks selected", file=sys.stderr)
        return 2

    rows = []
    for cid, chunk in picks:
        prepared = translate_batch.prepare_protected_batch_line(
            cid.split(":")[0], 0, chunk, llm["model"], system_prompt
        )
        body = prepared.line["body"]
        resp = client.chat.completions.create(**body)
        content = resp.choices[0].message.content
        fa = None
        try:
            fa = json.loads(content).get("fa")
        except (json.JSONDecodeError, AttributeError):
            pass
        m_res = mask(chunk)
        span_count = len(m_res.manifest.spans) if m_res.manifest else 0
        fa_ar = pp.char_ratio(probe.ARABIC_RE, fa or "")
        rows.append(
            {
                "id": cid,
                "en": chunk,
                "fa": fa,
                "domain": "Physics",
                "_mode": prepared.protection_mode.value,
                "_span_count": span_count,
                "_fa_arabic_ratio": round(fa_ar, 3),
                "_usage": {
                    "prompt": resp.usage.prompt_tokens,
                    "completion": resp.usage.completion_tokens,
                },
            }
        )
        print(
            f"{cid}: mode={prepared.protection_mode.value} spans={span_count} "
            f"fa_ar={fa_ar:.3f} tokens={resp.usage.prompt_tokens}+{resp.usage.completion_tokens} "
            f"cost_in=${resp.usage.prompt_tokens * 0.00000015:.6f} "
            f"cost_out=${resp.usage.completion_tokens * 0.0000006:.6f}"
        )
        print(f"   en: {chunk[:110]!r}")
        print(f"   fa: {(fa or '<none>')[:110]!r}")
    total_in = sum(r["_usage"]["prompt"] for r in rows)
    total_out = sum(r["_usage"]["completion"] for r in rows)
    # gpt-4o-mini list prices (non-batch; the canary uses chat, not batch)
    print(
        f"TOTAL tokens {total_in}+{total_out} -> "
        f"~${total_in * 0.00000015 + total_out * 0.0000006:.5f}"
    )

    out_dir = os.path.join(REPO_ROOT, "scripts", "out")
    os.makedirs(out_dir, exist_ok=True)
    out_path = args.out or os.path.join(
        out_dir, f"russian_canary_{time.strftime('%Y%m%d_%H%M%S')}.csv"
    )
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["id", "en", "fa", "domain"])
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r[k] for k in ("id", "en", "fa", "domain")})
    print(f"csv: {out_path}")

    # Replay the REAL postprocess pass over the REAL outputs.
    cfg_pp = copy.deepcopy(pp.load_config(os.path.join(REPO_ROOT, "preprocess_translations.yaml")))

    def run_pp(cfg_pp, relaxed):
        original = pp.FILTERS
        if relaxed:
            pp.FILTERS = tuple(
                probe.relaxed_reject_language if f is pp.reject_language else f
                for f in pp.FILTERS
            )
        try:
            with tempfile.TemporaryDirectory(prefix="canary-pp-") as directory:
                cfg_pp = copy.deepcopy(cfg_pp)
                cfg_pp.setdefault("output", {})
                cfg_pp["output"].update(
                    {"directory": directory, "prefix": "cleaned", "report_prefix": "rep"}
                )
                cfg_pp.setdefault("logging", {}).setdefault("progress", {})["enabled"] = False
                _csv, _rep, report = pp.preprocess(out_path, cfg_pp)
            return {
                "accepted": report["summary"]["accepted"],
                "dropped": report["summary"]["rejected"],
                "reasons": {
                    i["reason"]: i["count"] for i in report["rejection_reasons"]
                },
            }
        finally:
            pp.FILTERS = original

    current = run_pp(cfg_pp, relaxed=False)
    fixed = run_pp(cfg_pp, relaxed=True)
    print(f"postprocess CURRENT config : {current}")
    print(f"postprocess SCRIPT-AWARE   : {fixed}")
    return 0


def _httpx_client():
    import httpx

    return httpx.Client(
        proxy=PROXY,
        timeout=httpx.Timeout(120.0, connect=30.0),
    )


if __name__ == "__main__":
    sys.exit(main())
