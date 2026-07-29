#!/usr/bin/env python3
"""Diff a production gate bundle against this checkout.

Consumes the directory (or .tar.gz) written by ``scripts/export_gate_bundle.py``
and answers the only question worth asking first: *why do the two boxes
disagree?* There are exactly three candidate causes, and the bundle carries the
evidence for each:

  data    the chunk-cache text differs (different PDF, different extractor,
          different chunking) -> compare chunk counts and text hashes,
  config  the same text, different thresholds -> compare the YAML snapshots,
  code    same text, same config, different verdict -> replay locally and diff
          the reasons.

Read-only; touches no database and no pipeline state.

    uv run python scripts/compare_gate_bundle.py scripts/out/gate-bundle-*.tar.gz
    uv run python scripts/compare_gate_bundle.py <bundle-dir> --pdf stds/physics/x.pdf
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tarfile
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import yaml  # noqa: E402

import preprocess_translations as pp  # noqa: E402
from source_gate import source_gate_reason  # noqa: E402

PREVIEW = 200


def load_bundle(path: Path, workdir: Path) -> Path:
    """Bundles travel as .tar.gz; unpack to a temp dir and return the root."""
    if path.is_dir():
        return path
    with tarfile.open(path) as tar:
        tar.extractall(workdir)
    roots = [child for child in workdir.iterdir() if child.is_dir()]
    if len(roots) != 1:
        raise SystemExit(f"unexpected archive layout in {path}: {roots}")
    return roots[0]


def flatten(data: Any, prefix: str = "") -> dict[str, Any]:
    """Flatten nested YAML to dotted paths so a diff names the exact key."""
    out: dict[str, Any] = {}
    if isinstance(data, dict):
        for key, value in data.items():
            out.update(flatten(value, f"{prefix}.{key}" if prefix else str(key)))
    else:
        out[prefix] = data
    return out


def diff_yaml(remote: Path, local: Path, label: str) -> list[str]:
    remote_flat = flatten(yaml.safe_load(remote.read_text(encoding="utf-8")) or {})
    local_flat = flatten(yaml.safe_load(local.read_text(encoding="utf-8")) or {})
    lines: list[str] = []
    for key in sorted(set(remote_flat) | set(local_flat)):
        remote_value = remote_flat.get(key, "<missing>")
        local_value = local_flat.get(key, "<missing>")
        if remote_value != local_value:
            lines.append(
                f"  {label}:{key}\n      bundle={remote_value!r}\n      local ={local_value!r}"
            )
    return lines


def local_git_head() -> str | None:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("bundle", help="bundle directory or .tar.gz")
    parser.add_argument("--gate-config", default="preprocess_translations.yaml", help="local gate config used for the local replay")
    parser.add_argument("--math-protection", action="store_true", help="force math protection on for the local replay (default: follow the bundle)")
    parser.add_argument("--pdf", help="local copy of the PDF; re-extract and re-chunk it to test the data hypothesis")
    parser.add_argument("--show", type=int, default=8, help="max differing chunks to print in full")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory() as tmp:
        root = load_bundle(Path(args.bundle), Path(tmp))
        manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
        documents = json.loads((root / "documents.json").read_text(encoding="utf-8"))

        print("=" * 72)
        print("PROVENANCE")
        print("=" * 72)
        print(f"  bundle host    : {manifest.get('hostname')}  ({manifest.get('generated_at')})")
        print(f"  bundle git     : {manifest.get('git', {}).get('describe')} (dirty={manifest.get('git', {}).get('dirty')})")
        print(f"  local  git     : {local_git_head()}")
        print(f"  extractor      : {manifest.get('extractor')}  fallback={((manifest.get('extraction_fallback') or {}) .get('enabled'))}")
        print(f"  max_chars      : {manifest.get('chunk_max_chars')}")
        print(f"  math protection: {manifest.get('math_protection_enabled')}")
        print(f"  gate enabled   : {manifest.get('source_gate_enabled')}")

        print("\n" + "=" * 72)
        print("CONFIG DIFF (bundle vs local)")
        print("=" * 72)
        config_lines = diff_yaml(root / "config.snapshot.yaml", PROJECT_ROOT / "config.yaml", "config")
        gate_lines = diff_yaml(root / "gate_config.snapshot.yaml", Path(args.gate_config), "gate")
        if config_lines or gate_lines:
            print("\n".join(config_lines + gate_lines))
        else:
            print("  identical")

        gate_cfg = pp.load_config(args.gate_config)
        math_on = args.math_protection or bool(manifest.get("math_protection_enabled"))

        for entry in documents:
            doc = entry["document"]
            print("\n" + "=" * 72)
            print(f"DOCUMENT [{doc['id']}] {doc['rel_path']}")
            print("=" * 72)
            print(f"  cache chunks={entry['cache_chunk_count']} db chunks={entry['db_chunk_count']}")
            print(f"  bundle replay: {entry['replay_reason_counts']}")

            chunks = entry.get("chunks", [])
            if not chunks or any(chunk.get("text") is None for chunk in chunks):
                print("  bundle exported without text (--no-text); local replay skipped")
                continue

            local_counts: Counter[str] = Counter()
            mismatches = []
            for chunk in chunks:
                local_reason = source_gate_reason(
                    chunk["text"], gate_cfg, math_protection_enabled=math_on
                )
                local_counts[local_reason or "ACCEPTED"] += 1
                if local_reason != chunk["replayed_reason"]:
                    mismatches.append((chunk, local_reason))

            print(f"  local  replay: {dict(sorted(local_counts.items()))}")
            print(f"  verdict mismatches: {len(mismatches)} / {len(chunks)}")
            if mismatches:
                print("  -> same text, different verdict: cause is CODE or GATE CONFIG")
            for chunk, local_reason in mismatches[: args.show]:
                print(f"\n    chunk {chunk['chunk_idx']}  bundle={chunk['replayed_reason']}  local={local_reason}")
                print(f"      {' '.join(chunk['text'].split())[:PREVIEW]}")

            if args.pdf:
                pdf_path = Path(args.pdf)
                print(f"\n  RE-INGEST {pdf_path.name} with local extractor '{manifest.get('extractor')}'")
                import extractors  # local import: heavy, and only needed here
                from translate_text import (
                    split_into_chunks,
                    split_markdown_into_chunks,
                )

                backend = manifest.get("extractor") or "plain"
                max_chars = int(manifest.get("chunk_max_chars") or 4000)
                text = extractors.extract(
                    str(pdf_path), backend, manifest.get("extractor_options") or {}
                ).text
                splitter = (
                    split_into_chunks if backend == "plain" else split_markdown_into_chunks
                )
                local_chunks = splitter(text, max_chars)
                bundle_hashes = [digest(chunk["text"]) for chunk in chunks]
                local_hashes = [digest(chunk) for chunk in local_chunks]
                print(f"      bundle cache chunks={entry['cache_chunk_count']} local re-chunk={len(local_chunks)}")
                shared = set(bundle_hashes) & set(local_hashes)
                print(f"      identical chunk texts: {len(shared)} / {len(bundle_hashes)} exported")
                if len(local_chunks) != entry["cache_chunk_count"] or not shared:
                    print("      -> text differs: cause is DATA (different PDF, extractor, or chunker)")
                    print(f"      bundle pdf sha256 (db)  : {entry['pdf'].get('sha256_in_db')}")
                    print(f"      bundle pdf sha256 (disk): {entry['pdf'].get('sha256_on_disk')}")
                    print(f"      local  pdf sha256       : {hashlib.sha256(pdf_path.read_bytes()).hexdigest()}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
