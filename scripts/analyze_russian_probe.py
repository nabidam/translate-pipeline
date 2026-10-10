"""Near-production funnel probe for Russian (Cyrillic) source PDFs.

Read-only against the pipeline: extracts, chunks, gates, and replays the
post-translation preprocess pass exactly as the daemon does, but replaces the
OpenAI translation stage with two deterministic fakes so no credits are spent:

  - "perfect" : a best-case translation — Arabic-script Persian prose with the
                source's math spans and Latin tokens preserved verbatim.
  - "echo"    : worst case — the model returned the source untranslated.

Anything a PERFECT translation loses in the postprocess pass is pure filter
misconfiguration for Cyrillic sources (paid-for work, dropped rows).

Outputs a JSON report + printed summary. Writes only under scripts/out/.

Usage:
    uv run python scripts/analyze_russian_probe.py \
        --pdf-dir /path/to/pdfs --limit 12
"""

import argparse
import csv
import json
import os
import re
import shutil
import sys
import tempfile
import time
from collections import Counter

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

import yaml  # noqa: E402

import preprocess_translations as pp  # noqa: E402
import translate_text  # noqa: E402
from extractors import extract  # noqa: E402
from source_gate import glyph_explosion_ratio, source_gate_reason  # noqa: E402

# gpt-4o-mini Batch API list prices (USD per 1M tokens), 50% batch discount.
BATCH_PRICE_INPUT = 0.075
BATCH_PRICE_OUTPUT = 0.30
# Rough tokenizer estimate for Cyrillic-heavy text (o200k: ~2 chars/token).
CHARS_PER_TOKEN = 2.0

CYRILLIC_RE = re.compile(r"[\u0400-\u04FF]")
LATIN_RE = re.compile(r"[A-Za-z]")
ARABIC_RE = re.compile(r"[\u0600-\u06FF]")

_RU_SEGMENTER = None


def _ru_segmenter():
    global _RU_SEGMENTER
    if _RU_SEGMENTER is None:
        import pysbd

        _RU_SEGMENTER = pysbd.Segmenter(language="ru", clean=False)
    return _RU_SEGMENTER

# Closed vocabulary used to synthesize the "perfect" fake Persian translation:
# real scientific Persian words. Words are drawn with a per-row seeded RNG
# (NOT a strict cycle) so the synthetic text does not trip the n-gram
# repetition filters the way a 40-word cycle would.
_FA_WORDS = (
    "این روش برای بررسی مقدار معادله فرض شده است که نتایج تجربی نشان می‌دهد "
    "با افزایش دما سرعت واکنش به‌طور چشمگیری کاهش می‌یابد در نتیجه مقادیر "
    "محاسبه‌شده با داده‌های اندازه‌گیری هم‌خوانی خوبی دارند بنابراین می‌توان "
    "گفت که مدل پیشنهادی از دقت کافی برای کاربرد‌های عملی برخوردار است "
    "همچنین پارامترهای فیزیکی مربوط به انرژی‌های سطحی در این بخش تشریح شده‌اند "
    "علاوه بر آن ساختار بلوری نمونه تحت شرایط مختلف بررسی گردید و پدیده "
    "مشاهده‌شده با تئوری موجی سازگار است که ضریب نفوذ و رسانایی الکتریکی "
    "را به‌دقت توصیف می‌کند در پایان تغییرات فشار حجمی و دینامیکی تحلیل شده‌اند"
).split()
import random as _random


def _cyr_ratio(text):
    chars = [c for c in text if not c.isspace()]
    if not chars:
        return 0.0
    return sum(1 for c in chars if CYRILLIC_RE.match(c)) / len(chars)


def _latin_ratio(text):
    return pp.char_ratio(LATIN_RE, text)


