#!/usr/bin/env python3
"""Strip inline image (data URL) payloads from cached OCR text, in place.

One-time repair for OCR caches written by ocr_client versions that ingested
dots.ocr ``Picture`` layout blocks as text: the service returns inline
figures as ``data:image/...;base64,...`` payloads inside each block's
``text`` field (the ``include_images=false`` query param only suppresses the
page-level rendered image), so pre-fix cache files are 80-97% base64. Kept
as text, that dilutes the document-level cyrillic gate (Russian books
quarantined as foreign_language_document) and would poison chunks.

The client now drops those blocks at assembly time; this script applies the
same removal to already-cached text so re-ingest is served from the cleaned
cache instead of re-OCRing the whole scan. Removal is deterministic:
only ``data:<mime>;base64,<alnum+/=]`` spans are deleted (real book text
never contains such a run), and the blank line a removed block leaves
behind is collapsed.

Dry run by default: prints per-file and total impact and exits. Files are
rewritten atomically only with --apply. Unreadable / non-JSON cache files
are reported and left untouched (the ingester re-runs OCR for those).

Usage:
    python scripts/strip_ocr_cache_images.py            # dry run
    python scripts/strip_ocr_cache_images.py --apply
    python scripts/strip_ocr_cache_images.py --cache-dir /path/to/ocr_cache
"""

import argparse
import json
import os
import re
import sys

import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DATA_URL_RE = re.compile(r"data:[^;\s]+;base64,[A-Za-z0-9+/=]+")
BLANK_RUN_RE = re.compile(r"\n{3,}")


def load_cfg(path):
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def default_cache_dir(cfg):
    """Same resolution as PdfIngesterWorker.ocr_cache_dir."""
    source_cfg = cfg.get("source", {}) or {}
    ocr_cfg = source_cfg.get("ocr", {}) or {}
    return str(
        ocr_cfg.get("cache_dir")
        or os.path.join(cfg.get("chunks_dir", "translate_chunks"), "ocr_cache")
    )


def clean_text(text):
    """Remove data URL spans; collapse the blank line each leaves behind."""
    cleaned = DATA_URL_RE.sub("", text)
    cleaned = BLANK_RUN_RE.sub("\n\n", cleaned)
    return cleaned


def process_file(path, apply):
    """Return (blobs, bytes_before, bytes_after) or None if skipped."""
    with open(path, "r", encoding="utf-8") as f:
        raw = f.read()
    try:
        doc = json.loads(raw)
        text = doc["text"]
    except (ValueError, KeyError, TypeError) as e:
        print(f"  SKIPPED (unreadable cache): {os.path.basename(path)}: {e}")
        return None
    if not isinstance(text, str):
        print(f"  SKIPPED (no text field): {os.path.basename(path)}")
        return None
    blobs = DATA_URL_RE.findall(text)
    if not blobs:
        return 0, len(text), len(text)
    cleaned = clean_text(text)
    if apply:
        doc["text"] = cleaned
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False)
        os.replace(tmp, path)
    return len(blobs), len(text), len(cleaned)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument(
        "--cache-dir",
        default=None,
        help="OCR cache directory (default: source.ocr.cache_dir from "
        "config.yaml, else <chunks_dir>/ocr_cache)",
    )
    parser.add_argument("--apply", action="store_true", help="rewrite the files")
    args = parser.parse_args()

    cfg = load_cfg(args.config)
    cache_dir = args.cache_dir or default_cache_dir(cfg)
    print(f"cache dir: {cache_dir}  (apply={args.apply})")
    if not os.path.isdir(cache_dir):
        print("cache dir does not exist; nothing to do.")
        return

    files = sorted(n for n in os.listdir(cache_dir) if n.endswith(".ocr.json"))
    if not files:
        print("no .ocr.json files; nothing to do.")
        return

    total_blobs = 0
    total_removed = 0
    changed = 0
    for name in files:
        res = process_file(os.path.join(cache_dir, name), args.apply)
        if res is None:
            continue
        blobs, before, after = res
        if blobs:
            changed += 1
            total_blobs += blobs
            total_removed += before - after
            print(
                f"  {name}: {blobs} image blob(s), "
                f"{before} -> {after} chars (-{before - after})"
            )

    print(
        f"done: {len(files)} file(s) scanned, {changed} changed, "
        f"{total_blobs} blob(s), {total_removed} chars removed"
        + ("" if args.apply else "  [dry run: re-run with --apply to rewrite]")
    )


if __name__ == "__main__":
    main()
