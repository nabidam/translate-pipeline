"""OCR quality gate: LLM-as-judge over OCR'd chunks (ingest-time, OCR docs only).

A document whose text came from the dots.ocr service can contain recognition
errors the pipeline cannot see any other way: confused look-alikes (I/l/1,
O/0, B/8, Cyrillic/Latin homoglyphs), words cut off mid-word, glued or
duplicated fragments, garbage spans. This gate sends each candidate chunk to
a judge LLM (default: Gemma4 via the local vLLM section) and keeps only the
chunks the judge calls clean. LaTeX math spans are expected in this corpus
and are excluded from judging by the prompt.

Semantics (fail-closed):
  - clean chunk  -> kept, translated normally
  - dirty chunk  -> dropped from the document, recorded in the reject log
  - judge call that still fails after retries -> the WHOLE document is
    quarantined (`ocr_quality_gate_unavailable`); nothing unvetted enters the
    corpus, and re-ingestion retries the gate (OCR itself is cacheable in the
    ingester, so the retry is cheap).

A circuit breaker skips the retry ladder for a short window after a failure,
so a downed judge does not cost every subsequent document its retry delays.
"""

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from translate_accounts import _make_client_for_env
from translate_batch import with_api_retry

logger = logging.getLogger("ocr_quality_gate")

__all__ = ["OcrQualityGate", "OcrGateError"]

# How long a failed judge endpoint stays "circuit-broken" (fail fast, no
# retry ladder) before the next chunk attempt tries it again.
CIRCUIT_BREAK_SECONDS = 300.0


class OcrGateError(Exception):
    """The judge could not produce a verdict (transport/parse failure after
    retries). The ingester quarantines the document on this."""


JUDGE_SYSTEM_PROMPT = (
    "You are a quality inspector for OCR text extracted from scanned Russian "
    "books. You receive one text chunk. The text went through OCR and may "
    "contain recognition errors. LaTeX math inside $$...$$ or \\(...\\) spans "
    "is EXPECTED and is never an error — ignore math when judging.\n\n"
    "Judge the prose for OCR defects:\n"
    "1. Character errors: confused look-alikes (I/l/1, O/0, B/8, Cyrillic vs "
    "Latin look-alikes), garbled or duplicated character runs, wrong "
    "characters that make a word unrecognizable.\n"
    "2. Broken words and sentences: words cut off mid-word, missing endings, "
    "fragments that do not form words, duplicated or dropped words that break "
    "the sentence.\n"
    "3. Other OCR artifacts: duplicated lines, stray symbols, garbage spans.\n\n"
    "A chunk is 'clean' when it can be translated faithfully without a human "
    "fixing it first. Small imperfections that do not hurt comprehension "
    "(occasional wrong punctuation, a single harmless letter swap in a "
    "well-formed word) do NOT make a chunk unclean.\n\n"
    'Respond with JSON only: {"clean": true|false, "issues": ["short issue '
    'descriptions"], "summary": "one sentence"}'
)

JUDGE_RESPONSE_FORMAT = {
    "type": "json_schema",
    "json_schema": {
        "name": "ocr_quality",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "clean": {"type": "boolean"},
                "issues": {"type": "array", "items": {"type": "string"}},
                "summary": {"type": "string"},
            },
            "required": ["clean", "issues", "summary"],
            "additionalProperties": False,
        },
    },
}


