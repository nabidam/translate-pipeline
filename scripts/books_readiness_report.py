#!/usr/bin/env python3
"""Read-only readiness report for a books PDF corpus.

Answers one question: *would this pipeline ingest these PDFs and would the
source gate keep anything useful?* It replays the real ingest + approve path
against a directory tree of PDFs and reports what would happen — without a
database, without the chunk cache, without translation, without submission.

It reuses the production code paths verbatim so the measurement matches what
`pdf_ingester.PdfIngesterWorker._ingest_one` + `worker_approver` would do:

  * directory -> domain mapping from ``source.domain_dirs`` (unmapped dirs are
    reported, exactly as the ingester skips them),
  * content sha256 and ``source.duplicate_detection``,
  * ``extractors.extract`` with the configured backend and the
    ``source.extraction_fallback`` glyph-explosion retry,
  * the ``min_chars_per_page`` no-text-layer quarantine,
  * ``translate_text.split_into_chunks`` / ``split_markdown_into_chunks`` with
    the same gate-aware packing the ingester uses,
  * ``source_gate.source_gate_reason`` per chunk with the same config the
    approver loads (LLM approval is NOT simulated — it is a separate stage and
    is disabled in config by default).

Nothing is written outside ``--out-dir``.

Usage (from the repository root):

    uv run python scripts/books_readiness_report.py --root books
    uv run python scripts/books_readiness_report.py --root /data/books --jobs 8

Per-document JSON lands in ``--out-dir/docs/`` and is reused on a re-run, so a
long corpus run is resumable (``--force`` re-does everything).
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import signal
import statistics
import sys
import time
import traceback
from contextlib import contextmanager
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from multiprocessing import get_context
from pathlib import Path

import yaml

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

import preprocess_translations as pp  # noqa: E402
from extractors import extract as extract_document  # noqa: E402
from source_gate import glyph_explosion_ratio, source_gate_reason  # noqa: E402
from translate_text import (  # noqa: E402
    split_into_chunks,
    split_markdown_into_chunks,
)

# Sample chunks kept per outcome so the report can be eyeballed without the
# chunk text itself being dumped wholesale.
SAMPLES_PER_BUCKET = 3
SAMPLE_CHARS = 600

# A chunk shorter than this is a fragment ("(1.7)", a running header, "n=1"):
# it costs a full translation request and comes back as an untranslated echo,
# which is exactly the postprocess-reject population documented for the
# standards corpus. Counted, never acted on.
TINY_CHUNK_CHARS = 100

# ---------------------------------------------------------------------------
# Advisory quality flags — ADVISORY ONLY.
#
# None of these is a gate rule and none is proposed as one here; they exist to
# size the population of chunks that PASS the deterministic gate but that a
# human reviewer would not pay to translate. The gate is EN-only and structural,
# so it cannot see text that is valid English characters yet semantically
# shredded (interleaved columns, formula debris, TOC lines whose page numbers
# sit on their own line, running headers).
# ---------------------------------------------------------------------------

_WORD_RE = re.compile(r"[A-Za-z]{2,}")
_SENT_END_RE = re.compile(r"[.!?]['\")\]]?(?:\s|$)")
_MATH_SYMBOLS = set("=+−-*/^_<>≤≥∫∑∂√±×·⋅∞αβγδθλμνπρσφω")


def column_salad_flag(text: str) -> bool:
    """Many very short lines, almost no sentence endings: the signature of
    linearized multi-column / table / TOC extraction."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) < 6:
        return False
    short_lines = sum(1 for ln in lines if len(ln.split()) <= 3)
    words = len(_WORD_RE.findall(text))
    sentences = len(_SENT_END_RE.findall(text))
    return short_lines / len(lines) > 0.6 and sentences / max(words, 1) < 0.04


def math_debris_flag(text: str) -> bool:
    """Formula fragment with too little prose around it to be worth a call."""
    words = _WORD_RE.findall(text)
    if len(words) < 4:
        return True
    symbols = sum(1 for ch in text if ch in _MATH_SYMBOLS)
    return symbols / max(len(text), 1) > 0.06 and len(words) / max(len(text) / 6, 1) < 0.55


def running_header_flag(text: str) -> bool:
    """Short chunk dominated by page furniture: headers and bare page numbers."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines or len(text) > 400:
        return False
    furniture = sum(
        1
        for ln in lines
        if re.fullmatch(r"\d{1,4}", ln)
        or re.match(r"^(chapter|section|part|appendix|figure|table|fig\.|eq\.)\b", ln, re.I)
        or (len(ln.split()) <= 6 and ln.isupper())
    )
    return furniture / len(lines) >= 0.5


def index_fragment_flag(text: str) -> bool:
    """TOC / back-of-book index leftovers below the gate's dominance threshold."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) < 3:
        return False
    hits = sum(
        1
        for ln in lines
        if re.search(r"(?:\.\s*){2,}\s*\d+\s*$|,\s*\d+(?:[-–]\d+)?\s*$", ln)
    )
    return hits / len(lines) > 0.3


