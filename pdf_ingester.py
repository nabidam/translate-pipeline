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
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from datetime import UTC, datetime
from functools import partial
from multiprocessing import get_context
from typing import Any

import pymupdf

import preprocess_translations as pp
from db_manager import DBManager
from models import Document, DocumentStatus, Chunk, ChunkStatus
from source_gate import (
    en_dedup_hash,
    glyph_explosion_ratio,
    source_gate_reason,
    strip_repeated_glyph_runs,
)
from translate_text import (
    split_contiguous,
    split_into_chunks,
    split_markdown_into_chunks,
)
from chunk_cache import cache_path
from extractors import extract as extract_document
from ocr_client import OcrError, ocr_pdf
from ocr_quality_gate import OcrQualityGate, resolve_gate_enabled
import ocr_risk


def _resolve_gate_store_dir(qg_cfg, chunks_dir):
    """Per-document OCR store dir: explicit value wins (empty string =
    disabled), default is <chunks_dir>/ocr_store."""
    value = qg_cfg.get("store_dir", None)
    if value is None:
        return os.path.join(chunks_dir, "ocr_store")
    value = str(value).strip()
    return value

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


def _is_executor_lifecycle_error(executor: Any, exc: BaseException) -> bool:
    """Return True if exc is an infrastructure lifecycle failure of executor."""
    if isinstance(exc, BrokenProcessPool):
        return True
    if isinstance(exc, RuntimeError):
        msg = str(exc).lower()
        if "cannot schedule new futures after shutdown" in msg or "executor is shut down" in msg:
            return True
        if getattr(executor, "_shutdown", False) or getattr(executor, "_broken", False):
            return True
    return False


