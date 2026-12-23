"""Bisect a math-contract failure down to the sentence that causes it.

Phase 6 T3 measured that capping protected spans per chunk does not help (the
risk is per span, not per chunk) and that re-sending is nearly useless (135
byte-identical pairs disagreed once). What is left is the content: some region
inside each stable failure makes the model reorder placeholders, and the way to
find it is to cut the chunk in half, send both halves, and follow the half that
still fails.

This runs on the same request path as the pipeline (`build_normal_request` +
`translate_normal_request`, so masking, prompt and validator are identical) and
writes nothing but its own JSON report.

    python scripts/localize_math_rejects.py --text doc44.txt --source-language fr \\
        --max-chunks 6 --depth 5 --workers 8 \\
        --base-url http://127.0.0.1:33000/v1 --model mdf-14 --out regions.json

A region that cannot be halved any further (one sentence) is reported as the
localised trigger: its text is what a fix has to handle.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import translate_text as tt
from math_protection import mask
from normal_translator import build_normal_request, translate_normal_request
from translate_accounts import _make_client_for_env
from translate_batch import build_system_prompt

FAIL_KEY = "__TRANSLATION_FAILED__"


def load_text(path):
    with open(path, encoding="utf-8") as handle:
        raw = handle.read()
    if path.endswith(".json"):
        data = json.loads(raw)
        return (data.get("text") if isinstance(data, dict) else data) or ""
    return raw


def span_count(text):
    result = mask(text)
    return len(result.manifest.spans) if result.manifest else 0


def sentence_bounds(text, lang):
    """(start, end) of each sentence, in the same segmentation the splitter uses."""
    sanitized = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", text)
    try:
        spans = tt._get_span_segmenter_for(text, lang).segment(sanitized)
    except Exception:  # noqa: BLE001 - pysbd raises assorted parser errors on junk
        return []
    return [(s.start, s.end) for s in spans if s.end > s.start]


def halve(text, lang):
    """Cut at the sentence boundary nearest the middle; None if there isn't one."""
    bounds = sentence_bounds(text, lang)
    ends = [end for _start, end in bounds if 0 < end < len(text)]
    if not ends:
        return None
    middle = len(text) / 2
    cut = min(ends, key=lambda end: abs(end - middle))
    left, right = text[:cut], text[cut:]
    if not left.strip() or not right.strip():
        return None
    return left, right


class Prober:
    def __init__(
        self,
        client,
        *,
        model,
        system_prompt,
        source_language,
        extra_body,
        math_protection=True,
    ):
        self.client = client
        self.model = model
        self.system_prompt = system_prompt
        self.source_language = source_language
        self.extra_body = extra_body
        self.math_protection = math_protection
        self.calls = 0

    def probe(self, texts):
        """Send each text as its own chunk; return one result object per text."""
        requests = [
            build_normal_request(
                idx,
                "probe",
                idx,
                text,
                self.model,
                self.system_prompt,
                math_protection=self.math_protection,
                contract_version=1 if self.math_protection else None,
            )
            for idx, text in enumerate(texts)
        ]

        def one(request):
            return translate_normal_request(
                self.client, request, fail_key=FAIL_KEY, extra_body=self.extra_body
            )

        with concurrent.futures.ThreadPoolExecutor(
            max_workers=max(1, len(texts))
        ) as pool:
            out = list(pool.map(one, requests))
        self.calls += len(texts)
        return out


