"""Live end-to-end canary evaluation on 5 representative Russian physics PDFs.

Evaluates every stage of the pipeline:
1. Extraction & de-hyphenation
2. Russian sentence boundary disambiguation (SBD) & chunking
3. Pre-translation source gating (junk rejection vs prose retention)
4. Real translation via OpenAI API (gpt-4o-mini with math protection)
5. Post-translation preprocessing & drop rate (credit trap verification)
6. Translation quality audit via local Gemma 4 reviewer

Usage:
    uv run python scripts/run_russian_5pdf_canary.py
"""

import concurrent.futures
import copy
import csv
import json
import logging
import os
import re
import sys
import time
from collections import Counter

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

from dotenv import load_dotenv
import httpx
import openai
import yaml

import extractors
import math_protection as mp
import preprocess_translations as pp
from source_gate import source_gate_reason
import translate_batch
from translate_text import split_into_chunks

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("canary_5pdf")

PDF_DIR = "/home/dev/projects/scraper/data/pdfs/physics"
SELECTED_PDFS = [
    "000004.pdf",  # Uranium luminescence in LiF crystals: kinetics, formulas, units
    "000005.pdf",  # Radiation defects, solid state physics, equations
    "000007.pdf",  # Condensed matter physics, standard paper structure
    "000006.pdf",  # Experimental plots, axis tick noise, resonance curves
    "000002.pdf",  # Marine acoustics, author email blocks, GOST bibliographies
]

PROXY = "http://127.0.0.1:10808"
GEMMA4_URL = "http://127.0.0.1:40002/v1"


def get_openai_client(api_key: str) -> openai.OpenAI:
    return openai.OpenAI(
        api_key=api_key,
        base_url="https://api.openai.com/v1",
        http_client=httpx.Client(proxy=PROXY, timeout=httpx.Timeout(120.0, connect=30.0)),
    )


def get_gemma4_client() -> openai.OpenAI:
    return openai.OpenAI(base_url=GEMMA4_URL, api_key="none", timeout=60.0)


def review_translation_with_gemma(client: openai.OpenAI, source_ru: str, target_fa: str) -> dict:
    """Use local Gemma 4 to evaluate translation quality, fluency, and scientific terminology."""
    prompt = (
        "You are an expert academic translation evaluator specializing in Russian to Persian scientific translation.\n"
        "Evaluate the following translation pair on three criteria:\n"
        "1. Accuracy (1-5): Does the Persian accurately convey the scientific meaning of the Russian source?\n"
        "2. Fluency (1-5): Is the Persian natural, grammatically correct, and appropriate for an academic journal?\n"
        "3. Terminology (1-5): Are physics/mathematical terms correctly translated?\n\n"
        "Source (Russian):\n" + source_ru[:800] + "\n\n"
        "Translation (Persian):\n" + target_fa[:800] + "\n\n"
        "Respond strictly with a JSON object in this format:\n"
        '{"accuracy": <int 1-5>, "fluency": <int 1-5>, "terminology": <int 1-5>, "summary": "<1-2 sentence assessment>"}'
    )
    try:
        resp = client.chat.completions.create(
            model="gemma4",
            messages=[{"role": "user", "content": prompt}],
            temperature=0.1,
            max_tokens=250,
            response_format={"type": "json_object"},
        )
        return json.loads(resp.choices[0].message.content)
    except Exception as exc:
        return {"error": str(exc)}