def fake_persian(en_text, math_enabled, preserve_latin=True, seed=""):
    """Best-case fake translation: Arabic-script prose, math preserved.

    Mirrors the fidelity prompt contract. `preserve_latin` (Cyrillic-dominant
    chunks): Latin tokens are units/variables/identifiers and stay verbatim.
    `preserve_latin=False` (Latin-dominant chunks, e.g. an English paper in a
    mixed corpus): every prose word is translated, like a real model would.
    `seed` makes the word choice deterministic per row.
    """
    rng = _random.Random(f"fake-fa:{seed}")
    # Manifest span offsets are relative to the original source; the restored
    # fa (what the syncer persists) contains the raw spans verbatim, so the
    # fake translation is built on the original text too.
    spans = []
    if math_enabled:
        from math_protection import mask

        result = mask(en_text)
        if result.mode == "protected" and result.manifest:
            spans = [(s.start, s.end) for s in result.manifest.spans]
    if not spans:
        spans = [(m.start(), m.end()) for m in re.finditer(pp.MATH_SPAN_RE, en_text)]
    text = en_text

    parts = []
    pos = 0
    for start, end in spans:
        parts.append(text[pos:start])
        parts.append(text[start:end])
        pos = end
    parts.append(text[pos:])

    out = []
    word_i = 0
    for seg in parts:
        if not seg:
            continue
        def sub_word(m):
            nonlocal word_i
            w = m.group(0)
            if not re.search(r"[\u0400-\u04FFA-Za-z]", w):
                return w
            if CYRILLIC_RE.search(w):
                out_w = _FA_WORDS[rng.randrange(len(_FA_WORDS))]
                word_i += 1
                return out_w
            # Latin word.
            if preserve_latin and (len(w) <= 3 or w.isupper()):
                # units, variables, initials inside a Cyrillic paper
                return w
            if not preserve_latin and w.isupper() and len(w) <= 4:
                # acronyms / identifiers inside an English paper
                return w
            out_w = _FA_WORDS[rng.randrange(len(_FA_WORDS))]
            word_i += 1
            return out_w
        # One pass over script-word runs (Cyrillic and Latin alike).
        out.append(
            re.sub(r"[\u0400-\u04FFA-Za-z]+(?:[-\u0400-\u04FFA-Za-z\u2019\u00A9]*)", sub_word, seg)
        )
    return "".join(out)


def fake_echo(en_text):
    """Worst-case fake: model returned the source untranslated."""
    return en_text


def chunk_document(text, max_chars):
    """Production plain-path chunking (pysbd `en` segmenter)."""
    return translate_text.split_into_chunks(text, max_chars)


def script_aware_gate_reason(en, cfg, *, math_protection_enabled=False):
    """Proposed gate fix: the EN-Latin / lingua rejections are overridden when
    the source is dominantly Cyrillic at the same threshold. Every other rule
    (digits, tables, explosion, references, ...) is untouched, so low-signal
    equation/numeric chunks are still rejected BEFORE paying for them."""
    reason = source_gate_reason(en, cfg, math_protection_enabled=math_protection_enabled)
    if reason not in ("low_english_latin_signal", "non_english_language"):
        return reason
    short = pp.word_count(en) <= int(
        pp.cfg_get(cfg, "filters.short_text_policy.max_en_words", 3)
    )
    min_en = float(
        pp.cfg_get(
            cfg,
            "filters.language_validation.short_text_min_en_latin_ratio"
            if short
            else "filters.language_validation.min_en_latin_ratio",
            0.20 if short else 0.30,
        )
    )
    if pp.char_ratio(CYRILLIC_RE, en) >= min_en:
        return None
    return reason


def relaxed_reject_language(row, cfg):
    """Proposed fix for Cyrillic corpora: the source-side check accepts a
    dominantly-Cyrillic source (mirroring the proposed gate change) while the
    target-side Persian-script check stays fully intact."""
    if not pp.is_enabled(cfg, "filters.language_validation"):
        return None
    short_pair = pp.is_short_pair(row["en"], row["fa"], cfg)
    min_en = float(
        pp.cfg_get(
            cfg,
            "filters.language_validation.short_text_min_en_latin_ratio"
            if short_pair
            else "filters.language_validation.min_en_latin_ratio",
            0.20 if short_pair else 0.30,
        )
    )
    min_fa = float(
        pp.cfg_get(
            cfg,
            "filters.language_validation.short_text_min_fa_arabic_ratio"
            if short_pair
            else "filters.language_validation.min_fa_arabic_ratio",
            0.20 if short_pair else 0.25,
        )
    )
    en_latin = pp.char_ratio(LATIN_RE, row["en"])
    en_cyr = pp.char_ratio(CYRILLIC_RE, row["en"])
    fa_arabic = pp.char_ratio(ARABIC_RE, row["fa"])
    if en_latin < min_en and en_cyr < min_en:
        return "low_english_latin_signal"
    if fa_arabic < min_fa:
        return "low_persian_script_signal"

    if pp.cfg_get(cfg, "filters.language_validation.reject_probable_swaps", True):
        en_arabic = pp.char_ratio(ARABIC_RE, row["en"])
        fa_latin = pp.char_ratio(LATIN_RE, row["fa"])
        if en_arabic > en_latin and fa_latin > fa_arabic:
            return "probable_language_swap"
    return None


