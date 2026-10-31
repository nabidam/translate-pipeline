"""Shared helpers for reading the per-document `doc_*.chunks.jsonl` text cache.

The approver, extractor, syncer, and exporter all need to map
(corpus_id, chunk_idx) -> the English chunk string. Each document's pre-split
chunks live in one JSONL file written by the ingester; load it once into a dict
and reuse it for every chunk of that document (v1 learned this the hard way:
re-scanning the file per chunk was O(chunks * filesize)).
"""

import os
import json
import logging

logger = logging.getLogger("chunk_cache")


def cache_path(chunks_dir, document_id):
    """Path of the chunk-cache file for a document id."""
    return os.path.join(chunks_dir, f"doc_{document_id}.chunks.jsonl")


def load_chunk_texts(cache_file):
    """Load a `*.chunks.jsonl` file into `{corpus_id: [chunk_str, ...]}`.

    Returns an empty dict if the file is missing. Malformed lines are skipped
    rather than aborting the whole load. Supports both canonical
    `{"corpus_id": id, "chunks": [...]}` and `{id: [...]}` line formats.
    """
    texts = {}
    if not os.path.exists(cache_file):
        logger.debug(f"Cache file not found: {cache_file}")
        return texts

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
                texts[str(entry["corpus_id"])] = entry["chunks"]
            else:
                # 2. Key-value format: {"<corpus_id>": [...]}
                found_any = False
                for k, v in entry.items():
                    if isinstance(v, list):
                        texts[str(k)] = v
                        found_any = True
                if not found_any:
                    logger.warning(
                        f"Skipping unrecognized entry structure in {cache_file}: keys={list(entry.keys())}"
                    )
    return texts