def main():
    load_dotenv(os.path.join(REPO_ROOT, ".env"))
    api_key = os.environ.get("OPENAI_API_KEY_1")
    if not api_key:
        logger.error("OPENAI_API_KEY_1 missing from environment!")
        sys.exit(1)

    with open(os.path.join(REPO_ROOT, "config.yaml"), "r", encoding="utf-8") as f:
        main_cfg = yaml.safe_load(f)
    pp_cfg = pp.load_config(os.path.join(REPO_ROOT, "preprocess_translations.yaml"))

    translate_cfg = main_cfg["translate"]
    max_chars = int(translate_cfg.get("max_chars", 4000))
    model = translate_cfg["llm"]["model"]
    source_lang = translate_cfg.get("source_language", "Russian")
    target_lang = translate_cfg.get("target_language", "Persian")

    logger.info("Initializing OpenAI client via proxy %s...", PROXY)
    openai_client = get_openai_client(api_key)
    logger.info("Initializing Gemma 4 client at %s...", GEMMA4_URL)
    gemma_client = get_gemma4_client()

    system_prompt = translate_batch.build_system_prompt(
        fail_key="__TRANSLATION_FAILED__",
        math_contract_version=1,
        source_language=source_lang,
    )

    stage1_extraction = {}
    stage2_chunking = {}
    stage3_gating = {
        "approved": [],
        "rejected": [],
        "reasons": Counter(),
    }

    logger.info("==================================================================")
    logger.info("STAGE 1 & 2: EXTRACTION, DE-HYPHENATION, SBD & CHUNKING")
    logger.info("==================================================================")

    total_raw_chunks = 0
    for pdf_name in SELECTED_PDFS:
        pdf_path = os.path.join(PDF_DIR, pdf_name)
        if not os.path.exists(pdf_path):
            logger.error("PDF not found: %s", pdf_path)
            continue

        res = extractors.extract(pdf_path, "plain", {})
        norm_text = pp.normalize_text(res.text, pp_cfg)
        chunks = split_into_chunks(norm_text, max_chars)
        total_raw_chunks += len(chunks)

        stage1_extraction[pdf_name] = {
            "page_count": res.page_count,
            "raw_chars": len(res.text),
            "norm_chars": len(norm_text),
            "cyrillic_ratio": round(pp.char_ratio(pp.CYRILLIC_RE, norm_text), 3),
        }

        # Check Russian SBD abbreviation preservation
        abbr_checks = {
            "т.е.": "т.е." in norm_text,
            "и т.д.": "и т.д." in norm_text,
            "рис.": "рис." in norm_text,
            "табл.": "табл." in norm_text,
        }

        stage2_chunking[pdf_name] = {
            "chunks_count": len(chunks),
            "chunk_lens": [len(c) for c in chunks],
            "abbreviations_found": {k: v for k, v in abbr_checks.items() if v},
        }

        logger.info(
            "[%s] Pages: %d | Chars: %d | Cyrillic ratio: %.1f%% | Chunks: %d",
            pdf_name,
            res.page_count,
            len(norm_text),
            stage1_extraction[pdf_name]["cyrillic_ratio"] * 100,
            len(chunks),
        )

        for idx, chunk in enumerate(chunks):
            cid = f"{pdf_name}:{idx}"
            reason = source_gate_reason(chunk, pp_cfg, math_protection_enabled=True)
            if reason is None:
                stage3_gating["approved"].append((cid, chunk, pdf_name))
            else:
                stage3_gating["rejected"].append((cid, reason, chunk, pdf_name))
                stage3_gating["reasons"][reason] += 1

    approved_count = len(stage3_gating["approved"])
    rejected_count = len(stage3_gating["rejected"])
    pre_filter_rate = (rejected_count / total_raw_chunks * 100) if total_raw_chunks else 0

    logger.info("==================================================================")
    logger.info("STAGE 3: PRE-TRANSLATION SOURCE GATE AUDIT")
    logger.info("==================================================================")
    logger.info("Total raw chunks across 5 PDFs: %d", total_raw_chunks)
    logger.info("Approved chunks for translation : %d (%.1f%%)", approved_count, 100 - pre_filter_rate)
    logger.info("Rejected junk chunks (filtered) : %d (%.1f%%)", rejected_count, pre_filter_rate)
    logger.info("Rejection breakdown: %s", dict(stage3_gating["reasons"]))

    # Print samples of rejected chunks to verify no useful text was lost
    logger.info("Inspecting sample rejected chunks:")
    for cid, reason, chunk, pdf in stage3_gating["rejected"][:6]:
        preview = " ".join(chunk.split()[:15])
        logger.info("  - [%s] %s -> %r", cid, reason, preview)

    logger.info("==================================================================")
    logger.info("STAGE 4: TRANSLATION EXECUTION (OPENAI API gpt-4o-mini)")
    logger.info("==================================================================")
    logger.info("Translating %d approved chunks with concurrency...", approved_count)

    translated_rows = []
    total_prompt_tokens = 0
    total_completion_tokens = 0
    t0 = time.time()

    def translate_single(item):
        cid, chunk, pdf_name = item
        prepared = translate_batch.prepare_protected_batch_line(
            cid.split(":")[0], 0, chunk, model, system_prompt
        )
        body = prepared.line["body"]
        start_req = time.time()
        resp = openai_client.chat.completions.create(**body)
        latency = time.time() - start_req
        content = resp.choices[0].message.content
        fa_text = None
        try:
            data = json.loads(content)
            fa_text = data.get("fa")
        except Exception:
            pass

        # Validate & restore math protection if masked
        math_restored = False
        if fa_text and prepared.protection_mode == mp.ProtectionMode.PROTECTED and prepared.manifest_json:
            try:
                manifest_data = json.loads(prepared.manifest_json)
                spans = tuple(
                    mp.SpanRecord(
                        ordinal=s["ordinal"],
                        placeholder=s["placeholder"],
                        raw=s["raw"],
                        start=s["start"],
                        end=s["end"],
                        confidence=mp.SpanConfidence(s["confidence"]),
                    )
                    for s in manifest_data["spans"]
                )
                manifest = mp.ManifestV1(
                    version=manifest_data["version"],
                    strategy=manifest_data["strategy"],
                    source_sha256=manifest_data["source_sha256"],
                    masked_sha256=manifest_data["masked_sha256"],
                    namespace=manifest_data["namespace"],
                    parse_status=mp.ParseStatus(manifest_data["parse_status"]),
                    spans=spans,
                )
                val = mp.validate_protected(fa_text, manifest)
                if val.accepted:
                    fa_text = mp.restore(fa_text, manifest)
                    math_restored = True
                else:
                    logger.warning("[%s] Math validation issue: %s", cid, val.reason)
            except Exception as e:
                logger.warning("[%s] Math restore failed: %s", cid, e)

        usage = resp.usage
        return {
            "id": cid,
            "en": chunk,
            "fa": fa_text,
            "domain": "Physics",
            "pdf": pdf_name,
            "mode": prepared.protection_mode.value,
            "math_restored": math_restored,
            "prompt_tokens": usage.prompt_tokens,
            "completion_tokens": usage.completion_tokens,
            "latency": latency,
        }

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        futures = [executor.submit(translate_single, item) for item in stage3_gating["approved"]]
        for f in concurrent.futures.as_completed(futures):
            res = f.result()
            translated_rows.append(res)
            total_prompt_tokens += res["prompt_tokens"]
            total_completion_tokens += res["completion_tokens"]
            logger.info(
                "  Translated [%s] (%s): %d+%d tokens (%.2fs) | FA: %s...",
                res["id"],
                res["mode"],
                res["prompt_tokens"],
                res["completion_tokens"],
                res["latency"],
                (res["fa"] or "")[:40].strip(),
            )

    elapsed_translation = time.time() - t0
    # gpt-4o-mini non-batch list prices: $0.15 / 1M prompt, $0.60 / 1M completion
    input_cost = (total_prompt_tokens / 1_000_000) * 0.15
    output_cost = (total_completion_tokens / 1_000_000) * 0.60
    total_cost = input_cost + output_cost

    logger.info("Translation finished in %.2fs", elapsed_translation)
    logger.info(
        "Total tokens: %d in + %d out = %d tokens | Est cost: $%.5f",
        total_prompt_tokens,
        total_completion_tokens,
        total_prompt_tokens + total_completion_tokens,
        total_cost,
    )

    # Save translation CSV for postprocess input
    out_dir = os.path.join(REPO_ROOT, "scripts", "out")
    os.makedirs(out_dir, exist_ok=True)
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    csv_raw_path = os.path.join(out_dir, f"canary_5pdf_raw_{timestamp}.csv")

    with open(csv_raw_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["id", "en", "fa", "domain"])
        writer.writeheader()
        for r in translated_rows:
            writer.writerow({k: r[k] for k in ("id", "en", "fa", "domain")})

    logger.info("==================================================================")
    logger.info("STAGE 5: POST-TRANSLATION PREPROCESSING & DROP AUDIT")
    logger.info("==================================================================")

    cfg_pp = copy.deepcopy(pp_cfg)
    cfg_pp.setdefault("output", {})
    cfg_pp["output"].update(
        {
            "directory": out_dir,
            "prefix": f"canary_5pdf_cleaned_{timestamp}",
            "report_prefix": f"canary_5pdf_report_{timestamp}",
        }
    )
    cfg_pp.setdefault("logging", {}).setdefault("progress", {})["enabled"] = False

    cleaned_csv_path, rep_path, pp_report = pp.preprocess(csv_raw_path, cfg_pp)

    accepted_after_pp = pp_report["summary"]["accepted"]
    rejected_after_pp = pp_report["summary"]["rejected"]
    post_drop_rate = (rejected_after_pp / approved_count * 100) if approved_count else 0.0

    logger.info("Postprocess Input Rows : %d", approved_count)
    logger.info("Postprocess Accepted   : %d (%.1f%%)", accepted_after_pp, 100 - post_drop_rate)
    logger.info("Postprocess Dropped    : %d (%.1f%%)", rejected_after_pp, post_drop_rate)
    logger.info("Postprocess Drop Reasons: %s", pp_report.get("rejection_reasons", []))

    logger.info("==================================================================")
    logger.info("STAGE 6: QUALITY & PERSIAN SCIENTIFIC REVIEW (GEMMA 4)")
    logger.info("==================================================================")

    # Review sample chunks from each document
    reviews = []
    sample_items = [
        r for r in translated_rows
        if r["id"] in [
            "000004.pdf:0",  # Intro / kinetics
            "000004.pdf:1",  # Experimental methods
            "000005.pdf:0",  # Radiation defects / formulas
            "000007.pdf:0",  # Condensed matter abstract
            "000006.pdf:0",  # Phase resonance
            "000002.pdf:0",  # Marine acoustics
        ]
    ]

    for item in sample_items:
        logger.info("Requesting Gemma 4 evaluation for [%s]...", item["id"])
        review = review_translation_with_gemma(gemma_client, item["en"], item["fa"])
        reviews.append({"id": item["id"], "en": item["en"][:200], "fa": item["fa"][:200], "review": review})
        logger.info("  -> Gemma 4 evaluation: %s", review)

    # Final summary report structure
    summary_report = {
        "timestamp": timestamp,
        "selected_pdfs": SELECTED_PDFS,
        "total_raw_chunks": total_raw_chunks,
        "pre_translation_gating": {
            "approved_chunks": approved_count,
            "rejected_chunks": rejected_count,
            "pre_filter_rate_pct": round(pre_filter_rate, 2),
            "reasons": dict(stage3_gating["reasons"]),
        },
        "translation_spend": {
            "prompt_tokens": total_prompt_tokens,
            "completion_tokens": total_completion_tokens,
            "total_tokens": total_prompt_tokens + total_completion_tokens,
            "input_cost_usd": round(input_cost, 6),
            "output_cost_usd": round(output_cost, 6),
            "total_cost_usd": round(total_cost, 5),
            "elapsed_seconds": round(elapsed_translation, 2),
        },
        "post_translation_preprocess": {
            "input_rows": approved_count,
            "accepted_rows": accepted_after_pp,
            "dropped_rows": rejected_after_pp,
            "post_drop_rate_pct": round(post_drop_rate, 2),
            "reasons": pp_report.get("rejection_reasons", []),
        },
        "quality_reviews_gemma4": reviews,
    }

    report_out_path = os.path.join(out_dir, f"canary_5pdf_summary_{timestamp}.json")
    with open(report_out_path, "w", encoding="utf-8") as f:
        json.dump(summary_report, f, ensure_ascii=False, indent=2)

    logger.info("==================================================================")
    logger.info("CANARY COMPLETED SUCCESSFULLY")
    logger.info("Summary JSON: %s", report_out_path)
    logger.info("Cleaned CSV : %s", cleaned_csv_path)
    logger.info("==================================================================")
    return 0


if __name__ == "__main__":
    sys.exit(main())
