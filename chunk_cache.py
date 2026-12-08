"""Shared helpers for reading the per-document `doc_*.chunks.jsonl` text cache.

The approver, extractor, syncer, and exporter all need to map
(corpus_id, chunk_idx) -> the English chunk string. Each document's pre-split
chunks live in one JSONL file written by the ingester; load it once into a dict
and reuse it for every chunk of that document (v1 learned this the hard way:
re-scanning the file per chunk was O(chunks * filesize)).
"""

import json
import logging
import os
from dataclasses import dataclass

logger = logging.getLogger("chunk_cache")


def cache_path(chunks_dir, document_id):
    """Path of the chunk-cache file for a document id."""
    return os.path.join(chunks_dir, f"doc_{document_id}.chunks.jsonl")


@dataclass(frozen=True)
class CachedChunks:
    texts: list[str]
    # None means no section metadata was written; () means no section split.
    split_sections: tuple[range, ...] | None = None


def _read_split_sections(entry, texts):
    """Read non-overlapping [start, stop) chunk ranges for intact sections."""
    bounds = entry.get("split_sections")
    if not isinstance(bounds, list):
        return None
    sections = []
    previous_stop = 0
    for pair in bounds:
        if not isinstance(pair, list) or len(pair) != 2:
            continue
        start, stop = pair
        if (
            type(start) is int
            and type(stop) is int
            and previous_stop <= start
            and start + 2 <= stop <= len(texts)
            and all(isinstance(texts[i], str) for i in range(start, stop))
        ):
            sections.append(range(start, stop))
            previous_stop = stop
    return tuple(sections)


def load_chunk_cache(cache_file) -> dict[str, CachedChunks]:
    """Load canonical or legacy JSONL records, skipping malformed lines."""
    documents: dict[str, CachedChunks] = {}
    if not os.path.exists(cache_file):
        logger.debug(f"Cache file not found: {cache_file}")
        return documents

    with open(cache_file, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                logger.warning(f"Skipping malformed line in {cache_file}")
                continue
            if not isinstance(entry, dict):
                logger.warning(f"Skipping non-dict entry in {cache_file}")
                continue

            # 1. Canonical format: {"corpus_id": "...", "chunks": [...]}
            if "chunks" in entry and "corpus_id" in entry and isinstance(entry["chunks"], list):
                texts = entry["chunks"]
                documents[str(entry["corpus_id"])] = CachedChunks(
                    texts, _read_split_sections(entry, texts)
                )
            else:
                # 2. Key-value format: {"<corpus_id>": [...]}
                found_any = False
                for k, v in entry.items():
                    if isinstance(v, list):
                        documents[str(k)] = CachedChunks(v)
                        found_any = True
                if not found_any:
                    logger.warning(
                        f"Skipping unrecognized entry structure in {cache_file}: keys={list(entry.keys())}"
                    )
    return documents


def load_chunk_texts(cache_file):
    """Load a `*.chunks.jsonl` file into `{corpus_id: [chunk_str, ...]}`."""
    return {doc_id: entry.texts for doc_id, entry in load_chunk_cache(cache_file).items()}