class OcrQualityGate:
    """Judge one chunk at a time (parallel via a thread pool).

    ``llm_cfg`` is a named LLM section from config.yaml (base_url, model,
    api_key_env, timeout, max_retries, optional proxy). ``reject_log`` is a
    JSONL file (path relative to the instance dir) that records every
    rejected chunk for audit.
    """

    def __init__(self, llm_cfg: dict, workers: int = 8, reject_log: str = "ocr_gate_rejects.jsonl"):
        self.client = _make_client_for_env(llm_cfg, llm_cfg.get("api_key_env", "OPENAI_API_KEY"))
        self.model = llm_cfg.get("model", "gemma4")
        self.max_retries = int(llm_cfg.get("max_retries", 3))
        self.workers = max(1, int(workers))
        self.reject_log = reject_log
        self._circuit_until = 0.0
        self._circuit_lock = threading.Lock()
        self._log_lock = threading.Lock()

    # -- circuit breaker ----------------------------------------------------

    def _circuit_open(self) -> bool:
        with self._circuit_lock:
            return time.monotonic() < self._circuit_until

    def _trip_circuit(self):
        with self._circuit_lock:
            self._circuit_until = time.monotonic() + CIRCUIT_BREAK_SECONDS

    # -- judging -------------------------------------------------------------

    def _judge_one(self, rel_path, idx, text):
        """Return the verdict dict for one chunk. Raises OcrGateError when no
        verdict can be produced (transport error after retries, or the model
        refuses to follow the JSON contract)."""
        if self._circuit_open():
            raise OcrGateError(
                f"judge circuit open (last failure {time.monotonic() - self._circuit_until:.0f}s ago)"
            )
        try:
            result = with_api_retry(
                lambda: self.client.chat.completions.create(
                    model=self.model,
                    temperature=0,
                    response_format=JUDGE_RESPONSE_FORMAT,
                    messages=[
                        {"role": "system", "content": JUDGE_SYSTEM_PROMPT},
                        {"role": "user", "content": text},
                    ],
                ),
                f"ocr-gate {rel_path}:{idx}",
                max_retries=self.max_retries,
            )
        except Exception as e:
            self._trip_circuit()
            raise OcrGateError(f"judge call failed: {e}")
        try:
            data = json.loads(result.choices[0].message.content)
            clean = bool(data["clean"])
            issues = [str(i) for i in data.get("issues", [])]
            summary = str(data.get("summary", ""))
        except Exception as e:
            raise OcrGateError(
                f"judge verdict unparseable ({e}): {str(result.choices[0].message.content)[:200]}"
            )
        return {"clean": clean, "issues": issues, "summary": summary}

    def _log_rejection(self, rel_path, idx, text, verdict):
        record = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "rel_path": rel_path,
            "chunk_idx": idx,
            "chunk_head": text[:200],
            "issues": verdict["issues"],
            "summary": verdict["summary"],
        }
        line = json.dumps(record, ensure_ascii=False)
        with self._log_lock:
            with open(self.reject_log, "a", encoding="utf-8") as f:
                f.write(line + "\n")

    def judge_chunks(self, rel_path, chunks):
        """Judge every chunk. Returns (kept_chunks, rejected, error).

        ``rejected`` is a list of {chunk_idx, text, verdict} for the dropped
        chunks (written to the reject log). ``error`` is an OcrGateError
        message string when the judge was unavailable — in that case
        ``kept_chunks`` is None and the caller must quarantine the document
        (fail-closed: never ingest unvetted OCR text).
        """
        verdicts = [None] * len(chunks)
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            futures = {
                pool.submit(self._judge_one, rel_path, idx, text): idx
                for idx, text in enumerate(chunks)
            }
            for future in futures:
                idx = futures[future]
                try:
                    verdicts[idx] = future.result()
                except OcrGateError as e:
                    # Fail-closed: one undecidable chunk stops the whole
                    # document, so no unvetted sibling chunk can slip through.
                    logger.error(f"OCR quality gate failed for {rel_path}:{idx}: {e}")
                    return None, [], str(e)

        kept, rejected = [], []
        for idx, (text, verdict) in enumerate(zip(chunks, verdicts)):
            if verdict["clean"]:
                kept.append(text)
            else:
                rejected.append({"chunk_idx": idx, "text": text, "verdict": verdict})
                self._log_rejection(rel_path, idx, text, verdict)
        return kept, rejected, None