def low_prose_flag(text: str) -> bool:
    """Alphabetic word mass too low for the chunk's size."""
    words = _WORD_RE.findall(text)
    alpha_chars = sum(len(w) for w in words)
    return alpha_chars / max(len(text), 1) < 0.45


ADVISORY_FLAGS = {
    "column_salad": column_salad_flag,
    "math_debris": math_debris_flag,
    "running_header": running_header_flag,
    "index_fragment": index_fragment_flag,
    "low_prose_density": low_prose_flag,
}


def advisory_flags(text: str) -> list[str]:
    return [name for name, fn in ADVISORY_FLAGS.items() if fn(text)]


# ---------------------------------------------------------------------------
# backend preflight
# ---------------------------------------------------------------------------


def backend_probe(backend: str) -> dict:
    """Report whether ``backend``'s optional dependency imports HERE.

    Module-level so it can be submitted to the process pool: workers are started
    with `spawn`, which launches a fresh `sys.executable`, so the interpreter
    that must import the backend is NOT necessarily the one the user tested on
    the command line (`uv run --with ...`, an activated venv whose python is not
    the project venv, a PYTHONPATH that only the parent shell had).
    """
    info = {"backend": backend, "executable": sys.executable, "ok": True, "error": None}
    try:
        if backend == "pymupdf4llm":
            import pymupdf4llm  # noqa: F401
        elif backend == "docling":
            from docling.document_converter import DocumentConverter  # noqa: F401
    except Exception as e:
        info["ok"] = False
        info["error"] = f"{type(e).__name__}: {e}"
    return info


def preflight_backends(source_cfg: dict, jobs: int) -> None:
    """Fail fast when a configured backend cannot be imported where it runs.

    Without this a missing optional dependency produces one RuntimeError per
    document and a summary reporting zero approved chunks — a result that looks
    like a corpus verdict but is only a broken environment.
    """
    needed = []
    extractor = source_cfg.get("extractor", "plain")
    if extractor != "plain":
        needed.append(extractor)
    fallback = source_cfg.get("extraction_fallback", {}) or {}
    if fallback.get("enabled", True):
        fb = fallback.get("backend", "pymupdf4llm")
        if fb != "plain" and fb not in needed:
            needed.append(fb)
    if not needed:
        return

    for backend in needed:
        here = backend_probe(backend)
        # Probe a real worker too: the pool interpreter is what actually runs
        # the extraction, and it can differ from this one.
        there = here
        if jobs > 1:
            with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as ex:
                there = ex.submit(backend_probe, backend).result()

        if here["ok"] and there["ok"]:
            continue
        required = backend == extractor
        where = "this process" if not here["ok"] else "the worker processes"
        detail = here["error"] if not here["ok"] else there["error"]
        message = (
            f"backend '{backend}' is not importable in {where}: {detail}\n"
            f"  this interpreter : {here['executable']}\n"
            f"  worker interpreter: {there['executable']}\n"
            f"  VIRTUAL_ENV      : {os.environ.get('VIRTUAL_ENV', '(unset)')}"
        )
        if here["ok"] and not there["ok"]:
            message += (
                "\n  Workers are started with spawn, so they re-launch the "
                "interpreter above rather than inheriting this process's "
                "imports. Install the package into THAT interpreter's "
                "environment (uv add pymupdf4llm / uv sync), not with a "
                "one-off `uv run --with`."
            )
        if required:
            raise SystemExit(f"ERROR: {message}")
        # Only the fallback needs it: the run is still valid, the fallback just
        # cannot fire. Never abort a plain run over an optional dependency.
        print(f"WARNING: {message}\n  extraction_fallback cannot run; continuing.")


# ---------------------------------------------------------------------------
# config / discovery — mirrors pdf_ingester
# ---------------------------------------------------------------------------


