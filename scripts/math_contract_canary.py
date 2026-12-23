"""Paired A/B for math-contract rejections: chunking knobs and re-sampling.

Phase 6 T3 was two questions: does capping protected spans per chunk cut the
rejects, and does re-sending a rejected chunk help? Both answered no (see
`docs/ROADMAP_ZH_PAPERS_QUALITY_2026-12-19.md` §7d): the cap moved 28 failures to 28
for +38% requests, and 135 byte-identical request pairs disagreed once, so a
second sample recovers only 4 of 28. Both questions need the same tool: send the
same text through the same model with one knob changed, and count the reject
reasons.

It writes nothing to any database, cache or served file; it reads a document (an
`ocr_cache/*.ocr.json`, or a text file) and talks to the configured
chat-completions endpoint.

    # cap sweep: same text, two chunkings
    python scripts/math_contract_canary.py --ocr-text doc44.ocr.json \
        --source-language fr --caps 0 20 --workers 12 \
        --base-url http://127.0.0.1:33000/v1 --model mdf-14 --out canary.json

    # re-sampling: send each failing chunk up to 3 times in total
    python scripts/math_contract_canary.py --ocr-text doc44.txt \
        --caps 0 --attempts 3 --workers 8 \
        --base-url http://127.0.0.1:33000/v1 --model mdf-14

`placeholder_reordered` and friends are the reasons under test: they are the ones
a single sample can produce, and every retry is the identical request, so the
comparison is paired. `--dump` writes per-chunk rows (spans, chars, reason), which
is how the "22 chunks passed whole and failed as fragments" evidence was found.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import translate_text as tt
from normal_translator import build_normal_request, translate_normal_request
from translate_accounts import _make_client_for_env
from translate_batch import build_system_prompt

FAIL_KEY = "__TRANSLATION_FAILED__"


def load_ocr_text(path):
    """Read a source document: a JSON `{"text": ...}` or an already-split text."""
    with open(path, encoding="utf-8") as handle:
        raw = handle.read()
    if path.endswith(".json"):
        data = json.loads(raw)
        if isinstance(data, dict):
            return data.get("text") or ""
        return data
    return raw


def build_requests(chunks, *, model, system_prompt, source_language, math_protection):
    requests = []
    for idx, text in enumerate(chunks):
        requests.append(
            build_normal_request(
                idx,
                "canary",
                idx,
                text,
                model,
                system_prompt,
                math_protection=math_protection,
                contract_version=1 if math_protection else None,
            )
        )
    return requests


def run_arm(
    chunks,
    *,
    client,
    model,
    system_prompt,
    extra_body,
    workers,
    math_protection,
    source_language,
):
    requests = build_requests(
        chunks,
        model=model,
        system_prompt=system_prompt,
        source_language=source_language,
        math_protection=math_protection,
    )
    # Results MUST stay index-aligned with `requests`: the retry pass and the
    # paired analysis pair a verdict with the text that produced it, and
    # completion order is not request order.
    results: dict[int, object] = {}

    def one(request):
        return translate_normal_request(
            client, request, fail_key=FAIL_KEY, extra_body=extra_body
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(one, request): idx for idx, request in enumerate(requests)
        }
        for done, future in enumerate(
            concurrent.futures.as_completed(futures), start=1
        ):
            results[futures[future]] = future.result()
            if done % 25 == 0:
                print(f"    {done}/{len(futures)} done", flush=True)
    return requests, [results[idx] for idx in range(len(requests))]


def dump_rows(chunks, spans, results):
    rows = []
    for idx, (text, count, result) in enumerate(zip(chunks, spans, results)):
        rows.append(
            {
                "idx": idx,
                "spans": count,
                "chars": len(text),
                "ok": bool(result.success),
                "reason": None
                if result.success
                else (result.error_reason or "unknown"),
                "head": text[:120],
                "tail": text[-120:],
            }
        )
    return rows


def retry_failures(results, requests, *, client, extra_body, fail_key, attempts):
    """Re-send each failing request and record every verdict it got.

    The contract verdict is a single sample: `translate_normal_request` validates
    one response and never asks again, so a chunk that comes back with
    `placeholder_reordered` is dropped on that one draw. Re-sending the identical
    request is the cheapest test of whether that verdict is a coin flip, and the
    same request text makes it a paired comparison.
    """
    verdicts = {idx: [bool(result.success)] for idx, result in enumerate(results)}
    pending = [
        (idx, req)
        for idx, (req, res) in enumerate(zip(requests, results))
        if not res.success
    ]
    for _attempt in range(2, attempts + 1):
        if not pending:
            break
        still = []
        for idx, req in pending:
            result = translate_normal_request(
                client, req, fail_key=fail_key, extra_body=extra_body
            )
            verdicts[idx].append(bool(result.success))
            if not result.success:
                still.append((idx, req))
        pending = still
    return verdicts


def retry_summary(verdicts, attempts):
    """How many chunks are still failing after each cumulative attempt count."""
    out = {}
    for k in range(1, attempts + 1):
        failed = sum(
            1 for seq in verdicts.values() if len(seq) >= k and not any(seq[:k])
        )
        out[str(k)] = failed
    return out


def summarise(results):
    reasons = Counter(
        "ok" if result.success else (result.error_reason or "unknown")
        for result in results
    )
    total = len(results) or 1
    return {
        "chunks": len(results),
        "ok": reasons.get("ok", 0),
        "ok_pct": round(100.0 * reasons.get("ok", 0) / total, 2),
        "reasons": dict(reasons),
        "reordered_pct": round(
            100.0 * reasons.get("placeholder_reordered", 0) / total, 2
        ),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ocr-text", required=True)
    parser.add_argument("--source-language", default="fr")
    parser.add_argument("--max-chars", type=int, default=4000)
    # Default is today's chunking; pass several values for a cap sweep.
    parser.add_argument("--caps", type=int, nargs="+", default=[0])
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--limit", type=int, default=0, help="0 = every chunk")
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--api-key-env", default="LOCAL_DEEPSEEK_API_KEY")
    parser.add_argument("--timeout", type=float, default=300)
    parser.add_argument("--extra-body", default='{"reasoning_effort": "none"}')
    parser.add_argument(
        "--math-protection", action=argparse.BooleanOptionalAction, default=True
    )
    parser.add_argument("--out", default=None)
    parser.add_argument(
        "--attempts",
        type=int,
        default=1,
        help="re-send each failing chunk this many times in total",
    )
    parser.add_argument(
        "--dump",
        default=None,
        help="write per-chunk rows (spans, chars, reason, head/tail) as JSONL",
    )
    args = parser.parse_args(argv)

    text = load_ocr_text(args.ocr_text)
    if not text.strip():
        print("empty OCR text", file=sys.stderr)
        return 2

    llm_cfg = {
        "base_url": args.base_url,
        "timeout": args.timeout,
        "max_retries": 3,
        "api_key_envs": [args.api_key_env],
    }
    client = _make_client_for_env(llm_cfg, args.api_key_env)
    system_prompt = build_system_prompt(
        FAIL_KEY,
        math_contract_version=1 if args.math_protection else None,
        source_language=args.source_language,
    )
    extra_body = json.loads(args.extra_body) if args.extra_body else {}

    report = {"ocr_text": args.ocr_text, "model": args.model, "arms": {}}
    for cap in args.caps:
        chunks = tt.split_into_chunks(
            text, args.max_chars, args.source_language, max_spans=cap
        )
        if args.limit:
            chunks = chunks[: args.limit]
        spans = [tt._protected_spans(chunk) for chunk in chunks]
        print(
            f"cap {cap}: {len(chunks)} chunks, spans mean "
            f"{sum(spans) / max(1, len(spans)):.1f} max {max(spans) if spans else 0}",
            flush=True,
        )
        requests, results = run_arm(
            chunks,
            client=client,
            model=args.model,
            system_prompt=system_prompt,
            extra_body=extra_body,
            workers=args.workers,
            math_protection=args.math_protection,
            source_language=args.source_language,
        )
        summary = summarise(results)
        if args.attempts > 1:
            verdicts = retry_failures(
                results,
                requests,
                client=client,
                extra_body=extra_body,
                fail_key=FAIL_KEY,
                attempts=args.attempts,
            )
            summary["failures_after_attempt"] = retry_summary(verdicts, args.attempts)
            summary["requests_used"] = sum(len(seq) for seq in verdicts.values())
        summary["span_counts"] = {
            "mean": round(sum(spans) / max(1, len(spans)), 2),
            "max": max(spans) if spans else 0,
        }
        report["arms"][str(cap)] = summary
        if args.dump:
            with open(f"{args.dump}.cap{cap}.jsonl", "w", encoding="utf-8") as handle:
                handle.writelines(
                    json.dumps(row, ensure_ascii=False) + "\n"
                    for row in dump_rows(chunks, spans, results)
                )
        print(f"  -> {json.dumps(summary, ensure_ascii=False)}", flush=True)

    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2, ensure_ascii=False)
        print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
