"""PDF ingester: replaces v1's parquet-shard IngesterWorker.

Walks `source.input_root/<domain_dir>/**/*.pdf`, imports every PDF not yet in
the `documents` table, extracts its text with PyMuPDF, quarantines scanned
files (no usable text layer), splits the text into translation chunks (pysbd,
CPU-bound, run in a process pool) and materializes:

  - one `documents` row (its integer id is the corpus_id everywhere downstream),
  - the per-document chunk cache `translate_chunks/doc_{id}.chunks.jsonl`
    (same JSONL shape v1 used per shard, one line per document), and
  - PENDING `chunks` rows carrying the document's domain.

Memory: PDFs are processed one at a time; only one document's text is ever
resident.
"""

import os
import hashlib
import json
import logging
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context

import pymupdf

import preprocess_translations as pp
from db_manager import DBManager
from models import Document, DocumentStatus, Chunk, ChunkStatus
from source_gate import en_dedup_hash, source_gate_reason
from translate_text import split_into_chunks, split_markdown_into_chunks
from chunk_cache import cache_path
from extractors import extract as extract_document

logger = logging.getLogger("pdf_ingester")


def extract_pdf_text(path: str) -> tuple[str, int]:
    """Return (full_text, page_count) for a born-digital PDF via PyMuPDF."""
    with pymupdf.open(path) as doc:
        pages = [page.get_text("text") for page in doc]
        return "\n\n".join(pages), len(pages)