def load_pipeline_config(config_path: str) -> dict:
    with open(config_path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    cfg = dict(raw.get("translate", {}))
    cfg["source"] = dict(raw.get("source", {}))
    return cfg


def gate_config_for(cfg: dict) -> tuple[dict, bool]:
    """Load the gate thresholds the approver would load, plus the math flag."""
    gate_path = (cfg.get("approval", {}).get("source_gate", {}) or {}).get(
        "config", "preprocess_translations.yaml"
    )
    if not os.path.isabs(gate_path):
        gate_path = str(REPOSITORY_ROOT / gate_path)
    math_cfg = cfg.get("math_protection", {})
    math_enabled = bool(math_cfg.get("enabled", False)) if isinstance(math_cfg, dict) else False
    return pp.load_config(gate_path), math_enabled


def discover(root: str, domain_dirs: dict) -> tuple[list[tuple[str, str, str]], dict]:
    """Return (mapped PDFs, unmapped-directory -> pdf count).

    Mapped PDFs are ``(rel_path, abs_path, domain)`` in the same order the
    ingester walks them. Unmapped top-level directories are what the ingester
    silently skips — they are counted here because a skipped directory is a
    whole domain of books that never enters the pipeline.
    """
    mapped: list[tuple[str, str, str]] = []
    unmapped: dict[str, int] = {}
    for entry in sorted(os.listdir(root)):
        dir_path = os.path.join(root, entry)
        if not os.path.isdir(dir_path):
            continue
        pdfs = []
        for walk_root, _dirs, files in os.walk(dir_path):
            for name in sorted(files):
                if name.lower().endswith(".pdf"):
                    abs_path = os.path.join(walk_root, name)
                    pdfs.append((os.path.relpath(abs_path, root), abs_path))
        domain = domain_dirs.get(entry)
        if domain is None:
            unmapped[entry] = len(pdfs)
            continue
        mapped.extend((rel, abs_, domain) for rel, abs_ in pdfs)
    return mapped, unmapped


def sha256_file(path: str, bufsize: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(bufsize):
            h.update(block)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# per-document replay
# ---------------------------------------------------------------------------


def _extract_with_fallback(abs_path: str, source_cfg: dict) -> tuple[object, float, bool, str]:
    """Same decision as PdfIngesterWorker._extract_with_fallback."""
    backend = source_cfg.get("extractor", "plain")
    options = dict(source_cfg.get("extractor_options", {}) or {})
    fb = dict(source_cfg.get("extraction_fallback", {}) or {})
    enabled = bool(fb.get("enabled", True))
    fb_backend = fb.get("backend", "pymupdf4llm")
    fb_options = dict(fb.get("backend_options", {}) or {})
    max_doc_explosion = float(fb.get("max_doc_explosion", 0.5))

    result = extract_document(abs_path, backend, options)
    explosion = glyph_explosion_ratio(result.text)
    if not enabled or explosion < max_doc_explosion:
        return result, explosion, False, backend
    try:
        alt = extract_document(abs_path, fb_backend, fb_options)
    except Exception:
        return result, explosion, False, backend
    alt_explosion = glyph_explosion_ratio(alt.text)
    if alt_explosion < explosion:
        return alt, alt_explosion, True, fb_backend
    return result, explosion, True, backend


def _dense_chars(text: str) -> int:
    return sum(1 for ch in text if not ch.isspace())


@contextmanager
def _time_limit(seconds):
    """Abort the enclosed block after ``seconds`` (POSIX only, no-op elsewhere).

    Layout-aware extraction on a pathological PDF can run for hours: one
    documented case sat on a single 868-page book long enough to hold an
    otherwise finished 542-document corpus hostage. The alarm fires in the
    process doing the work, so the document is recorded as a timeout and the
    corpus completes. It relies on the interpreter reaching Python bytecode to
    run the handler, which page-loop extractors do — the parent-side stall guard
    covers the case where it does not.
    """
    if not seconds or not hasattr(signal, "SIGALRM"):
        yield
        return

    def _handler(_signum, _frame):
        raise TimeoutError(f"exceeded --doc-timeout of {seconds}s")

    previous = signal.signal(signal.SIGALRM, _handler)
    # Repeating, not one-shot: pymupdf4llm catches exceptions around its own
    # per-page work ("find_tables: exception occurred") and carries on, which
    # swallows the first alarm. Re-arming every few seconds means the timeout
    # escapes at the next unguarded bytecode instead of being lost.
    signal.setitimer(signal.ITIMER_REAL, seconds, min(5.0, seconds))
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def analyze_document(job: dict) -> dict:
    """Replay ingest + gate for one PDF. Returns a JSON-serializable record."""
    rel_path = job["rel_path"]
    abs_path = job["abs_path"]
    source_cfg = job["source_cfg"]
    started = time.time()
    record = {
        "rel_path": rel_path,
        "domain": job["domain"],
        "size_bytes": os.path.getsize(abs_path),
        "sha256": job["sha256"],
        # Cache-validity keys: a cached report may only be reused for the same
        # file content under the same configured backend (see _cache_is_valid).
        "extractor_configured": source_cfg.get("extractor", "plain"),
    }
    def _analyze() -> None:
        """Fill `record` in place; separated so the timeout wraps one call."""
        gate_cfg, math_enabled = gate_config_for(job["cfg"])

        def block_gate(text):
            return source_gate_reason(text, gate_cfg, math_protection_enabled=math_enabled)

        result, explosion, fallback_ran, used_backend = _extract_with_fallback(
            abs_path, source_cfg
        )
        record.update(
            {
                "page_count": result.page_count,
                "is_markdown": result.is_markdown,
                "backend_used": used_backend,
                "fallback_ran": fallback_ran,
                "doc_explosion": round(explosion, 4),
                "text_chars": len(result.text.strip()),
            }
        )

        # Ingester quarantine gates, in order.
        min_chars_per_page = int(source_cfg.get("min_chars_per_page", 100))
        max_doc_explosion = float(
            (source_cfg.get("extraction_fallback", {}) or {}).get("max_doc_explosion", 0.5)
        )
        quarantine_unresolved = bool(
            (source_cfg.get("extraction_fallback", {}) or {}).get(
                "quarantine_when_unresolved", True
            )
        )
        if fallback_ran and explosion >= max_doc_explosion and quarantine_unresolved:
            record["outcome"] = "quarantined"
            record["quarantine_reason"] = f"extraction_exploded (ratio={explosion:.3f})"
            return
        text_len = len(result.text.strip())
        if result.page_count == 0 or text_len < min_chars_per_page * max(result.page_count, 1):
            record["outcome"] = "quarantined"
            record["quarantine_reason"] = (
                f"no_text_layer ({text_len} chars over {result.page_count} pages)"
            )
            return

        max_chars = int(job["cfg"]["max_chars"])
        if result.is_markdown:
            chunks = split_markdown_into_chunks(result.text, max_chars, block_gate=block_gate)
        else:
            chunks = split_into_chunks(result.text, max_chars)
        if not chunks:
            record["outcome"] = "quarantined"
            record["quarantine_reason"] = "no_chunks_after_split"
            return

        # Approver replay: gate every chunk exactly as worker_approver does.
        reasons: dict[str, int] = {}
        # Rejected characters per reason. Counts alone mislead: the packer
        # isolates junk into its own chunks, so the most FREQUENT reason is
        # usually a pile of one-token units while the text actually lost went to
        # some other rule.
        reason_chars: dict[str, int] = {}
        samples: dict[str, list[str]] = {}
        flag_counts: dict[str, int] = {}
        approved_chars = rejected_chars = 0
        approved_lengths: list[int] = []
        rejected_lengths: list[int] = []
        flagged_approved = 0
        for text in chunks:
            reason = source_gate_reason(text, gate_cfg, math_protection_enabled=math_enabled)
            bucket = reason or "approved"
            reasons[bucket] = reasons.get(bucket, 0) + 1
            dense = _dense_chars(text)
            if reason:
                rejected_chars += dense
                reason_chars[reason] = reason_chars.get(reason, 0) + dense
                rejected_lengths.append(len(text))
            else:
                approved_chars += dense
                approved_lengths.append(len(text))
                flags = advisory_flags(text)
                if flags:
                    flagged_approved += 1
                for flag in flags:
                    flag_counts[flag] = flag_counts.get(flag, 0) + 1
                    slot = samples.setdefault(f"advisory:{flag}", [])
                    if len(slot) < SAMPLES_PER_BUCKET:
                        slot.append(text[:SAMPLE_CHARS])
            slot = samples.setdefault(bucket, [])
            if len(slot) < SAMPLES_PER_BUCKET:
                slot.append(text[:SAMPLE_CHARS])

        lengths = [len(c) for c in chunks]
        record.update(
            {
                "outcome": "ingested",
                "chunks": len(chunks),
                "approved_chunks": reasons.get("approved", 0),
                "approved_pct": round(100.0 * reasons.get("approved", 0) / len(chunks), 2),
                "approved_dense_chars": approved_chars,
                "rejected_dense_chars": rejected_chars,
                "median_chunk_chars": int(statistics.median(lengths)),
                "median_approved_chunk_chars": (
                    int(statistics.median(approved_lengths)) if approved_lengths else 0
                ),
                "median_rejected_chunk_chars": (
                    int(statistics.median(rejected_lengths)) if rejected_lengths else 0
                ),
                "approved_tiny_chunks": sum(1 for v in approved_lengths if v < TINY_CHUNK_CHARS),
                "advisory_flagged_approved": flagged_approved,
                "clean_approved": reasons.get("approved", 0) - flagged_approved,
                "advisory_flags": dict(sorted(flag_counts.items(), key=lambda kv: -kv[1])),
                # A document whose approved chunks are mostly fragments was
                # shredded by the extractor even though nothing was exploded:
                # the plain path splits on blank lines and never re-packs, so a
                # PDF with display equations or heavy leading emits hundreds of
                # sub-100-char chunks.
                "fragmented": bool(
                    approved_lengths
                    and (
                        statistics.median(approved_lengths) < 800
                        or sum(1 for v in approved_lengths if v < TINY_CHUNK_CHARS)
                        / len(approved_lengths)
                        > 0.2
                    )
                ),
                "gate_reasons": dict(sorted(reasons.items(), key=lambda kv: -kv[1])),
                "gate_reason_chars": dict(sorted(reason_chars.items(), key=lambda kv: -kv[1])),
                "samples": samples,
            }
        )
    try:
        with _time_limit(job.get("doc_timeout")):
            _analyze()
    except TimeoutError as e:
        # Not an error in the document: the run declined to spend more time on
        # it. Recorded so it shows up in the summary and can be retried alone.
        record["outcome"] = "timeout"
        record["error"] = str(e)
    except Exception as e:
        record["outcome"] = "error"
        record["error"] = f"{type(e).__name__}: {e}"
        record["traceback"] = traceback.format_exc(limit=5)
    record["elapsed_s"] = round(time.time() - started, 2)
    return record


# ---------------------------------------------------------------------------
# driver
# ---------------------------------------------------------------------------


# Book filenames carry spaces, semicolons, quotes, accents, and are long. Only
# these characters survive into a report filename.
_UNSAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _doc_out_path(out_dir: Path, rel_path: str) -> Path:
    """Filesystem-safe, length-capped report path for one document.

    The document's real identity is `rel_path`, stored inside the JSON, so the
    filename only has to be readable and unique: a sanitized prefix plus a hash
    of the full rel_path. Capped in BYTES, not characters — a filename with
    accents ("Páez") is longer in bytes than in characters, and the kernel's
    255-byte NAME_MAX is a byte limit.
    """
    slug = _UNSAFE_NAME_RE.sub("_", rel_path).strip("_")
    prefix = slug.encode("utf-8")[:120].decode("utf-8", "ignore")
    digest = hashlib.sha256(rel_path.encode("utf-8")).hexdigest()[:12]
    return out_dir / "docs" / f"{prefix}-{digest}.json"


def _write_doc_report(out_dir: Path, record: dict) -> Path:
    """Persist one document report, creating the directory if it went missing."""
    path = _doc_out_path(out_dir, record["rel_path"])
    path.parent.mkdir(parents=True, exist_ok=True)
    # Atomic: a run killed mid-write must not leave a half-written report that
    # a resumed run would read back as a cached result.
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return path


def _kill_pool(executor: ProcessPoolExecutor) -> None:
    """Terminate pool workers outright.

    `shutdown(wait=False, cancel_futures=True)` cannot stop a task that is
    already running, and leaving the `with` block joins the workers — so a wedged
    child would hang the very shutdown meant to escape it. Reaching for the
    private process map is the only stdlib way to kill them; it is guarded so a
    future CPython layout change degrades to the old hang rather than crashing.
    """
    for process in list(getattr(executor, "_processes", {}).values()):
        try:
            process.kill()
        except Exception:
            pass
    executor.shutdown(wait=False, cancel_futures=True)


def _cache_is_valid(record: dict, job: dict, retry_failed: bool = False) -> bool:
    """Whether a cached report may stand in for running this job again.

    A cached report is only about the file it was computed from, under the
    backend it was computed with. Reusing it across a changed PDF or a different
    `--extractor` would silently blend two runs into one summary — the exact
    comparison the backend decision rests on.

    Reports written before `extractor_configured` existed are still honored when
    the backend can be established from what they do record: a run whose
    fallback never fired used the configured backend, so `backend_used` answers
    it. Extraction on a large corpus costs hours, and discarding a completed run
    over a field name is a worse failure than the one this check prevents.
    """
    outcome = record.get("outcome")
    if outcome == "error":
        # Most errors here are environmental (a backend that was not importable,
        # a file that was not readable yet). Retrying costs one document; not
        # retrying hides a fixed problem behind a cached failure.
        return False
    if outcome in ("timeout", "stalled") and retry_failed:
        return False
    if record.get("sha256") != job["sha256"]:
        return False
    configured = job["source_cfg"].get("extractor", "plain")
    recorded = record.get("extractor_configured")
    if recorded is None and not record.get("fallback_ran", False):
        recorded = record.get("backend_used")
    return recorded == configured


def _read_doc_report(path: Path) -> dict | None:
    """Read a cached document report, or None if it is missing or unreadable."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def summarize(records: list[dict], unmapped: dict, duplicates: list[dict]) -> dict:
    ingested = [r for r in records if r.get("outcome") == "ingested"]
    totals: dict[str, int] = {}
    for r in ingested:
        for reason, n in r.get("gate_reasons", {}).items():
            totals[reason] = totals.get(reason, 0) + n
    total_chunks = sum(totals.values())
    reason_char_totals: dict[str, int] = {}
    for r in ingested:
        for reason, n in r.get("gate_reason_chars", {}).items():
            reason_char_totals[reason] = reason_char_totals.get(reason, 0) + n
    flag_totals: dict[str, int] = {}
    for r in ingested:
        for flag, n in r.get("advisory_flags", {}).items():
            flag_totals[flag] = flag_totals.get(flag, 0) + n
    by_domain: dict[str, dict] = {}
    for r in ingested:
        d = by_domain.setdefault(
            r["domain"], {"docs": 0, "chunks": 0, "approved": 0, "approved_dense_chars": 0}
        )
        d["docs"] += 1
        d["chunks"] += r["chunks"]
        d["approved"] += r["approved_chunks"]
        d["approved_dense_chars"] += r["approved_dense_chars"]
    for d in by_domain.values():
        d["approved_pct"] = round(100.0 * d["approved"] / d["chunks"], 2) if d["chunks"] else 0.0
    return {
        "documents": len(records),
        "ingested": len(ingested),
        "quarantined": [
            {"rel_path": r["rel_path"], "reason": r.get("quarantine_reason")}
            for r in records
            if r.get("outcome") == "quarantined"
        ],
        "timeouts": [
            {"rel_path": r["rel_path"], "error": r.get("error")}
            for r in records
            if r.get("outcome") in ("timeout", "stalled")
        ],
        "errors": [
            {"rel_path": r["rel_path"], "error": r.get("error")}
            for r in records
            if r.get("outcome") == "error"
        ],
        "duplicates_would_quarantine": duplicates,
        "unmapped_directories": unmapped,
        "pages": sum(r.get("page_count", 0) for r in ingested),
        "total_chunks": total_chunks,
        "approved_chunks": totals.get("approved", 0),
        "approved_pct": round(100.0 * totals.get("approved", 0) / total_chunks, 2)
        if total_chunks
        else 0.0,
        "approved_dense_chars": sum(r["approved_dense_chars"] for r in ingested),
        "rejected_dense_chars": sum(r["rejected_dense_chars"] for r in ingested),
        "max_doc_explosion": max((r.get("doc_explosion", 0.0) for r in ingested), default=0.0),
        "fallback_ran_docs": sum(1 for r in ingested if r.get("fallback_ran")),
        "gate_reason_totals": dict(sorted(totals.items(), key=lambda kv: -kv[1])),
        "gate_reason_char_totals": dict(
            sorted(reason_char_totals.items(), key=lambda kv: -kv[1])
        ),
        "approved_tiny_chunks": sum(r.get("approved_tiny_chunks", 0) for r in ingested),
        "clean_approved_chunks": sum(r.get("clean_approved", 0) for r in ingested),
        "advisory_flag_totals": dict(sorted(flag_totals.items(), key=lambda kv: -kv[1])),
        "fragmented_documents": [r["rel_path"] for r in ingested if r.get("fragmented")],
        "by_domain": by_domain,
    }


def write_csv(records: list[dict], path: Path, summary: dict) -> None:
    reason_names = [r for r in summary["gate_reason_totals"] if r != "approved"]
    fields = [
        "rel_path",
        "domain",
        "outcome",
        "quarantine_reason",
        "page_count",
        "backend_used",
        "doc_explosion",
        "chunks",
        "approved_chunks",
        "approved_pct",
        "approved_dense_chars",
        "median_chunk_chars",
        "median_approved_chunk_chars",
        "approved_tiny_chunks",
        "advisory_flagged_approved",
        "clean_approved",
        "fragmented",
        "elapsed_s",
    ] + [f"reject_{r}" for r in reason_names] + [f"flag_{f}" for f in summary["advisory_flag_totals"]]
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in records:
            row = {k: r.get(k) for k in fields}
            for reason in reason_names:
                row[f"reject_{reason}"] = r.get("gate_reasons", {}).get(reason, 0)
            for flag in summary["advisory_flag_totals"]:
                row[f"flag_{flag}"] = r.get("advisory_flags", {}).get(flag, 0)
            w.writerow(row)


def run(args) -> dict:
    cfg = load_pipeline_config(args.config)
    source_cfg = dict(cfg["source"])
    root = args.root or source_cfg["input_root"]
    if args.extractor:
        source_cfg["extractor"] = args.extractor
    domain_dirs = dict(source_cfg.get("domain_dirs", {}))

    preflight_backends(source_cfg, args.jobs)

    mapped, unmapped = discover(root, domain_dirs)
    if args.only:
        mapped = [t for t in mapped if any(frag in t[0] for frag in args.only)]
        print(f"--only: {len(mapped)} document(s) match {args.only}")
    if args.limit:
        mapped = mapped[: args.limit]
    print(
        f"root={root}  extractor={source_cfg.get('extractor', 'plain')}  "
        f"mapped_pdfs={len(mapped)}  unmapped_dirs={unmapped or '{}'}"
    )

    out_dir = Path(args.out_dir)
    (out_dir / "docs").mkdir(parents=True, exist_ok=True)

    # Duplicate detection replay: sha256 collision against an already-ACTIVE
    # document. First occurrence wins, later copies are quarantined.
    jobs: list[dict] = []
    duplicates: list[dict] = []
    seen_sha: dict[str, str] = {}
    for rel_path, abs_path, domain in mapped:
        sha = sha256_file(abs_path)
        if source_cfg.get("duplicate_detection", {}).get("enabled", True) and sha in seen_sha:
            duplicates.append(
                {"rel_path": rel_path, "domain": domain, "duplicate_of": seen_sha[sha]}
            )
            continue
        seen_sha[sha] = rel_path
        jobs.append(
            {
                "rel_path": rel_path,
                "abs_path": abs_path,
                "domain": domain,
                "sha256": sha,
                "cfg": cfg,
                "source_cfg": source_cfg,
                "doc_timeout": args.doc_timeout,
            }
        )
    if duplicates:
        print(f"duplicate_sha256 (would be quarantined, no chunks): {len(duplicates)}")

    pending, records = [], []
    stale = 0
    for job in jobs:
        cached = None if args.force else _read_doc_report(_doc_out_path(out_dir, job["rel_path"]))
        if cached is not None and _cache_is_valid(cached, job, args.retry_failed):
            records.append(cached)
        else:
            stale += cached is not None
            pending.append(job)
    if records or stale:
        note = f" ({stale} stale: different file content or extractor)" if stale else ""
        print(
            f"reusing {len(records)} cached document report(s); "
            f"{len(pending)} to run{note}"
        )

    def _store(rec: dict) -> None:
        _write_doc_report(out_dir, rec)
        records.append(rec)
        print(
            f"  [{len(records)}/{len(jobs)}] {rec['rel_path']}  "
            f"{rec.get('outcome')}  pages={rec.get('page_count')}  "
            f"chunks={rec.get('chunks')}  approved={rec.get('approved_pct')}%  "
            f"expl={rec.get('doc_explosion')}  {rec.get('elapsed_s')}s",
            flush=True,
        )

    if args.jobs > 1 and len(pending) > 1:
        # spawn: pymupdf + lingua are not fork-safe next to a threaded parent.
        with ProcessPoolExecutor(max_workers=args.jobs, mp_context=get_context("spawn")) as ex:
            futures = {ex.submit(analyze_document, job): job for job in pending}
            outstanding = set(futures)
            last_progress = time.time()
            while outstanding:
                done, outstanding = wait(outstanding, timeout=30, return_when=FIRST_COMPLETED)
                for fut in done:
                    _store(fut.result())
                if done:
                    last_progress = time.time()
                    continue
                idle = time.time() - last_progress
                if not args.stall_timeout or idle < args.stall_timeout:
                    continue
                # Nothing has completed for stall_timeout: a worker is wedged
                # somewhere the in-process alarm cannot interrupt (a C-level
                # extraction loop). Record what never finished and kill the pool
                # so the corpus summary is still written -- the alternative is
                # losing an otherwise complete run to one pathological PDF.
                print(
                    f"\nWARNING: no document completed in {idle / 60:.0f} min; "
                    f"abandoning {len(outstanding)} in-flight document(s):",
                    flush=True,
                )
                for fut in outstanding:
                    job = futures[fut]
                    print(f"   - {job['rel_path']}")
                    fut.cancel()
                    _store(
                        {
                            "rel_path": job["rel_path"],
                            "domain": job["domain"],
                            "sha256": job["sha256"],
                            "extractor_configured": job["source_cfg"].get("extractor", "plain"),
                            "outcome": "stalled",
                            "error": f"no progress for {idle:.0f}s; worker killed",
                            "elapsed_s": round(idle, 2),
                        }
                    )
                _kill_pool(ex)
                break
    else:
        for job in pending:
            _store(analyze_document(job))

    records.sort(key=lambda r: r["rel_path"])
    summary = summarize(records, unmapped, duplicates)
    summary["root"] = root
    summary["extractor"] = source_cfg.get("extractor", "plain")
    (out_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    write_csv(records, out_dir / "documents.csv", summary)
    print_summary(summary)
    print(f"\nwrote {out_dir}/summary.json, {out_dir}/documents.csv, {out_dir}/docs/*.json")
    return summary


def print_summary(s: dict) -> None:
    print("\n=== BOOKS READINESS SUMMARY ===")
    print(f"documents      : {s['documents']} ({s['ingested']} ingested)")
    print(f"pages          : {s['pages']}")
    print(f"chunks         : {s['total_chunks']}")
    print(f"approved       : {s['approved_chunks']} ({s['approved_pct']}%)")
    print(
        f"approved chars : {s['approved_dense_chars']} dense "
        f"(rejected {s['rejected_dense_chars']})"
    )
    print(f"max explosion  : {s['max_doc_explosion']} (fallback ran on {s['fallback_ran_docs']} docs)")
    if s["quarantined"]:
        print(f"quarantined    : {len(s['quarantined'])}")
        for q in s["quarantined"][:20]:
            print(f"   - {q['rel_path']}: {q['reason']}")
    if s["duplicates_would_quarantine"]:
        print(f"duplicates     : {len(s['duplicates_would_quarantine'])}")
        for d in s["duplicates_would_quarantine"][:20]:
            print(f"   - {d['rel_path']} == {d['duplicate_of']}")
    if s["unmapped_directories"]:
        print("unmapped dirs  : (SKIPPED by the ingester — no domain mapping)")
        for name, n in sorted(s["unmapped_directories"].items()):
            print(f"   - {name}: {n} pdf(s)")
    if s["errors"]:
        print(f"errors         : {len(s['errors'])}")
        for e in s["errors"][:20]:
            print(f"   - {e['rel_path']}: {e['error']}")
    approved = s["approved_chunks"] or 1
    print(
        f"clean approved : {s['clean_approved_chunks']} "
        f"({100.0 * s['clean_approved_chunks'] / approved:.1f}% of approved carry no advisory flag)"
    )
    print(
        f"tiny approved  : {s['approved_tiny_chunks']} "
        f"({100.0 * s['approved_tiny_chunks'] / approved:.1f}% of approved are <{TINY_CHUNK_CHARS} chars)"
    )
    if s["fragmented_documents"]:
        print(f"fragmented docs: {len(s['fragmented_documents'])} (approved chunks are mostly fragments)")
        for path in s["fragmented_documents"][:20]:
            print(f"   - {path}")
    print("\ngate reasons (chunk counts):")
    total = s["total_chunks"] or 1
    reject_chars = s.get("gate_reason_char_totals", {})
    for reason, n in s["gate_reason_totals"].items():
        chars = reject_chars.get(reason, 0)
        print(f"   {reason:<28} {n:>8}  {100.0 * n / total:5.1f}%  {chars:>12,} chars")
    if s["advisory_flag_totals"]:
        print("\nadvisory flags on APPROVED chunks (not gate rules — the LLM-gap population):")
        for flag, n in s["advisory_flag_totals"].items():
            print(f"   {flag:<28} {n:>8}  {100.0 * n / approved:5.1f}% of approved")
    print("\nper domain:")
    for domain, d in sorted(s["by_domain"].items()):
        print(
            f"   {domain:<38} docs={d['docs']:<3} chunks={d['chunks']:<7} "
            f"approved={d['approved']:<7} ({d['approved_pct']}%)  "
            f"chars={d['approved_dense_chars']}"
        )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--root", help="PDF tree to analyze (default: source.input_root)")
    parser.add_argument("--config", default=str(REPOSITORY_ROOT / "config.yaml"))
    parser.add_argument("--out-dir", default=str(REPOSITORY_ROOT / "scripts" / "out" / "books"))
    parser.add_argument("--jobs", type=int, default=1, help="parallel documents")
    parser.add_argument("--limit", type=int, help="analyze only the first N PDFs")
    parser.add_argument("--extractor", help="override source.extractor (plain|pymupdf4llm|docling)")
    parser.add_argument("--force", action="store_true", help="ignore cached per-doc reports")
    parser.add_argument(
        "--only",
        action="append",
        default=[],
        metavar="SUBSTRING",
        help="restrict the run to rel_paths containing this (repeatable); "
        "use with --force to re-measure a subset without redoing the corpus",
    )
    parser.add_argument(
        "--retry-failed",
        action="store_true",
        help="also re-run documents cached as timeout/stalled (errors always re-run)",
    )
    parser.add_argument(
        "--doc-timeout",
        type=float,
        default=1800.0,
        help="give up on a single document after this many seconds (0 disables)",
    )
    parser.add_argument(
        "--stall-timeout",
        type=float,
        default=3600.0,
        help="kill the worker pool when no document completes for this long (0 disables)",
    )
    args = parser.parse_args(argv)
    run(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