def run_postprocess(rows, pp_cfg_path, domain, relaxed_language=False):
    """Run the exact daemon postprocess pass over (en, fa) rows.

    Returns (accepted, rejection_reasons Counter) using pp.preprocess verbatim
    (temp dir output, progress off), same as TranslationPostprocessor.
    `relaxed_language` swaps in the proposed script-aware source check.
    """
    import copy

    cfg = copy.deepcopy(pp.load_config(pp_cfg_path))
    original_filters = pp.FILTERS
    if relaxed_language:
        pp.FILTERS = tuple(
            relaxed_reject_language if f is pp.reject_language else f
            for f in pp.FILTERS
        )
    try:
        return _run_postprocess_inner(rows, cfg, domain)
    finally:
        pp.FILTERS = original_filters


def _run_postprocess_inner(rows, cfg, domain):
    with tempfile.TemporaryDirectory(prefix="russian-probe-") as directory:
        cfg.setdefault("output", {})
        cfg["output"].update(
            {"directory": directory, "prefix": "cleaned", "report_prefix": "rep"}
        )
        cfg.setdefault("logging", {}).setdefault("progress", {})["enabled"] = False
        input_path = os.path.join(directory, "in.csv")
        with open(input_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=["id", "en", "fa", "domain"])
            writer.writeheader()
            for r in rows:
                writer.writerow(r)
        _csv, _report, report = pp.preprocess(input_path, cfg)
    reasons = {
        item["reason"]: item["count"] for item in report["rejection_reasons"]
    }
    return report["summary"]["accepted"], reasons


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--pdf-dir", required=True, help="Directory of sample PDFs")
    ap.add_argument("--limit", type=int, default=12, help="Number of PDFs to probe")
    ap.add_argument("--max-file-mb", type=float, default=25.0,
                    help="Skip PDFs larger than this (MB)")
    ap.add_argument("--config", default=os.path.join(REPO_ROOT, "config.yaml"))
    ap.add_argument("--gate-config", default=None,
                    help="Override gate YAML (default: from config.yaml)")
    ap.add_argument("--pp-config", default=None,
                    help="Override preprocess YAML (default: repo preprocess_translations.yaml)")
    ap.add_argument("--max-chars", type=int, default=None,
                    help="Override chunk budget (default: from config.yaml)")
    ap.add_argument("--out", default=None, help="Report output path")
    ap.add_argument("--relax-language-check", action="store_true",
                    help="Also measure the scenario where the language rules "
                         "become script-aware for Cyrillic (gate + postprocess).")
    args = ap.parse_args()

    with open(args.config, "r", encoding="utf-8") as f:
        full_cfg = yaml.safe_load(f)
    source_cfg = full_cfg.get("source", {})
    translate_cfg = full_cfg.get("translate", {})
    extractor = source_cfg.get("extractor", "plain")
    max_chars = args.max_chars or int(translate_cfg.get("max_chars", 4000))
    min_chars_per_page = int(source_cfg.get("min_chars_per_page", 100))
    fallback_cfg = source_cfg.get("extraction_fallback", {}) or {}
    max_doc_explosion = float(fallback_cfg.get("max_doc_explosion", 0.5))
    fallback_backend = fallback_cfg.get("backend", "pymupdf4llm")
    math_enabled = bool(
        (translate_cfg.get("math_protection", {}) or {}).get("enabled", False)
    )
    gate_cfg_path = args.gate_config or (
        (translate_cfg.get("approval", {}).get("source_gate", {}) or {}).get(
            "config", "preprocess_translations.yaml"
        )
    )
    if not os.path.isabs(gate_cfg_path):
        gate_cfg_path = os.path.join(REPO_ROOT, gate_cfg_path)
    pp_cfg_path = args.pp_config or os.path.join(REPO_ROOT, "preprocess_translations.yaml")
    gate_cfg = pp.load_config(gate_cfg_path)

    files = sorted(
        n for n in os.listdir(args.pdf_dir)
        if n.lower().endswith(".pdf")
        and os.path.getsize(os.path.join(args.pdf_dir, n)) <= args.max_file_mb * 1e6
    )[: args.limit]
    if not files:
        print(f"no PDFs found under {args.pdf_dir}", file=sys.stderr)
        return 2

    docs = []
    all_gate_reasons = Counter()
    gate_reject_by_script = Counter()      # cyr_dominant | lat_dominant | other
    cyr_rejected_latin_bands = Counter()   # bands of the EN-Latin ratio on rejected Cyrillic chunks
    total_chunks = 0
    approved_rows = []          # (id, en, is_cyr) gate-passed (current config)
    approved_fixed_rows = []    # (id, en, is_cyr) gate-passed (fixed config)
    rejected_rows = []          # (id, en, reason, is_cyr)
    all_rows = []               # (id, en, is_cyr) every chunk

    for name in files:
        path = os.path.join(args.pdf_dir, name)
        entry = {"file": name, "size_mb": round(os.path.getsize(path) / 1e6, 2)}
        try:
            result = extract(path, extractor, {})
        except Exception as e:
            entry["error"] = f"extraction_error: {type(e).__name__}: {e}"
            docs.append(entry)
            continue
        text, pages = result.text, result.page_count
        text_len = len(text.strip())
        entry.update(
            pages=pages,
            chars=text_len,
            chars_per_page=round(text_len / max(pages, 1)),
            cyrillic_ratio=round(_cyr_ratio(text), 3),
            latin_ratio=round(_latin_ratio(text), 3),
            explosion_ratio=round(glyph_explosion_ratio(text), 3),
        )

        # Fallback first, then admission on the final text (ingester order).
        use_markdown = result.is_markdown
        if result.is_markdown or entry["explosion_ratio"] >= max_doc_explosion:
            fb = {"ran": True, "backend": fallback_backend}
            if entry["explosion_ratio"] < max_doc_explosion:
                fb["ran"] = False
            else:
                try:
                    alt = extract(path, fallback_backend, {})
                    fb["alt_explosion_ratio"] = round(glyph_explosion_ratio(alt.text), 3)
                    if fb["alt_explosion_ratio"] < entry["explosion_ratio"]:
                        text = alt.text
                        text_len = len(text.strip())
                        entry["fallback_recovered"] = True
                        entry["explosion_ratio"] = fb["alt_explosion_ratio"]
                        use_markdown = True
                except Exception as e:
                    fb["unavailable"] = f"{type(e).__name__}"
            entry["fallback"] = fb

        # Production admission decision (pdf_ingester._ingest_one).
        if pages == 0 or text_len < min_chars_per_page * max(pages, 1):
            entry["admission"] = "QUARANTINED no_text_layer"
            docs.append(entry)
            continue
        if entry.get("fallback_recovered"):
            entry["final_chars"] = text_len
            entry["final_cyrillic_ratio"] = round(_cyr_ratio(text), 3)
            entry["final_latin_ratio"] = round(_latin_ratio(text), 3)

        # Mirror the ingester: markdown results (primary or fallback) are packed
        # with the gate as a boundary hint (pdf_ingester._build_block_gate).
        if use_markdown:
            chunks = translate_text.split_markdown_into_chunks(
                text, max_chars, block_gate=lambda t: source_gate_reason(
                    t, gate_cfg, math_protection_enabled=math_enabled
                )
            )
        else:
            chunks = chunk_document(text, max_chars)
        lens = [len(c) for c in chunks]
        entry.update(
            chunks=len(chunks),
            chunk_len_mean=round(sum(lens) / max(len(lens), 1)),
            chunk_len_max=max(lens) if lens else 0,
            over_budget=sum(1 for l in lens if l > max_chars),
        )
        # Chunking comparison: sentence counts from the production `en`
        # segmenter (translate_text._segmenter) vs a `ru` segmenter, on the
        # raw document text.
        en_sents = len(translate_text._segmenter.segment(text))
        ru_sents = len(_ru_segmenter().segment(text))
        entry["sentences_en_segmenter"] = en_sents
        entry["sentences_ru_segmenter"] = ru_sents

        doc_gate = Counter()
        for idx, chunk in enumerate(chunks):
            cid = f"{len(docs) + 1}:{idx}"
            total_chunks += 1
            cyr = _cyr_ratio(chunk)
            lat = _latin_ratio(chunk)
            is_cyr = cyr >= 0.5
            all_rows.append((cid, chunk, is_cyr))
            if is_cyr:
                script = "cyr_dominant"
            elif lat >= 0.5:
                script = "lat_dominant"
            else:
                script = "other"
            reason = source_gate_reason(chunk, gate_cfg, math_protection_enabled=math_enabled)
            if args.relax_language_check:
                reason_fixed = script_aware_gate_reason(chunk, gate_cfg, math_protection_enabled=math_enabled)
                if reason_fixed is None:
                    approved_fixed_rows.append((cid, chunk, is_cyr))
            if reason:
                all_gate_reasons[reason] += 1
                doc_gate[reason] += 1
                rejected_rows.append((cid, chunk, reason, is_cyr))
                gate_reject_by_script[script] += 1
                if is_cyr:
                    if lat < 0.10:
                        cyr_rejected_latin_bands["<0.10"] += 1
                    elif lat < 0.20:
                        cyr_rejected_latin_bands["0.10-0.20"] += 1
                    elif lat < 0.30:
                        cyr_rejected_latin_bands["0.20-0.30"] += 1
                    else:
                        cyr_rejected_latin_bands[">=0.30"] += 1
            else:
                approved_rows.append((cid, chunk, is_cyr))
        entry["gate"] = dict(doc_gate)
        entry["gate_passed"] = len(chunks) - sum(doc_gate.values())
        docs.append(entry)

    # Post-translation replay over gate-approved chunks (the paid population).
    # The daemon's postprocess pass is stateful (dedup), so per-script numbers
    # are measured on separate single-script row sets.
    def replay(rows, use_echo):
        if not rows:
            return {"rows": 0, "accepted": 0, "dropped": 0, "drop_rate_pct": 0.0, "reasons": {}}
        csv_rows = [
            {"id": cid, "en": en,
             "fa": fake_echo(en) if use_echo else fake_persian(en, math_enabled, preserve_latin=not is_cyr, seed=cid),
             "domain": "Physics"}
            for cid, en, is_cyr in rows
        ]
        accepted, reasons = run_postprocess(csv_rows, pp_cfg_path, "Physics")
        dropped = len(rows) - accepted
        return {
            "rows": len(rows),
            "accepted": accepted,
            "dropped": dropped,
            "drop_rate_pct": round(100.0 * dropped / len(rows), 2),
            "reasons": reasons,
        }

    cyr_rows = [r for r in approved_rows if r[2]]
    lat_rows = [r for r in approved_rows if not r[2]]
    perfect_all = replay(approved_rows, use_echo=False)
    perfect_cyr = replay(cyr_rows, use_echo=False)
    perfect_lat = replay(lat_rows, use_echo=False)
    echo_all = replay(approved_rows, use_echo=True)
    echo_cyr = replay(cyr_rows, use_echo=True)
    echo_lat = replay(lat_rows, use_echo=True)

    # Cost exposure of the paid population (tokens estimated from char counts).
    def cost(rows, use_echo):
        tin = sum(len(en) for _, en, _ in rows)
        tout = sum(
            len(fake_echo(en) if use_echo else fake_persian(en, math_enabled, preserve_latin=not is_cyr, seed=cid))
            for cid, en, is_cyr in rows
        )
        return {
            "input_tokens_est": tin // CHARS_PER_TOKEN,
            "output_tokens_est": tout // CHARS_PER_TOKEN,
            "input_cost_usd": round(tin / CHARS_PER_TOKEN / 1e6 * BATCH_PRICE_INPUT, 4),
            "output_cost_usd": round(tout / CHARS_PER_TOKEN / 1e6 * BATCH_PRICE_OUTPUT, 4),
        }

    paid_cost = cost(approved_rows, use_echo=False)
    wasted_perfect = None
    if approved_rows:
        # pp.preprocess does not return per-row ids, so the wasted cost is
        # the paid cost scaled by the measured drop rate.
        dp = perfect_all["drop_rate_pct"] / 100.0
        wasted_perfect = {
            "dropped_rows": perfect_all["dropped"],
            "input_cost_usd": round(paid_cost["input_cost_usd"] * dp, 4),
            "output_cost_usd": round(paid_cost["output_cost_usd"] * dp, 4),
        }

    # Scenario: operator relaxes the source language rules for Cyrillic
    # (language_validation + foreign_language_filter). Chunks rejected by
    # other (legitimate junk) rules stay rejected. The postprocess
    # `reject_language` EN-Latin check then decides how much of the paid
    # population survives into the cleaned dataset.
    LANG_REASONS = ("low_english_latin_signal", "non_english_language")
    relaxed_rows = list(approved_rows) + [
        (cid, en, True)
        for cid, en, r, is_c in rejected_rows
        if is_c and r in LANG_REASONS
    ]
    relaxed_perfect = replay(relaxed_rows, use_echo=False)
    relaxed_echo = replay(relaxed_rows, use_echo=True)
    relaxed_cost = cost(relaxed_rows, use_echo=False)
    wasted_relaxed = None
    if relaxed_rows:
        dp = relaxed_perfect["drop_rate_pct"] / 100.0
        wasted_relaxed = {
            "dropped_rows": relaxed_perfect["dropped"],
            "input_cost_usd": round(relaxed_cost["input_cost_usd"] * dp, 4),
            "output_cost_usd": round(relaxed_cost["output_cost_usd"] * dp, 4),
        }

    # Scenario: proposed FIX — script-aware language rule in BOTH the gate
    # and the postprocess pass (fa-side Persian check kept intact).
    fixed = None
    if args.relax_language_check and approved_fixed_rows:
        def replay_fixed(rows, use_echo):
            if not rows:
                return {"rows": 0, "accepted": 0, "dropped": 0, "drop_rate_pct": 0.0, "reasons": {}}
            csv_rows = [
                {"id": cid, "en": en,
                 "fa": fake_echo(en) if use_echo else fake_persian(en, math_enabled, preserve_latin=not is_cyr, seed=cid),
                 "domain": "Physics"}
                for cid, en, is_cyr in rows
            ]
            accepted, reasons = run_postprocess(csv_rows, pp_cfg_path, "Physics", relaxed_language=True)
            dropped = len(rows) - accepted
            return {
                "rows": len(rows),
                "accepted": accepted,
                "dropped": dropped,
                "drop_rate_pct": round(100.0 * dropped / len(rows), 2),
                "reasons": reasons,
            }
        f_perfect = replay_fixed(approved_fixed_rows, use_echo=False)
        f_echo = replay_fixed(approved_fixed_rows, use_echo=True)
        f_cost = cost(approved_fixed_rows, use_echo=False)
        dp = f_perfect["drop_rate_pct"] / 100.0
        fixed = {
            "paid_rows": len(approved_fixed_rows),
            "cost": f_cost,
            "perfect_translation": f_perfect,
            "echo_untranslated": f_echo,
            "wasted_if_perfect": {
                "dropped_rows": f_perfect["dropped"],
                "input_cost_usd": round(f_cost["input_cost_usd"] * dp, 4),
                "output_cost_usd": round(f_cost["output_cost_usd"] * dp, 4),
            },
            "note": ("gate: low_english_latin_signal/non_english_language overridden "
                     "for sources with Cyrillic ratio >= the EN-Latin threshold "
                     "(script-aware rule, other gate rules untouched); postprocess: "
                     "same script-aware source check, fa-side Persian check unchanged"),
        }

    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "inputs": {
            "pdf_dir": args.pdf_dir,
            "files": files,
            "extractor": extractor,
            "fallback_backend": fallback_backend,
            "max_chars": max_chars,
            "min_chars_per_page": min_chars_per_page,
            "max_doc_explosion": max_doc_explosion,
            "math_protection_enabled": math_enabled,
            "gate_config": gate_cfg_path,
            "pp_config": pp_cfg_path,
            "price_model": {
                "model": "gpt-4o-mini",
                "batch_input_usd_per_mtok": BATCH_PRICE_INPUT,
                "batch_output_usd_per_mtok": BATCH_PRICE_OUTPUT,
                "chars_per_token_estimate": CHARS_PER_TOKEN,
            },
        },
        "documents": docs,
        "funnel": {
            "documents": len(docs),
            "documents_quarantined": sum(
                1 for d in docs if str(d.get("admission", "")).startswith("QUARANTINED")
            ),
            "chunks_total": total_chunks,
            "chunks_gate_rejected": sum(all_gate_reasons.values()),
            "chunks_gate_approved": len(approved_rows),
            "gate_reject_rate_pct": round(
                100.0 * sum(all_gate_reasons.values()) / max(total_chunks, 1), 2
            ),
            "gate_reject_reasons": dict(all_gate_reasons.most_common()),
            "gate_reject_by_source_script": dict(gate_reject_by_script),
            # Of the rejected Cyrillic chunks, how many had an EN-Latin ratio
            # that would clear `language_validation` (>=0.30) if the rule were
            # relaxed for Cyrillic sources.
            "cyrillic_rejected_latin_ratio_bands": dict(cyr_rejected_latin_bands),
        },
        "postprocess_replay": {
            "perfect_translation_all": perfect_all,
            "perfect_translation_cyrillic_source": perfect_cyr,
            "perfect_translation_latin_source": perfect_lat,
            "echo_untranslated_all": echo_all,
            "echo_untranslated_cyrillic_source": echo_cyr,
            "echo_untranslated_latin_source": echo_lat,
        },
        "cost_exposure": {
            "paid_translations": paid_cost,
            "wasted_if_perfect": wasted_perfect,
        },
        "if_source_language_rules_relaxed": {
            "paid_rows": len(relaxed_rows),
            "cost": relaxed_cost,
            "perfect_translation": relaxed_perfect,
            "echo_untranslated": relaxed_echo,
            "wasted_if_perfect": wasted_relaxed,
        },
        **({"if_language_rules_script_aware_fix": fixed} if fixed else {}),
        "gate_passed_sample": [
            {"id": cid, "len": len(en), "latin_ratio": round(_latin_ratio(en), 3),
             "cyrl_ratio": round(_cyr_ratio(en), 3), "preview": en[:200]}
            for cid, en, _is_cyr in approved_rows[:8]
        ],
        "gate_rejected_sample": [
            {"id": cid, "reason": r, "preview": en[:200]}
            for cid, en, r, _c in rejected_rows[:8]
        ],
    }

    if args.out:
        out_path = args.out
    else:
        out_dir = os.path.join(REPO_ROOT, "scripts", "out")
        os.makedirs(out_dir, exist_ok=True)
        out_path = os.path.join(out_dir, f"russian_probe_{time.strftime('%Y%m%d_%H%M%S')}.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    # ---- printed summary ----
    f_ = report["funnel"]
    print(f"Russian ingestion probe — {len(files)} PDFs from {args.pdf_dir}")
    print(f"  extractor={extractor} max_chars={max_chars} math_protection={math_enabled}")
    print(f"  documents: {f_['documents']} (quarantined: {f_['documents_quarantined']})")
    for d in docs:
        adm = d.get("admission", "ACTIVE")
        fb = " fb-recovered" if d.get("fallback_recovered") else (
            " fb-unavailable" if (d.get("fallback") or {}).get("unavailable") else ""
        )
        print(
            f"   {d['file']:<50} pages={d.get('pages')} cyr={d.get('cyrillic_ratio')} "
            f"explode={d.get('explosion_ratio')} chunks={d.get('chunks')} "
            f"gate_pass={d.get('gate_passed')} "
            f"sents en/ru={d.get('sentences_en_segmenter')}/{d.get('sentences_ru_segmenter')} "
            f"[{adm}{fb}]"
            + (f" final_cyr={d.get('final_cyrillic_ratio')}" if d.get("fallback_recovered") else "")
        )
    print(f"  chunks: total={f_['chunks_total']} gate_rejected={f_['chunks_gate_rejected']} "
          f"gate_approved={f_['chunks_gate_approved']} "
          f"(reject {f_['gate_reject_rate_pct']}%)")
    for reason, n in f_["gate_reject_reasons"].items():
        print(f"     gate: {reason} = {n}")
    print(f"     gate rejects by source script: {f_['gate_reject_by_source_script']}")
    print(f"     rejected CYRILLIC chunks, EN-Latin ratio bands: "
          f"{f_['cyrillic_rejected_latin_ratio_bands']}")
    pr = report["postprocess_replay"]
    pa, pc, pl = pr["perfect_translation_all"], pr["perfect_translation_cyrillic_source"], pr["perfect_translation_latin_source"]
    ea, ec, el = pr["echo_untranslated_all"], pr["echo_untranslated_cyrillic_source"], pr["echo_untranslated_latin_source"]
    print(f"  postprocess replay (approved rows = {pa['rows']}: cyr={pc['rows']}, lat={pl['rows']}):")
    print(f"     PERFECT translation : all accepted={pa['accepted']}/{pa['rows']} "
          f"dropped={pa['drop_rate_pct']}% reasons={pa['reasons']}")
    print(f"                           cyr-src {pc['accepted']}/{pc['rows']} "
          f"dropped={pc['drop_rate_pct']}% reasons={pc['reasons']}")
    print(f"                           lat-src {pl['accepted']}/{pl['rows']} "
          f"dropped={pl['drop_rate_pct']}% reasons={pl['reasons']}")
    print(f"     ECHO (untranslated): all accepted={ea['accepted']}/{ea['rows']} "
          f"dropped={ea['drop_rate_pct']}% reasons={ea['reasons']}")
    print(f"                           cyr-src {ec['accepted']}/{ec['rows']} "
          f"dropped={ec['drop_rate_pct']}% reasons={ec['reasons']}")
    print(f"                           lat-src {el['accepted']}/{el['rows']} "
          f"dropped={el['drop_rate_pct']}% reasons={el['reasons']}")
    print(f"  cost of paid population (est.): {paid_cost}")
    print(f"  wasted even with perfect translation (est.): {wasted_perfect}")
    ir = report["if_source_language_rules_relaxed"]
    print(f"  IF gate language rules relaxed for Cyrillic: paid rows={ir['paid_rows']}")
    print(f"     cost (est.): {ir['cost']}")
    print(f"     PERFECT: accepted={ir['perfect_translation']['accepted']}/{ir['perfect_translation']['rows']} "
          f"dropped={ir['perfect_translation']['drop_rate_pct']}% reasons={ir['perfect_translation']['reasons']}")
    print(f"     ECHO:    accepted={ir['echo_untranslated']['accepted']}/{ir['echo_untranslated']['rows']} "
          f"dropped={ir['echo_untranslated']['drop_rate_pct']}% reasons={ir['echo_untranslated']['reasons']}")
    print(f"     wasted even if perfect (est.): {ir['wasted_if_perfect']}")
    if fixed:
        print(f"  IF language rules made script-aware (proposed fix): paid rows={fixed['paid_rows']}")
        print(f"     cost (est.): {fixed['cost']}")
        print(f"     PERFECT: accepted={fixed['perfect_translation']['accepted']}/{fixed['perfect_translation']['rows']} "
              f"dropped={fixed['perfect_translation']['drop_rate_pct']}% reasons={fixed['perfect_translation']['reasons']}")
        print(f"     ECHO:    accepted={fixed['echo_untranslated']['accepted']}/{fixed['echo_untranslated']['rows']} "
              f"dropped={fixed['echo_untranslated']['drop_rate_pct']}% reasons={fixed['echo_untranslated']['reasons']}")
        print(f"     wasted even if perfect (est.): {fixed['wasted_if_perfect']}")
    print(f"  report: {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