def sha256_file(path: str, bufsize: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(bufsize):
            h.update(block)
    return h.hexdigest()


class PdfIngesterWorker:
    def __init__(self, db: DBManager, cfg: dict, source_cfg: dict):
        self.db = db
        self.cfg = cfg
        self.input_root = source_cfg["input_root"]
        self.min_chars_per_page = int(source_cfg.get("min_chars_per_page", 100))
        # Extraction backend: plain (default) | pymupdf4llm | docling. See
        # extractors.py. Markdown backends get the packing chunker; the plain
        # path is unchanged so articles/theses keep their exact behavior.
        self.extractor = source_cfg.get("extractor", "plain")
        self.extractor_options = dict(source_cfg.get("extractor_options", {}))
        # Markdown backends need gate-aware packing: the gate is used as a
        # packing BOUNDARY hint so junk (tables/URLs/foreign) is isolated into
        # its own chunk instead of tainting packed prose. It does NOT drop
        # anything here — the keep/reject decision stays with the approver, which
        # re-gates every chunk with the same source_gate before the syncer. The
        # plain path does not pack and keeps its unchanged pool-based splitting.
        self._block_gate = None
        if self.extractor != "plain":
            self._block_gate = self._build_block_gate(cfg)
        self.domain_dirs = dict(source_cfg.get("domain_dirs", {}))
        if not self.domain_dirs:
            raise ValueError("source.domain_dirs must map directory names to domains")
        self.chunks_dir = cfg.get("chunks_dir", "translate_chunks")
        self.max_chars = cfg["max_chars"]
        self.split_workers = max(1, int(cfg.get("split_workers", os.cpu_count() or 4)))
        os.makedirs(self.chunks_dir, exist_ok=True)
        self._warned_unknown_dirs = set()
        logger.info(
            f"PDF ingester initialized: root={self.input_root}, "
            f"{len(self.domain_dirs)} domain dir(s), extractor={self.extractor}, "
            f"split_workers={self.split_workers}"
        )

    def _build_block_gate(self, cfg):
        """Build the deterministic source-gate predicate used to gate markdown
        blocks during packing. Uses the same config the approver's source gate
        loads, so ingest-time and approval-time gate decisions agree. Returns
        None (packing without gating) if the gate config cannot be loaded."""
        gate_cfg_path = (cfg.get("approval", {}).get("source_gate", {}) or {}).get(
            "config", "preprocess_translations.yaml"
        )
        math_cfg = cfg.get("math_protection", {})
        math_enabled = bool(math_cfg.get("enabled", False)) if isinstance(
            math_cfg, dict
        ) else False
        try:
            gate_config = pp.load_config(gate_cfg_path)
        except FileNotFoundError:
            logger.warning(
                f"Gate config '{gate_cfg_path}' not found; markdown packing runs "
                f"without per-block gating"
            )
            return None
        return lambda text: source_gate_reason(
            text, gate_config, math_protection_enabled=math_enabled
        )

    def _make_executor(self):
        # forkserver, not fork: the ingester runs in a thread next to the
        # approver thread, and forking a multithreaded process can deadlock a
        # child on an inherited lock. Workers only run pure split_into_chunks.
        try:
            ctx = get_context("forkserver")
        except ValueError:
            ctx = get_context("spawn")
        return ProcessPoolExecutor(max_workers=self.split_workers, mp_context=ctx)

    def run_forever(self, stop_event, idle_sleep: float = 30.0):
        """Continuously ingest new PDFs in a background thread."""
        logger.info("PDF ingester thread started")
        executor = self._make_executor()
        try:
            while not stop_event.is_set():
                try:
                    n = self.ingest_new_pdfs(executor=executor)
                except Exception as e:
                    logger.error(f"Ingest cycle crashed, continuing: {e}")
                    n = 0
                if not n:
                    stop_event.wait(idle_sleep)
        finally:
            executor.shutdown()
            logger.info("PDF ingester thread stopped")

    def discover_pdfs(self):
        """Yield (rel_path, abs_path, domain) for every PDF under a mapped
        domain directory. Unknown top-level directories are skipped (logged
        once each)."""
        if not os.path.isdir(self.input_root):
            logger.error(f"Input root does not exist: {self.input_root}")
            return
        for entry in sorted(os.listdir(self.input_root)):
            dir_path = os.path.join(self.input_root, entry)
            if not os.path.isdir(dir_path):
                continue
            domain = self.domain_dirs.get(entry)
            if domain is None:
                if entry not in self._warned_unknown_dirs:
                    logger.warning(
                        f"Skipping unmapped directory '{entry}' "
                        f"(add it to source.domain_dirs to ingest)"
                    )
                    self._warned_unknown_dirs.add(entry)
                continue
            for root, _dirs, files in os.walk(dir_path):
                for name in sorted(files):
                    if not name.lower().endswith(".pdf"):
                        continue
                    abs_path = os.path.join(root, name)
                    rel_path = os.path.relpath(abs_path, self.input_root)
                    yield rel_path, abs_path, domain

    def ingest_new_pdfs(self, executor=None) -> int:
        """Import every not-yet-seen PDF. Returns the number ingested."""
        with self.db.get_session() as session:
            existing = {row[0] for row in session.query(Document.rel_path).all()}

        new_pdfs = [
            (rel, abs_, dom)
            for rel, abs_, dom in self.discover_pdfs()
            if rel not in existing
        ]
        if not new_pdfs:
            logger.debug("No new PDFs to ingest")
            return 0

        logger.info(f"Found {len(new_pdfs)} new PDF(s) to ingest")
        own_executor = executor is None
        ex = executor or self._make_executor()
        ingested = 0
        try:
            for rel_path, abs_path, domain in new_pdfs:
                try:
                    self._ingest_one(rel_path, abs_path, domain, ex)
                    ingested += 1
                except Exception as e:
                    logger.error(f"Failed to ingest {rel_path}: {e}")
        finally:
            if own_executor:
                ex.shutdown()
        return ingested

    def _ingest_one(self, rel_path, abs_path, domain, executor):
        logger.info(f"Ingesting PDF: {rel_path} (domain={domain})")
        sha = sha256_file(abs_path)

        try:
            result = extract_document(abs_path, self.extractor, self.extractor_options)
        except Exception as e:
            self._quarantine(rel_path, sha, domain, None, f"extraction_error: {e}")
            return

        full_text, page_count = result.text, result.page_count
        text_len = len(full_text.strip())
        if page_count == 0 or text_len < self.min_chars_per_page * max(page_count, 1):
            self._quarantine(
                rel_path,
                sha,
                domain,
                page_count,
                f"no_text_layer ({text_len} chars over {page_count} pages)",
            )
            return

        if result.is_markdown:
            # Gate-aware packing runs in-thread: the block gate closes over the
            # lingua detector (not picklable to the process pool). pysbd is only
            # invoked for the rare oversized block.
            chunks = split_markdown_into_chunks(
                full_text, self.max_chars, block_gate=self._block_gate
            )
        else:
            # Plain text: pysbd splitting is the CPU-heavy part; hand it to the
            # process pool. Unchanged from the original behavior.
            chunks = executor.submit(
                split_into_chunks, full_text, self.max_chars
            ).result()
        if not chunks:
            self._quarantine(rel_path, sha, domain, page_count, "no_chunks_after_split")
            return

        with self.db.get_session() as session:
            doc = Document(
                rel_path=rel_path,
                sha256=sha,
                domain=domain,
                status=DocumentStatus.ACTIVE,
                page_count=page_count,
            )
            session.add(doc)
            session.flush()

            # Chunk cache first (atomic rename), then DB rows. If we crash
            # between the two, the document has no chunks and the cache file is
            # simply overwritten on a future re-ingest of the same rel_path —
            # but rel_path is already committed with the document row, so the
            # whole document insert is one transaction with its chunks.
            cache_file = cache_path(self.chunks_dir, doc.id)
            tmp = cache_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(
                    json.dumps(
                        {"corpus_id": str(doc.id), "chunks": chunks},
                        ensure_ascii=False,
                    )
                    + "\n"
                )
            os.replace(tmp, cache_file)

            session.bulk_save_objects(
                [
                    Chunk(
                        document_id=doc.id,
                        chunk_idx=idx,
                        domain=domain,
                        status=ChunkStatus.PENDING,
                        attempts=0,
                        source_hash=en_dedup_hash(chunks[idx]),
                    )
                    for idx in range(len(chunks))
                ]
            )
            session.commit()

        logger.info(
            f"Ingested {rel_path}: {page_count} pages -> {len(chunks)} chunk(s)"
        )

    def _quarantine(self, rel_path, sha, domain, page_count, reason):
        logger.warning(f"Quarantining {rel_path}: {reason}")
        with self.db.get_session() as session:
            session.add(
                Document(
                    rel_path=rel_path,
                    sha256=sha,
                    domain=domain,
                    status=DocumentStatus.QUARANTINED,
                    quarantine_reason=reason[:500],
                    page_count=page_count,
                )
            )
            session.commit()