class PdfIngesterWorker:
    def __init__(self, db: DBManager, cfg: dict, source_cfg: dict):
        self.db = db
        self.cfg = cfg
        self.input_root = source_cfg["input_root"]
        self.min_chars_per_page = int(source_cfg.get("min_chars_per_page", 100))
        # Extraction backend: plain (default) | pymupdf4llm | docling. See
        # extractors.py. Markdown backends get the packing chunker; plain uses
        # paragraph splitting.
        self.extractor = source_cfg.get("extractor", "plain")
        self.extractor_options = dict(source_cfg.get("extractor_options", {}))
        # Markdown backends need gate-aware packing: the gate is used as a
        # packing BOUNDARY hint so junk (tables/URLs/foreign) is isolated into
        # its own chunk instead of tainting packed prose. It does NOT drop
        # anything here — the keep/reject decision stays with the approver, which
        # re-gates every chunk with the same source_gate before the syncer. The
        # plain path does not pack and splits paragraphs in the process pool.
        # Per-document extraction fallback. `plain` shreds typeset standards into
        # one glyph per line (measured doc ratios 0.910-0.993 across every
        # standards PDF on prod, vs 0.00-0.19 for documents that extract
        # correctly). Rather than switching the default backend for everyone --
        # which regresses article/thesis prose, see analysis/REPORT.md — a
        # document whose primary extraction is exploded is re-extracted with the
        # layout-aware backend, and whichever output is less exploded wins.
        fallback_cfg = dict(source_cfg.get("extraction_fallback", {}) or {})
        self.fallback_enabled = bool(fallback_cfg.get("enabled", True))
        self.fallback_backend = fallback_cfg.get("backend", "pymupdf4llm")
        self.fallback_options = dict(fallback_cfg.get("backend_options", {}) or {})
        self.max_doc_explosion = float(fallback_cfg.get("max_doc_explosion", 0.5))
        self.quarantine_when_unresolved = bool(
            fallback_cfg.get("quarantine_when_unresolved", True)
        )
        # Optional OCR fallback for scanned PDFs (source.ocr). When enabled, a
        # document that fails the min_chars_per_page text-layer check is sent
        # to the dots.ocr HTTP service instead of being quarantined; its text
        # is used only if it passes the same per-page threshold, otherwise the
        # document is quarantined with the original no_text_layer reason.
        # OCR output is plain text, so it always takes the plain (pysbd)
        # split path regardless of the configured backend. Disabled by
        # default: born-digital corpora pay no cost either way.
        ocr_cfg = dict(source_cfg.get("ocr", {}) or {})
        # Ingestion mode (roadmap phase 3). `thin_text` is today's behaviour:
        # OCR is consulted only when the embedded layer fails the
        # min_chars_per_page check, and a thin document that OCR cannot recover
        # is quarantined. `risk` additionally sends structurally broken digital
        # documents to OCR, and falls back to the digital arm instead of
        # quarantining when OCR or its quality gate fails. `all` sends every
        # non-thin document. `off` disables OCR even if `enabled` is true.
        self.ocr_mode = str(ocr_cfg.get("mode", "thin_text") or "thin_text").strip().lower()
        if self.ocr_mode not in ("off", "thin_text", "risk", "all"):
            raise ValueError(
                "source.ocr.mode must be 'off', 'thin_text', 'risk' or 'all', "
                f"got {self.ocr_mode!r}"
            )
        self.ocr_enabled = bool(ocr_cfg.get("enabled", False)) and (
            self.ocr_mode != "off"
        )
        self.ocr_base_url = str(ocr_cfg.get("base_url", "")).rstrip("/")
        self.ocr_timeout_seconds = float(ocr_cfg.get("timeout_seconds", 600.0))
        if self.ocr_enabled and not self.ocr_base_url:
            raise ValueError(
                "source.ocr.enabled is true but source.ocr.base_url is empty"
            )
        # Shadow mode is the instrument, not the switch: run the risk trigger
        # and the OCR arm, record both arms, and keep the digital text in the
        # corpus. Off by default; it never changes chunk rows.
        self.ocr_shadow = bool(ocr_cfg.get("shadow", False))
        self.ocr_risk = ocr_risk.RiskThresholds.from_config(ocr_cfg.get("risk"))
        self.ocr_max_candidates_per_run = int(ocr_cfg.get("max_candidates_per_run", 50))
        if self.ocr_max_candidates_per_run < 0:
            raise ValueError("source.ocr.max_candidates_per_run must be >= 0")
        self.ocr_shadow_log = str(
            ocr_cfg.get("shadow_log")
            or os.path.join(cfg.get("logs_dir", "logs"), "ocr_risk_shadow.jsonl")
        )
        # Per-ingest-run budget for risk candidates. Reset by ingest_new_pdfs so
        # a restart cannot accumulate spend across runs.
        self._ocr_candidates_used = 0
        # OCR text cache: OCR is expensive (~5s/page), so its output is stored
        # by the PDF's sha256. A re-ingest after a quality-gate quarantine then
        # retries only the gate, not the OCR pass. Delete a cache file to force
        # a fresh OCR run (e.g. after an OCR service/model upgrade). Defaults
        # to a subdirectory of the chunk cache dir so both live in the
        # instance's data area.
        self.ocr_cache_dir = str(
            ocr_cfg.get("cache_dir")
            or os.path.join(cfg.get("chunks_dir", "translate_chunks"), "ocr_cache")
        )
        # OCR quality gate (on by default when source.ocr is enabled): an
        # LLM judge inspects every OCR'd chunk for recognition errors
        # (confused look-alikes, broken words, garbage spans). The default
        # shape is Gemma4 alone in reject mode — the cheapest config that
        # still keeps unvetted OCR text out of the corpus; set
        # quality_gate.enabled: false to run OCR without the gate. Clean
        # chunks are kept; dirty ones are dropped and recorded. Judge
        # unreachable after retries -> the document is quarantined
        # (fail-closed): unvetted OCR text never enters the corpus.
        #
        # mode=reject: drop the dirty chunks.
        # mode=repair: one LLM repair attempt per dirty chunk (repairer ->
        #   math-span invariance check -> verifier re-judge); kept only when
        #   the repaired text is verified clean. Measured split: Gemma4
        #   judges (fast, best recall), optional DeepSeek second judge
        #   (OR-reject; catches the proper-name garbles Gemma misses), Qwen
        #   repairs and verifies (the only models that pass manual grading
        #   and catch fabricated names; see ocr_quality_gate docstring).
        #
        # Every gated chunk (kept or rejected) is persisted with its full
        # original OCR text + verdicts to the per-document store
        # (store_dir, default <chunks_dir>/ocr_store), so rejected OCR text
        # is never lost and can be completed later without re-OCR
        # (scripts/complete_rejected_chunks.py).
        qg_cfg = dict(ocr_cfg.get("quality_gate", {}) or {})
        # Default follows OCR: on when source.ocr is enabled (Gemma4 alone,
        # reject mode), off when it is not. Explicit `enabled` always wins.
        # (Shared with scripts/complete_rejected_chunks.py.)
        self.ocr_gate_enabled = resolve_gate_enabled(qg_cfg, self.ocr_enabled)
        self.ocr_gate_min_clean_ratio = float(qg_cfg.get("min_clean_ratio", 0.0))
        self.ocr_gate = None
        if self.ocr_gate_enabled:
            if not self.ocr_enabled:
                raise ValueError(
                    "source.ocr.quality_gate.enabled is true but "
                    "source.ocr.enabled is false"
                )
            gate_mode = str(qg_cfg.get("mode", "reject")).strip().lower()
            if gate_mode not in ("reject", "repair"):
                raise ValueError(
                    "source.ocr.quality_gate.mode must be 'reject' or "
                    f"'repair', got {gate_mode!r}"
                )
            llm_section = str(qg_cfg.get("config", "local_gemma"))
            judge2_name = str(qg_cfg.get("judge2_config", "")).strip()
            repair_name = str(qg_cfg.get("repair_config", "local_qwen")).strip()
            verify_name = str(qg_cfg.get("verify_config", "")).strip() or repair_name
            judge2_cfg = self._load_llm_section(judge2_name) if judge2_name else None
            repair_cfg = verify_cfg = None
            if gate_mode == "repair":
                repair_cfg = self._load_llm_section(repair_name)
                verify_cfg = self._load_llm_section(verify_name)
            self.ocr_gate = OcrQualityGate(
                self._load_llm_section(llm_section),
                workers=int(qg_cfg.get("workers", 8)),
                reject_log=str(qg_cfg.get("reject_log", "ocr_gate_rejects.jsonl")),
                mode=gate_mode,
                judge2_cfg=judge2_cfg,
                repair_cfg=repair_cfg,
                verify_cfg=verify_cfg,
                store_dir=_resolve_gate_store_dir(
                    qg_cfg, cfg.get("chunks_dir", "translate_chunks")
                ),
            )
        # Content-level duplicate detection. rel_path uniqueness alone let the
        # same PDF in under two names, producing duplicate corpora (20.9% of the
        # standards export) and, when the copies sat in different domain dirs,
        # identical text under conflicting domain labels.
        dup_cfg = dict(source_cfg.get("duplicate_detection", {}) or {})
        self.duplicate_detection = bool(dup_cfg.get("enabled", True))
        # Optional per-document subfield catalog (rel_path -> subfield string),
        # e.g. a provider book list. Listed documents carry the subfield on
        # their documents/chunks rows and, when
        # translate.include_domain_context is on, in every translation request.
        catalog_path = source_cfg.get("book_catalog")
        self.book_catalog = {}
        if catalog_path:
            self.book_catalog = self._load_book_catalog(str(catalog_path))
            logger.info(
                f"Book catalog loaded: {len(self.book_catalog)} subfield "
                f"entr(y/ies) from {catalog_path}"
            )
        self.domain_dirs = dict(source_cfg.get("domain_dirs", {}))
        if not self.domain_dirs:
            raise ValueError("source.domain_dirs must map directory names to domains")
        self.source_language = str(
            cfg.get("source_language", "")
            or (cfg.get("translate", {}) or {}).get("source_language", "")
            or "en"
        ).strip().lower()
        self._block_gate = None
        self._section_gate_cfg = None
        # Section boundaries are needed on both Chinese extraction paths.
        if self.extractor != "plain" or self.fallback_enabled or self.source_language in pp.ZH_SOURCE_ALIASES:
            self._block_gate, self._section_gate_cfg = self._build_chunk_gates(cfg)
        if self._section_gate_cfg is not None and pp.is_enabled(
            self._section_gate_cfg, "filters.foreign_language_filter"
        ):
            if self.extractor == "plain":
                self.extractor_options["include_block_starts"] = True
            if self.fallback_backend == "plain":
                self.fallback_options["include_block_starts"] = True
        self.min_doc_cyrillic_ratio = float(
            source_cfg.get("min_doc_cyrillic_ratio", 0.15)
        )
        # Chinese document-level gate: require a Han share, and reject a
        # kana-heavy (Japanese) document. See pp.source_document_language_reason.
        self.min_doc_han_ratio = float(source_cfg.get("min_doc_han_ratio", 0.15))
        self.max_doc_kana_share = float(
            source_cfg.get("max_doc_kana_share", 0.20)
        )
        # French document-level gate: a Latin-script floor rejects non-Latin
        # documents before lingua, whose candidate list has no answer for them.
        self.min_doc_latin_ratio = float(
            source_cfg.get("min_doc_latin_ratio", 0.15)
        )
        # Optional extraction-junk cleanup: some PDFs map a running header to a
        # repeated arbitrary glyph (e.g. 櫁櫁櫁…), which makes every paragraph
        # containing it fail the repeated-character gate. Opt-in per instance
        # because it changes chunk text (and therefore hashes) for sources that
        # already work; the default keeps every existing pipeline byte-identical.
        glyph_cfg = dict(source_cfg.get("repeated_glyph_cleanup", {}) or {})
        self.glyph_cleanup_enabled = bool(glyph_cfg.get("enabled", False))
        self.glyph_cleanup_min_run = int(glyph_cfg.get("min_run", 8))
        if self.glyph_cleanup_min_run < 2:
            raise ValueError(
                "source.repeated_glyph_cleanup.min_run must be at least 2"
            )
        # Ingestion normalization (roadmap phase 1). Reflows the hard-wrapped
        # PDF text *before* the language check, the chunker, the gate and the
        # translator, so all four see the text the served CSV used to get only
        # after `canonicalize_row`. Off by default: re-ingest changes chunk
        # hashes, so an existing corpus is only touched by an explicit decision.
        # The reflow switches live in the preprocess gate config (the same file
        # the approver's source_gate reads); `source.normalize.config` overrides
        # it for an instance that keeps a different copy.
        normalize_cfg = dict(source_cfg.get("normalize", {}) or {})
        self.normalize_enabled = bool(normalize_cfg.get("enabled", False))
        self.normalize_cfg: dict = {}
        approval_cfg = dict(cfg.get("approval", {}) or {})
        gate_section = dict(approval_cfg.get("source_gate", {}) or {})
        self.normalize_metrics_log = str(
            normalize_cfg.get("metrics_log")
            or os.path.join(cfg.get("logs_dir", "logs"), "normalize_metrics.jsonl")
        )
        if self.normalize_enabled:
            normalize_path = str(
                normalize_cfg.get("config")
                or gate_section.get("config", "preprocess_translations.yaml")
            )
            try:
                self.normalize_cfg = pp.load_config(normalize_path)
            except FileNotFoundError as e:
                raise ValueError(
                    "source.normalize.enabled is true but its config file was "
                    f"not found: {normalize_path}"
                ) from e
        self.chunks_dir = cfg.get("chunks_dir", "translate_chunks")
        self.max_chars = cfg["max_chars"]
        self.split_workers = max(1, int(cfg.get("split_workers", os.cpu_count() or 4)))
        os.makedirs(self.chunks_dir, exist_ok=True)
        self._warned_unknown_dirs = set()
        ocr_state = (
            f"{self.ocr_base_url} mode={self.ocr_mode}"
            + (" shadow" if self.ocr_shadow else "")
            + f" (per-line timeout {self.ocr_timeout_seconds:.0f}s)"
            if self.ocr_enabled
            else f"disabled (mode={self.ocr_mode})"
        )
        gate_state = (
            f"quality_gate={self.ocr_gate.description} (min_clean_ratio="
            f"{self.ocr_gate_min_clean_ratio:.2f})"
            if self.ocr_gate is not None
            else "quality_gate=off"
        )
        glyph_state = (
            f"on (min_run={self.glyph_cleanup_min_run})"
            if self.glyph_cleanup_enabled
            else "off"
        )
        normalize_state = (
            f"on (metrics_log={self.normalize_metrics_log})"
            if self.normalize_enabled
            else "off"
        )
        logger.info(
            f"PDF ingester initialized: root={self.input_root}, "
            f"{len(self.domain_dirs)} domain dir(s), extractor={self.extractor}, "
            f"ocr={ocr_state}, {gate_state}, glyph_cleanup={glyph_state}, "
            f"normalize={normalize_state}, split_workers={self.split_workers}"
        )

    def _build_chunk_gates(self, cfg):
        """Load a single gate config for both block packing and section breaks."""
        approval_gate = cfg.get("approval", {}).get("source_gate", {}) or {}
        gate_cfg_path = approval_gate.get("config", "preprocess_translations.yaml")
        math_cfg = cfg.get("math_protection", {})
        math_enabled = bool(math_cfg.get("enabled", False)) if isinstance(
            math_cfg, dict
        ) else False
        try:
            gate_config = pp.load_config(gate_cfg_path)
        except FileNotFoundError:
            logger.warning(
                f"Gate config '{gate_cfg_path}' not found; splitting without gate hints"
            )
            return None, None
        # The shared gate config does not know the pipeline source language;
        # without this the script check falls back to its en/ru heuristic and
        # isolates every Chinese/French block (huge chunk explosion). Chinese
        # and French need the override: injecting it for en/ru would change
        # Markdown packing (chunk indices/hashes) for sources that already
        # work, and the Russian books instance extracts Markdown by default.
        # Section breaks stay Chinese-only: they split references/abstracts and
        # are not needed to make French packing correct.
        src_lang = str(
            cfg.get("source_language")
            or (cfg.get("translate") or {}).get("source_language")
            or ""
        ).strip().lower()
        section_gate_cfg = None
        if src_lang in pp.ZH_SOURCE_ALIASES or src_lang in pp.FR_SOURCE_ALIASES:
            gate_config["source_language"] = src_lang
        if src_lang in pp.ZH_SOURCE_ALIASES and approval_gate.get("enabled", True):
            section_gate_cfg = gate_config
        block_gate = partial(
            source_gate_reason, cfg=gate_config, math_protection_enabled=math_enabled
        )
        return block_gate, section_gate_cfg

    def _split_markdown(
        self, text: str, page_starts: tuple[int, ...] = ()
    ) -> tuple[list[str], list[tuple[int, int]]]:
        pack = partial(
            split_markdown_into_chunks,
            max_chars=self.max_chars,
            block_gate=self._block_gate,
            source_language=self.source_language,
        )
        return self._split_with_sections(text, pack, page_starts)

    def _split_with_sections(
        self, text: str, split: Callable[[str], list[str]], page_starts: tuple[int, ...],
        *, block_starts: tuple[int, ...] = (),
    ) -> tuple[list[str], list[tuple[int, int]]]:
        cfg = self._section_gate_cfg
        if cfg is None:
            return split(text), []
        sections = pp.reference_sections(text, cfg, page_starts=page_starts)
        sections.extend(
            pp.foreign_abstract_sections(text, cfg, block_starts=block_starts or page_starts)
        )
        if not sections:
            return split(text), []
        chunks = []
        split_sections = []
        cursor = 0
        for start, stop in sorted(sections):
            if start < cursor:
                continue  # Already covered by a section beginning earlier.
            chunks.extend(split(text[cursor:start]))
            first_chunk = len(chunks)
            # Keep the section separate from prose. If it needs multiple
            # chunks, keep contiguous slices so approval can rejoin it exactly.
            chunks.extend(split_contiguous(text, start, stop, self.max_chars))
            if len(chunks) > first_chunk + 1:
                split_sections.append((first_chunk, len(chunks)))
            cursor = stop
        chunks.extend(split(text[cursor:]))
        return chunks, split_sections

    def _load_llm_section(self, name):
        """Load a named LLM section from config.yaml (same convention as the
        approver's LLM approval: a top-level section holding base_url, model,
        api_key_env, timeout, max_retries, optional proxy). The file read keeps
        the constructor signature unchanged; tests monkeypatch this method."""
        import yaml

        with open("config.yaml", "r", encoding="utf-8") as f:
            full_cfg = yaml.safe_load(f)
        llm_cfg = full_cfg.get(name, {})
        if not llm_cfg:
            raise ValueError(f"LLM section '{name}' not found in config.yaml")
        return llm_cfg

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
                except (BrokenProcessPool, RuntimeError) as e:
                    logger.error(f"Process pool broken or unusable ({e}); recreating pool")
                    try:
                        executor.shutdown(wait=False)
                    except Exception:
                        pass
                    executor = self._make_executor()
                    n = 0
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
        # Risk-mode budget is per run, not per worker lifetime: a restart or a
        # long-lived scheduler entry must not accumulate OCR spend.
        self._ocr_candidates_used = 0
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
                    if _is_executor_lifecycle_error(ex, e):
                        raise
                    logger.error(f"Failed to ingest {rel_path}: {e}")
                    try:
                        self._quarantine(
                            rel_path,
                            sha256_file(abs_path),
                            domain,
                            None,
                            f"unexpected_ingest_error: {e}",
                            subfield=self.book_catalog.get(rel_path),
                        )
                    except Exception as q_err:
                        logger.error(f"Failed to quarantine {rel_path}: {q_err}")
        finally:
            if own_executor:
                ex.shutdown()
        return ingested

    def _ocr_extract(self, abs_path, sha):
        """Run the configured dots.ocr service over the whole PDF.

        The result is cached under ocr_cache_dir keyed by the PDF's sha256, so
        a re-ingest of the same file (e.g. after a quality-gate quarantine)
        skips the expensive OCR pass entirely. A cache read failure is logged
        and the OCR is simply re-run.

        Returns (full_text, page_count). Raises OcrError on any service or
        transport failure; the caller quarantines the document in that case.
        """
        cache_file = os.path.join(self.ocr_cache_dir, f"{sha}.ocr.json")
        if os.path.exists(cache_file):
            try:
                with open(cache_file, "r", encoding="utf-8") as f:
                    cached = json.load(f)
                text, pages = str(cached["text"]), int(cached["pages"])
                logger.info(
                    f"OCR cache hit for {os.path.basename(abs_path)}: "
                    f"{pages} pages"
                )
                return text, pages
            except Exception as e:
                logger.warning(f"OCR cache unreadable for {sha}: {e}; re-running OCR")
        text, pages = ocr_pdf(
            abs_path,
            base_url=self.ocr_base_url,
            timeout_seconds=self.ocr_timeout_seconds,
        )
        try:
            os.makedirs(self.ocr_cache_dir, exist_ok=True)
            tmp_file = cache_file + ".tmp"
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(
                    {"sha256": sha, "pages": pages, "text": text},
                    f,
                    ensure_ascii=False,
                )
            os.replace(tmp_file, cache_file)
        except Exception as e:
            logger.warning(f"Could not write OCR cache {cache_file}: {e}")
        return text, pages

    def _try_ocr(self, rel_path, abs_path, sha):
        """Run/cache OCR and clean the result.

        Returns ``(text, error)``. The error string is for the log and the
        quarantine suffix only; the caller decides whether a failure is a
        quarantine (thin_text) or a vote for the digital arm (risk).
        """
        t0 = time.monotonic()
        try:
            text, pages = self._ocr_extract(abs_path, sha)
        except OcrError as e:
            logger.warning(f"OCR failed for {rel_path}: {e}")
            return None, str(e)
        logger.info(
            f"OCR finished for {rel_path}: {pages} pages in "
            f"{time.monotonic() - t0:.0f}s"
        )
        return self._clean_extracted_text(text, rel_path), None

    def _normalize_arm(
        self, text, *, ocr, page_starts, block_starts, is_markdown
    ):
        """Phase-1 normalization for one arm.

        OCR text is plain text and has no page offsets of its own, so it is
        normalized as a single document (the exported offsets would describe
        the digital page layout, not the OCR blocks). Returns
        ``(text, page_starts, block_starts, metrics)``; metrics are None when
        normalization is off.
        """
        if not self.normalize_enabled:
            return (
                text,
                () if ocr else page_starts,
                () if ocr else block_starts,
                None,
            )
        normalized = pp.normalize_document_text(
            text,
            self.normalize_cfg,
            page_starts=() if ocr else page_starts,
            page_joiner="" if (not ocr and is_markdown) else "\n\n",
        )
        # Reflow rewrites the line structure the extractor's block offsets
        # describe, so the old offsets no longer point at block starts. The
        # abstract section detector treats a blank line as its first end
        # boundary, which is the boundary reflow preserves.
        return normalized.text, normalized.page_starts, (), dict(normalized.metrics)

    def _split_plain(self, text, executor):
        if not text.strip():
            return []
        return executor.submit(
            split_into_chunks, text, self.max_chars, self.source_language
        ).result()

    def _split_arm(
        self, text, executor, *, ocr, page_starts, block_starts, is_markdown
    ):
        """Split one arm's text. Never mixes the OCR and digital splitters."""
        if ocr:
            # The OCR quality gate may reorder or drop chunks, so OCR text
            # always takes the plain (pysbd) path.
            return self._split_plain(text, executor), []
        if is_markdown:
            return self._split_markdown(text, page_starts)
        return self._split_with_sections(
            text,
            lambda value: self._split_plain(value, executor),
            page_starts,
            block_starts=block_starts,
        )

    def _split_or_quarantine(
        self,
        rel_path,
        sha,
        domain,
        page_count,
        subfield,
        text,
        executor,
        *,
        ocr,
        page_starts,
        block_starts,
        is_markdown,
    ):
        """Split or quarantine the document; ``None`` means already handled."""
        try:
            return self._split_arm(
                text,
                executor,
                ocr=ocr,
                page_starts=page_starts,
                block_starts=block_starts,
                is_markdown=is_markdown,
            )
        except Exception as e:
            if _is_executor_lifecycle_error(executor, e):
                raise
            self._quarantine(
                rel_path, sha, domain, page_count, f"split_error: {e}",
                subfield=subfield,
            )
            return None

    def _language_reason(self, text):
        return pp.source_document_language_reason(
            text,
            self.source_language,
            min_doc_cyrillic_ratio=self.min_doc_cyrillic_ratio,
            min_doc_han_ratio=self.min_doc_han_ratio,
            max_doc_kana_share=self.max_doc_kana_share,
            min_doc_latin_ratio=self.min_doc_latin_ratio,
        )

    def _gate_ocr_chunks(self, rel_path, sha, chunks):
        """Run the OCR quality gate over one arm's chunks.

        Returns ``(kept_chunks, failure_reason)``. ``failure_reason`` is None
        when the arm survived; a string means the arm must not enter the corpus
        (thin_text quarantines, risk falls back to the digital arm). The reason
        strings are the legacy quarantine reasons, unchanged.
        """
        pre_gate_count = len(chunks)
        kept, records, gate_error = self.ocr_gate.process_chunks(rel_path, sha, chunks)
        if gate_error is not None:
            return None, f"ocr_quality_gate_unavailable: {gate_error[:200]}"
        rejected = [r for r in records if r["status"] == "rejected"]
        if rejected:
            logger.info(
                f"OCR quality gate {rel_path} [{self.ocr_gate.mode}]: "
                f"{len(rejected)}/{pre_gate_count} chunk(s) rejected "
                f"(log {self.ocr_gate.reject_log}, "
                f"store {self.ocr_gate.store_file(sha)})"
            )
        if (
            self.ocr_gate_min_clean_ratio > 0
            and pre_gate_count > 0
            and len(kept) / pre_gate_count < self.ocr_gate_min_clean_ratio
        ):
            ratio = len(kept) / pre_gate_count
            return (
                None,
                f"ocr_quality_gate (clean ratio {ratio:.2f} < "
                f"{self.ocr_gate_min_clean_ratio:.2f})",
            )
        if not kept:
            return None, "ocr_quality_gate_rejected_all"
        return kept, None

    def _gate_stats(self, chunks):
        """Deterministic source-gate pass/reject counts for a shadow record."""
        if self._block_gate is None:
            return {}
        reasons = Counter(self._block_gate(chunk) for chunk in chunks)
        passed = reasons.pop(None, 0)
        return {
            "gate_pass": passed,
            "gate_reject": sum(reasons.values()),
            "gate_reasons": dict(reasons.most_common()),
        }

    def _prepare_risk_ocr(self, rel_path, sha, ocr_text, executor):
        """Build the candidate OCR arm: normalize, check, split and gate it.

        Returns ``(arm_info, failure_reason)``. ``arm_info`` is None when the
        arm must not replace digital; no exception from OCR text handling is
        allowed to quarantine a document that has usable digital text.
        """
        text, page_starts, block_starts, metrics = self._normalize_arm(
            ocr_text,
            ocr=True,
            page_starts=(),
            block_starts=(),
            is_markdown=False,
        )
        language_reason = self._language_reason(text)
        if language_reason:
            return None, f"ocr_arm_language: {language_reason}"
        try:
            chunks, _ = self._split_arm(
                text,
                executor,
                ocr=True,
                page_starts=page_starts,
                block_starts=block_starts,
                is_markdown=False,
            )
        except Exception as e:
            if _is_executor_lifecycle_error(executor, e):
                raise
            return None, f"ocr_arm_split_error: {e}"
        if self.ocr_gate is not None:
            kept, failure = self._gate_ocr_chunks(rel_path, sha, chunks)
            if failure is not None:
                return None, failure
            chunks = kept
        return (
            {
                "text": text,
                "page_starts": page_starts,
                "block_starts": block_starts,
                "metrics": metrics,
                "chunks": chunks,
            },
            None,
        )

    def _shadow_ocr_stats(self, rel_path, sha, ocr_text, executor):
        """Measure the OCR arm for the shadow log without touching the corpus."""
        stats: dict[str, Any] = {"status": "ok"}
        try:
            text, page_starts, block_starts, metrics = self._normalize_arm(
                ocr_text,
                ocr=True,
                page_starts=(),
                block_starts=(),
                is_markdown=False,
            )
            stats["chars"] = len(text)
            stats["normalized_metrics"] = metrics
            chunks, _ = self._split_arm(
                text,
                executor,
                ocr=True,
                page_starts=page_starts,
                block_starts=block_starts,
                is_markdown=False,
            )
            stats["chunks"] = len(chunks)
            stats.update(self._gate_stats(chunks))
            if self.ocr_gate is not None:
                kept, failure = self._gate_ocr_chunks(rel_path, sha, chunks)
                stats["quality_gate"] = {
                    "kept": None if kept is None else len(kept),
                    "rejected": (
                        None if kept is None else len(chunks) - len(kept)
                    ),
                    "failure": failure,
                }
                if failure is not None:
                    stats["status"] = "quality_gate_failed"
        except Exception as e:
            if _is_executor_lifecycle_error(executor, e):
                raise
            stats["status"] = "error"
            stats["error"] = str(e)
        return stats

    def _run_shadow(
        self,
        rel_path,
        abs_path,
        sha,
        domain,
        page_count,
        digital_text,
        digital_chunks,
        decision,
        selected,
        executor,
    ):
        """Measure the OCR arm for a risk candidate and keep digital.

        Writes one comparison record: trigger metrics, both arms' chunk counts
        and deterministic gate pass rates, and the OCR quality gate's verdict.
        Never raises into the corpus path: an OCR/gate/split failure is a
        recorded status, because the digital arm is already safe.
        """
        arms: dict[str, dict] = {
            "digital": {
                "chars": len(digital_text),
                "chunks": len(digital_chunks),
                **self._gate_stats(digital_chunks),
            }
        }
        record = {
            "ts": datetime.now(UTC).isoformat(timespec="seconds"),
            "rel_path": rel_path,
            "sha256": sha,
            "domain": domain,
            "page_count": page_count,
            "mode": self.ocr_mode,
            "shadow": True,
            "trigger": (
                decision.as_record()
                if decision is not None
                else {"selected": selected, "reasons": [], "metrics": {}}
            ),
            "budget_exhausted": False,
            "arms": arms,
            "chosen": "digital",
        }
        if not selected:
            self._write_shadow_record(record)
            return record
        if self._ocr_candidates_used >= self.ocr_max_candidates_per_run:
            record["budget_exhausted"] = True
            arms["ocr"] = {"status": "skipped_budget"}
            self._write_shadow_record(record)
            return record

        self._ocr_candidates_used += 1
        ocr_text, ocr_error = self._try_ocr(rel_path, abs_path, sha)
        if ocr_text is None:
            arms["ocr"] = {"status": "error", "error": ocr_error}
        elif len(ocr_text.strip()) < self.min_chars_per_page * max(page_count, 1):
            arms["ocr"] = {"status": "low_text", "raw_chars": len(ocr_text)}
        else:
            ocr_arm = {"status": "ok", "raw_chars": len(ocr_text)}
            ocr_arm.update(
                self._shadow_ocr_stats(rel_path, sha, ocr_text, executor)
            )
            arms["ocr"] = ocr_arm
        self._write_shadow_record(record)
        return record

    def _write_shadow_record(self, record):
        try:
            directory = os.path.dirname(self.ocr_shadow_log)
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(self.ocr_shadow_log, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as e:
            logger.warning(
                f"Could not write OCR shadow record {self.ocr_shadow_log}: {e}"
            )

    def _active_duplicate(self, sha):
        """Return an ACTIVE document with this content hash, or None.

        Quarantined rows are deliberately excluded: a quarantine record must not
        shadow a later file, and two quarantined copies are not each other's
        duplicate.
        """
        with self.db.get_session() as session:
            return (
                session.query(Document)
                .filter(Document.sha256 == sha, Document.status == DocumentStatus.ACTIVE)
                .first()
            )

    def _clean_extracted_text(self, text, rel_path):
        """Apply the opt-in repeated-glyph cleanup to extracted/OCR text."""
        if not self.glyph_cleanup_enabled or not text:
            return text
        cleaned = strip_repeated_glyph_runs(text, self.glyph_cleanup_min_run)
        removed = len(text) - len(cleaned)
        if removed:
            logger.info(
                f"Removed {removed} repeated-glyph char(s) from {rel_path}"
            )
        return cleaned

    def _extract_with_fallback(self, abs_path):
        """Extract, re-extracting with the fallback backend if output is shredded.

        Returns (result, explosion_ratio, fallback_ran). Raises only if the
        PRIMARY extraction fails; a fallback backend that is missing or broken
        (optional dependency) is logged and the primary result is kept, so
        ingestion never aborts on it.

        `fallback_ran` is False when the fallback was disabled or could not run.
        Only a fallback that actually ran and still produced shredded text proves
        a document unrecoverable, so quarantine keys off this rather than the
        ratio alone -- otherwise a missing optional dependency would silently
        quarantine every standards PDF.
        """
        result = extract_document(abs_path, self.extractor, self.extractor_options)
        explosion = glyph_explosion_ratio(result.text)
        if not self.fallback_enabled or explosion < self.max_doc_explosion:
            return result, explosion, False

        logger.warning(
            f"Extraction looks glyph-exploded (ratio={explosion:.3f} >= "
            f"{self.max_doc_explosion}) via '{self.extractor}'; retrying with "
            f"'{self.fallback_backend}'"
        )
        try:
            alt = extract_document(abs_path, self.fallback_backend, self.fallback_options)
        except Exception as e:
            logger.error(
                f"Fallback backend '{self.fallback_backend}' unavailable ({e}); "
                f"keeping '{self.extractor}' output"
            )
            return result, explosion, False

        alt_explosion = glyph_explosion_ratio(alt.text)
        if alt_explosion < explosion:
            logger.info(
                f"Fallback '{self.fallback_backend}' recovered the text "
                f"(explosion {explosion:.3f} -> {alt_explosion:.3f})"
            )
            return alt, alt_explosion, True
        logger.warning(
            f"Fallback '{self.fallback_backend}' did not improve extraction "
            f"(explosion {explosion:.3f} -> {alt_explosion:.3f}); keeping primary"
        )
        return result, explosion, True

    def _ingest_one(self, rel_path, abs_path, domain, executor):
        logger.info(f"Ingesting PDF: {rel_path} (domain={domain})")
        sha = sha256_file(abs_path)
        subfield = self.book_catalog.get(rel_path)

        if self.duplicate_detection:
            existing = self._active_duplicate(sha)
            if existing is not None:
                self._quarantine(
                    rel_path,
                    sha,
                    domain,
                    None,
                    f"duplicate_sha256: already ingested as document "
                    f"{existing.id} ({existing.rel_path})",
                    subfield=subfield,
                )
                return

        try:
            result, explosion, fallback_ran = self._extract_with_fallback(abs_path)
        except Exception as e:
            self._quarantine(
                rel_path, sha, domain, None, f"extraction_error: {e}",
                subfield=subfield,
            )
            return

        if (
            fallback_ran
            and explosion >= self.max_doc_explosion
            and self.quarantine_when_unresolved
        ):
            # Every backend shredded it: the PDF has no recoverable text layer.
            # Translating it would only reproduce the untranslated-passthrough
            # rows this rule exists to prevent.
            self._quarantine(
                rel_path,
                sha,
                domain,
                result.page_count,
                f"extraction_exploded (ratio={explosion:.3f})",
                subfield=subfield,
            )
            return

        full_text, page_count = result.text, result.page_count
        full_text = self._clean_extracted_text(full_text, rel_path)
        text_len = len(full_text.strip())
        ocr_used = False
        thin_text = (
            page_count == 0 or text_len < self.min_chars_per_page * max(page_count, 1)
        )
        if thin_text:
            # Scanned / no text layer. With source.ocr enabled, try the OCR
            # service before quarantining. A 0-page PDF has nothing to
            # render, so OCR is skipped for it. This path stays fail-closed in
            # every mode: a thin document has no usable digital arm to fall
            # back to, so an OCR failure is a quarantine, not a vote.
            ocr_text = None
            ocr_error = None
            if self.ocr_enabled and page_count > 0:
                ocr_text, ocr_error = self._try_ocr(rel_path, abs_path, sha)
            if ocr_text is not None:
                ocr_len = len(ocr_text.strip())
                if ocr_len >= self.min_chars_per_page * page_count:
                    logger.info(
                        f"OCR recovered {rel_path}: {ocr_len} chars over "
                        f"{page_count} pages (embedded layer had {text_len})"
                    )
                    full_text, text_len = ocr_text, ocr_len
                    ocr_used = True
                else:
                    self._quarantine(
                        rel_path,
                        sha,
                        domain,
                        page_count,
                        f"no_text_layer ({text_len} chars over {page_count} "
                        f"pages; ocr_low_text {ocr_len} chars)",
                        subfield=subfield,
                    )
                    return
            else:
                reason = f"no_text_layer ({text_len} chars over {page_count} pages)"
                if ocr_error:
                    reason += f" [ocr_failed: {ocr_error[:200]}]"
                self._quarantine(rel_path, sha, domain, page_count, reason, subfield=subfield)
                return

        # Phase 1: the text every downstream stage sees is the text the export
        # cleaner used to produce only after chunking, gating and translation.
        # Runs after the thin-text/OCR decision and before the document
        # language check and the split. Config off by default.
        page_starts = result.page_starts
        block_starts = result.block_starts
        normalize_metrics: dict | None = None
        risk_decision = None
        risk_record: dict | None = None
        chunks: list[str] = []
        split_sections: list[tuple[int, int]] | None = None

        if thin_text:
            full_text, page_starts, block_starts, normalize_metrics = (
                self._normalize_arm(
                    full_text,
                    ocr=True,
                    page_starts=page_starts,
                    block_starts=block_starts,
                    is_markdown=False,
                )
            )
            language_reason = self._language_reason(full_text)
            if language_reason:
                self._quarantine(
                    rel_path, sha, domain, page_count, language_reason,
                    subfield=subfield,
                )
                return
            split = self._split_or_quarantine(
                rel_path, sha, domain, page_count, subfield, full_text, executor,
                ocr=True, page_starts=page_starts, block_starts=block_starts,
                is_markdown=False,
            )
            if split is None:
                return
            chunks, split_sections = split
            if self.ocr_gate is not None:
                # Legacy fail-closed: a thin document has no digital arm to
                # fall back to, so a gate failure quarantines.
                kept, failure = self._gate_ocr_chunks(rel_path, sha, chunks)
                if failure is not None:
                    self._quarantine(
                        rel_path, sha, domain, page_count, failure,
                        subfield=subfield,
                    )
                    return
                chunks = kept
        else:
            # Digital arm normalization. The trigger reads this text, not the
            # raw extraction: phase 1 is what removes the line-break artefact
            # OCR used to compensate for.
            full_text, page_starts, block_starts, normalize_metrics = (
                self._normalize_arm(
                    full_text,
                    ocr=False,
                    page_starts=page_starts,
                    block_starts=block_starts,
                    is_markdown=result.is_markdown,
                )
            )
            digital_text, digital_page_starts, digital_block_starts = (
                full_text, page_starts, block_starts
            )
            digital_metrics = normalize_metrics
            language_reason = self._language_reason(full_text)
            if language_reason:
                self._quarantine(
                    rel_path, sha, domain, page_count, language_reason,
                    subfield=subfield,
                )
                return

            use_risk = self.ocr_enabled and self.ocr_mode in ("risk", "all")
            selected = False
            if use_risk:
                risk_decision = ocr_risk.decide(
                    full_text,
                    page_count,
                    self.max_chars,
                    self.ocr_risk,
                    self.source_language,
                )
                selected = self.ocr_mode == "all" or risk_decision.selected

            if use_risk and selected and not self.ocr_shadow:
                # Try the OCR arm first: the whole document moves to it or
                # stays digital, never a per-chunk mix.
                risk_fallback_reason = None
                if self._ocr_candidates_used >= self.ocr_max_candidates_per_run:
                    risk_fallback_reason = "budget_exhausted"
                else:
                    self._ocr_candidates_used += 1
                    ocr_text, ocr_error = self._try_ocr(rel_path, abs_path, sha)
                    if ocr_text is None:
                        risk_fallback_reason = (
                            f"ocr_failed: {(ocr_error or '')[:200]}"
                        )
                    elif len(ocr_text.strip()) < self.min_chars_per_page * max(
                        page_count, 1
                    ):
                        risk_fallback_reason = "ocr_low_text"
                    else:
                        arm_info, failure = self._prepare_risk_ocr(
                            rel_path, sha, ocr_text, executor
                        )
                        if arm_info is None:
                            risk_fallback_reason = failure or "ocr_arm_rejected"
                        else:
                            chunks = arm_info["chunks"]
                            full_text = arm_info["text"]
                            page_starts = arm_info["page_starts"]
                            block_starts = arm_info["block_starts"]
                            normalize_metrics = arm_info["metrics"]
                            ocr_used = True
                if chunks:
                    risk_record = {
                        "trigger": risk_decision.as_record(),
                        "shadow": False,
                        "chosen": "ocr",
                    }
                else:
                    logger.info(
                        f"OCR risk {rel_path}: staying digital "
                        f"({risk_fallback_reason})"
                    )
                    full_text = digital_text
                    page_starts = digital_page_starts
                    block_starts = digital_block_starts
                    normalize_metrics = digital_metrics
                    ocr_used = False
                    risk_record = {
                        "trigger": risk_decision.as_record(),
                        "shadow": False,
                        "chosen": "digital",
                        "fallback_reason": risk_fallback_reason,
                    }
                    split = self._split_or_quarantine(
                        rel_path, sha, domain, page_count, subfield,
                        full_text, executor,
                        ocr=False, page_starts=page_starts,
                        block_starts=block_starts,
                        is_markdown=result.is_markdown,
                    )
                    if split is None:
                        return
                    chunks, split_sections = split
            else:
                # Digital corpus path: no trigger, mode thin_text, or shadow
                # mode (which keeps this arm and measures the other).
                split = self._split_or_quarantine(
                    rel_path, sha, domain, page_count, subfield, full_text,
                    executor,
                    ocr=False, page_starts=page_starts,
                    block_starts=block_starts,
                    is_markdown=result.is_markdown,
                )
                if split is None:
                    return
                chunks, split_sections = split
                if use_risk and self.ocr_shadow:
                    risk_record = self._run_shadow(
                        rel_path,
                        abs_path,
                        sha,
                        domain,
                        page_count,
                        digital_text,
                        chunks,
                        risk_decision,
                        selected,
                        executor,
                    )
                    # Shadow never changes the corpus.
                    ocr_used = False

        if not chunks:
            self._quarantine(
                rel_path, sha, domain, page_count,
                "no_chunks_after_split",
                subfield=subfield,
            )
            return

        with self.db.get_session() as session:
            doc = Document(
                rel_path=rel_path,
                sha256=sha,
                domain=domain,
                subfield=subfield,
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
            cache_record: dict[str, Any] = {"corpus_id": str(doc.id), "chunks": chunks}
            if split_sections is not None and self._section_gate_cfg is not None:
                cache_record["split_sections"] = split_sections
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(json.dumps(cache_record, ensure_ascii=False) + "\n")
            os.replace(tmp, cache_file)

            session.bulk_save_objects(
                [
                    Chunk(
                        document_id=doc.id,
                        chunk_idx=idx,
                        domain=domain,
                        subfield=subfield,
                        status=ChunkStatus.PENDING,
                        attempts=0,
                        source_hash=en_dedup_hash(chunks[idx]),
                    )
                    for idx in range(len(chunks))
                ]
            )
            session.commit()

        if normalize_metrics is not None:
            self._record_normalize_metrics(
                rel_path, sha, domain, page_count, ocr_used, chunks,
                normalize_metrics, ocr_risk=risk_record,
            )

        logger.info(
            f"Ingested {rel_path}: {page_count} pages -> {len(chunks)} chunk(s)"
        )

    def _record_normalize_metrics(
        self, rel_path, sha, domain, page_count, ocr_used, chunks, metrics,
        *, ocr_risk=None,
    ):
        """Append the per-document normalization record to the sidecar log.

        Phase 3's OCR trigger reads the same normalizer output, so the
        decision and any fallback are recorded here instead of being
        recomputed from chunk text later. A write failure never fails the
        ingest: the document is already committed, and the log is diagnostic.
        """
        record = {
            "ts": datetime.now(UTC).isoformat(timespec="seconds"),
            "rel_path": rel_path,
            "sha256": sha,
            "domain": domain,
            "page_count": page_count,
            "ocr_used": ocr_used,
            **metrics,
            "chunks": len(chunks),
            "chunks_at_cap": sum(1 for chunk in chunks if len(chunk) >= self.max_chars),
            # Survival check: a running head that still repeats across chunks is
            # the residue the export filters will see.
            "repeated_headers_in_chunks": len(
                pp.repeated_header_lines(chunks, cfg=self.normalize_cfg)
            ),
        }
        if ocr_risk is not None:
            record["ocr_risk"] = ocr_risk
        try:
            directory = os.path.dirname(self.normalize_metrics_log)
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(self.normalize_metrics_log, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as e:
            logger.warning(
                f"Could not write normalization metrics "
                f"{self.normalize_metrics_log}: {e}"
            )

    @staticmethod
    def _load_book_catalog(path):
        """Load the rel_path -> subfield catalog JSON (source.book_catalog).

        A configured path must exist and parse; a typo should fail loudly
        rather than silently drop every subfield. Values must be non-empty
        strings (null/empty entries mean "no subfield" and are skipped).
        """
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            raise ValueError(f"source.book_catalog file not found: {path}")
        except json.JSONDecodeError as e:
            raise ValueError(f"source.book_catalog is not valid JSON ({path}): {e}")
        if not isinstance(data, dict):
            raise ValueError(
                "source.book_catalog must be a JSON object mapping rel_path "
                "to subfield"
            )
        catalog = {}
        for rel, sub in data.items():
            if sub is None:
                continue
            if not isinstance(sub, str) or not sub.strip():
                raise ValueError(
                    f"source.book_catalog: subfield for {rel!r} must be a "
                    "non-empty string"
                )
            catalog[str(rel)] = sub.strip()
        return catalog

    def _quarantine(self, rel_path, sha, domain, page_count, reason, subfield=None):
        logger.warning(f"Quarantining {rel_path}: {reason}")
        with self.db.get_session() as session:
            session.add(
                Document(
                    rel_path=rel_path,
                    sha256=sha,
                    domain=domain,
                    subfield=subfield,
                    status=DocumentStatus.QUARANTINED,
                    quarantine_reason=reason[:500],
                    page_count=page_count,
                )
            )
            session.commit()