def bisect(prober, text, lang, depth):
    """Follow the failing half down to one un-splittable sentence.

    Returns a list of regions: `{"text", "spans", "depth", "reason", "trace"}`.
    Both halves failing means the failure is not localised to one side yet, so
    both are followed (bounded by `depth`).
    """
    result = prober.probe([text])[0]
    if result.success:
        # Rare but real (1 of 135 identical pairs flipped): the verdict is stable
        # per text, not deterministic, so a re-probe can pass.
        return [
            {
                "text": text,
                "spans": span_count(text),
                "depth": depth,
                "reason": "passed-on-reprobe",
                "trace": ["flaky"],
                "raw_fa": None,
            }
        ]
    reason = result.error_reason
    if depth == 0:
        return [
            {
                "text": text,
                "spans": span_count(text),
                "depth": 0,
                "reason": reason,
                "trace": [],
                "raw_fa": result.raw_fa,
            }
        ]
    halves = halve(text, lang)
    if halves is None:
        return [
            {
                "text": text,
                "spans": span_count(text),
                "depth": depth,
                "reason": reason,
                "trace": ["un-splittable"],
                "raw_fa": result.raw_fa,
            }
        ]
    left, right = halves
    results = prober.probe([left, right])
    out = []
    for side, half_result in zip(("left", "right"), results):
        piece = left if side == "left" else right
        if half_result.success:
            continue
        for region in bisect(prober, piece, lang, depth - 1):
            region["trace"] = [side, *region["trace"]]
            out.append(region)
    if not out:
        # Both halves passed but the whole failed: the trigger spans the cut.
        out.append(
            {
                "text": text,
                "spans": span_count(text),
                "depth": depth,
                "reason": reason,
                "trace": ["split-defeats-it"],
                "raw_fa": result.raw_fa,
            }
        )
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--text", required=True, help="document text or OCR json")
    parser.add_argument("--source-language", default="fr")
    parser.add_argument("--max-chars", type=int, default=4000)
    parser.add_argument(
        "--max-chunks",
        type=int,
        default=6,
        help="how many failing chunks to bisect (0 = every one)",
    )
    parser.add_argument("--depth", type=int, default=5)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--api-key-env", default="LOCAL_DEEPSEEK_API_KEY")
    parser.add_argument("--timeout", type=float, default=300)
    parser.add_argument("--extra-body", default='{"reasoning_effort": "none"}')
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)

    text = load_text(args.text)
    if not text.strip():
        print("empty text", file=sys.stderr)
        return 2

    client = _make_client_for_env(
        {
            "base_url": args.base_url,
            "timeout": args.timeout,
            "max_retries": 3,
            "api_key_envs": [args.api_key_env],
        },
        args.api_key_env,
    )
    prober = Prober(
        client,
        model=args.model,
        system_prompt=build_system_prompt(
            FAIL_KEY, math_contract_version=1, source_language=args.source_language
        ),
        source_language=args.source_language,
        extra_body=json.loads(args.extra_body) if args.extra_body else {},
    )
    lang = tt._split_language(text, args.source_language)

    chunks = tt.split_into_chunks(text, args.max_chars, args.source_language)
    print(f"{len(chunks)} chunks; probing all of them", flush=True)
    verdicts = prober.probe(chunks)
    failing = [idx for idx, result in enumerate(verdicts) if not result.success]
    print(f"{len(failing)} failing: {failing}", flush=True)

    targets = failing if not args.max_chunks else failing[: args.max_chunks]
    regions = []
    for idx in targets:
        print(f"\nchunk {idx}: {span_count(chunks[idx])} spans, bisecting", flush=True)
        for region in bisect(prober, chunks[idx], lang, args.depth):
            region["chunk"] = idx
            region["chunk_spans"] = span_count(chunks[idx])
            regions.append(region)
            print(
                f"  -> {region['spans']:>2} spans, depth {region['depth']}, "
                f"trace {region['trace']}, reason {region['reason']}",
                flush=True,
            )
            print(f"     head {region['text'][:110]!r}")
            print(f"     tail {region['text'][-110:]!r}")

    report = {
        "text": args.text,
        "model": args.model,
        "chunks": len(chunks),
        "failing": failing,
        "probed_chunks": targets,
        "requests": prober.calls,
        "regions": regions,
    }
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2, ensure_ascii=False)
        print(f"\nwrote {args.out} ({prober.calls} requests)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
