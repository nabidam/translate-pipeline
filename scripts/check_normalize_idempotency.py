#!/usr/bin/env python3
"""Check that ingestion normalization is a fixpoint and leaves literals alone.

`preprocess_translations.normalize_document_text` runs at ingestion (roadmap
phase 1). The export cleaner reflows again, so the normalizer has to return its
own fixpoint or export changes text ingestion produced. It also has to leave
every TeX span and URL byte-identical.

Run it on a sample of the instance's own PDFs:

    .venv/bin/python scripts/check_normalize_idempotency.py \\
        pdfs/**/*.pdf

Two things are checked per document:

  idempotency  normalize(normalize(x)) == normalize(x)
  literals     every $...$ span and URL the cleaner recognises in the extracted
               text still appears, unchanged, in the normalized text

A URL written with a full-width colon ("http：//") becomes a real ASCII URL when
width folding runs, so the literal count can *grow*; that is reported separately
and is not a failure.
"""

from __future__ import annotations

import argparse
import random
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import preprocess_translations as pp
from extractors import extract


def check(paths: list[str], cfg: dict) -> int:
    checked = 0
    failures: list[tuple[str, str, str, str]] = []
    tex_spans = urls = docs_with_tex = docs_with_urls = new_urls = 0

    for path in paths:
        try:
            raw = extract(path, "plain").text
        except Exception as exc:  # a broken PDF must not abort the sample
            print(f"SKIP {path}: {exc}")
            continue
        if not raw.strip():
            continue
        once = pp.normalize_document_text(raw, cfg)
        twice = pp.normalize_document_text(once.text, cfg)
        checked += 1
        if twice.text != once.text:
            a, b = once.text, twice.text
            index = next(
                (i for i, (x, y) in enumerate(zip(a, b)) if x != y),
                min(len(a), len(b)),
            )
            failures.append(
                (
                    path,
                    "idempotency",
                    a[max(0, index - 60): index + 60],
                    b[max(0, index - 60): index + 60],
                )
            )

        before_math = pp.MATH_SPAN_RE.findall(raw)
        after_math = pp.MATH_SPAN_RE.findall(once.text)
        tex_spans += len(before_math)
        docs_with_tex += bool(before_math)
        if before_math != after_math:
            failures.append(
                (path, "math spans", str(len(before_math)), str(len(after_math)))
            )

        before_urls = [
            match.group()
            for match in pp._pair_literals(raw, include_urls=True)
            if match.re is pp._INLINE_URL_RE
        ]
        urls += len(before_urls)
        docs_with_urls += bool(before_urls)
        for url in before_urls:
            if url not in once.text:
                failures.append((path, "url changed", url, ""))
        after_urls = sum(
            1
            for match in pp._pair_literals(once.text, include_urls=True)
            if match.re is pp._INLINE_URL_RE
        )
        new_urls += after_urls - len(before_urls)

    print(f"documents checked: {checked}")
    print(
        f"TeX spans: {tex_spans} in {docs_with_tex} docs; "
        f"URLs: {urls} in {docs_with_urls} docs; "
        f"new URLs created by width folding: {new_urls}"
    )
    print(f"failures: {len(failures)}")
    for path, kind, first, second in failures[:10]:
        print(f"--- {kind}: {path}\n  once: {first!r}\n  twice: {second!r}")
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdfs", nargs="+", help="PDF paths")
    parser.add_argument(
        "--config", default="preprocess_translations.yaml", help="normalization config"
    )
    parser.add_argument(
        "--shuffle-seed",
        type=int,
        default=None,
        help="shuffle the sample deterministically before checking",
    )
    args = parser.parse_args(argv)

    with open(args.config, encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh) or {}
    paths = list(args.pdfs)
    if args.shuffle_seed is not None:
        random.Random(args.shuffle_seed).shuffle(paths)
    return check(paths, cfg)


if __name__ == "__main__":
    sys.exit(main())
