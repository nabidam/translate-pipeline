"""Row identity for the dataset catalog.

`src_key` is deliberately identical to `Chunk.source_hash` in the pipeline
database: it reuses `source_gate.en_dedup_hash` rather than defining a second
normalizer. Two definitions of "same row" drift apart silently, and the
pipeline's version is the one already persisted on every chunk.

`row_key` adds the language pair so that the same source translated into
several languages yields distinct rows. The split (see `catalog.split`) keys on
`src_key`, never `row_key`, so every language pair sharing a source lands on
the same side of the train/test boundary.
"""

import preprocess_translations as pp
import source_gate

# Bump only alongside a Chunk.source_hash migration and `migrate --rehash`.
NORMALIZER_VERSION = 1

SUPPORTED_LANGS = frozenset({"en", "fa", "ar", "de", "fr", "es", "ru", "tr", "zh"})


class UnsupportedLanguageError(ValueError):
    """Raised when a language code is not in SUPPORTED_LANGS."""


def normalize_lang(code):
    """Return the canonical lowercase ISO 639-1 form of `code`."""
    normalized = (code or "").strip().lower()
    if normalized not in SUPPORTED_LANGS:
        raise UnsupportedLanguageError(
            f"unsupported language code: {code!r} (supported: {sorted(SUPPORTED_LANGS)})"
        )
    return normalized


def src_key_of(src_text):
    """Content identity of the source text; equals Chunk.source_hash."""
    return source_gate.en_dedup_hash(src_text or "")


def row_key_of(src_key, src_lang, tgt_lang):
    """Catalog row identity: source content plus the language pair."""
    return pp.stable_hash(src_key, normalize_lang(src_lang), normalize_lang(tgt_lang))


def doc_key_of(source_sha256, source_instance, source_doc, src_key):
    """Document identity, preferring content-addressed over instance-scoped.

    Resolution order, most stable first:

    1. `source_sha256` — the PDF's content hash. Identical across pipeline
       instances, so one book resolves to one document however many instances
       ingested it.
    2. `(source_instance, source_doc)` — `source_doc` comes from the pipeline's
       `{document_id}:{chunk_idx}` id, and `document_id` is a per-instance
       primary key. Scoping it by instance keeps two instances' id 12 apart,
       but the same book seen by both still counts as two documents.
    3. `src_key` — no document at all (a bare sentence pair from a TSV, say).
       The row becomes its own document, which under document-level splitting
       degenerates to exactly row-level behaviour. That is correct: a document
       of one chunk has no siblings to leak.

    The tier prefixes keep the tiers from colliding: a sha of "x" and an
    instance named "x" must not produce the same document.
    """
    if source_sha256:
        return pp.stable_hash("doc", source_sha256)
    if source_doc:
        return pp.stable_hash("inst", source_instance or "", source_doc)
    return src_key
