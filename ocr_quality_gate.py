"""OCR quality gate: LLM judge (plus optional second judge) and optional LLM
repair over OCR'd chunks (ingest-time, OCR docs only).

A document whose text came from the dots.ocr service can contain recognition
errors the pipeline cannot see any other way: confused look-alikes (I/l/1,
O/0, B/8, Cyrillic/Latin homoglyphs), words cut off mid-word, glued or
duplicated fragments, garbage spans. The gate sends each candidate chunk to
a judge LLM (default: Gemma4 via the local vLLM section) and keeps only the
chunks the judge calls clean. LaTeX math spans are expected in this corpus
and are excluded from judging by the prompt.

Measured model split (one 51-page Russian scan, 52 chunks, 48 dirty / 4
clean ground truth):

  judge (first pass)   Gemma4  @40002  ~2.7 s/chunk  best recall on
                                           homoglyphs and garbled formulas;
                                           misses some proper-name garbles
  judge2 (OR-reject)   DeepSeek @40004 ~2.8 s/chunk  catches the proper-name
                                           garbles the primary misses (miss
                                           sets disjoint on the sample);
                                           alone too weak (misses 9/48,
                                           incl. blatant ones)
  repairer             Qwen    @40000  ~40 s/chunk   8/8 clean manual grade;
                                           leaves unresolvable fragments
                                           untouched, never edits math
  verifier             Qwen    @40000            the only model that catches
                                           fabricated proper names in another
                                           model's repair (6/7 on Gemma's)

DeepSeek is NOT used as repairer or verifier (it invents plausible proper
names and passes 15/21 defective repairs); Gemma is NOT used as repairer or
verifier (it fabricates names and rubber-stamps 7/7 defective repairs).

Semantics (fail-closed):
  - clean chunk  -> kept, translated normally
  - dirty chunk  -> rejected mode: dropped, recorded in the reject log and
                    the per-document store;
                    repair mode: one repair attempt (repair -> math-span
                    invariance check -> verifier re-judge); kept only if the
                    repaired text is verified clean, otherwise dropped
  - primary judge call that fails at TRANSPORT after retries -> the WHOLE
    document is quarantined (`ocr_quality_gate_unavailable`); nothing
    unvetted enters the corpus, and re-ingestion retries the gate (OCR
    itself is cacheable in the ingester, so the retry is cheap)
  - primary judge returns an UNPARSEABLE verdict on ONE chunk (degenerate
    repetition that never closes the JSON — observed 2026-11-29 with Gemma4
    looping 20k+ tokens on a single OCR artifact) -> first the judgment is
    SALVAGED: the ``clean`` flag is emitted before the ``issues`` array in
    every observed malformed verdict, and it is the load-bearing part (issues
    are audit metadata only), so a ``"clean": true|false`` prefix makes the
    verdict usable (clean:true -> kept, clean:false -> normal dirty
    rejection). Only when no clean flag is recoverable is the chunk rejected
    (`judge_unparseable`); the raw response preview is recorded in the
    store/reject log and the sibling chunks are judged normally. An
    unrecoverable verdict on EVERY chunk fails the document like a transport
    failure (the judge is effectively down on every input)
  - judge2 down  -> the primary verdict stands (it is an enhancement layer;
                    its absence must not block ingestion). Its verdict is
                    recorded as "unavailable" in the store.
  - repair/verify down (repair mode) -> the affected chunk is dropped with a
    chunk-level reason (`repair_unavailable` / `verify_unavailable`); the
    document still ingests its clean chunks, since the primary judge has
    already vetted those

Every gated chunk — kept or rejected — is persisted with its FULL original
OCR text, final (possibly repaired) text, all verdicts and the repair
attempt to `<store_dir>/<sha256>.jsonl` (per-document, upserted by chunk
index). That store is what makes later improvements cheap: a stronger
repairer or verifier configuration can complete the rejected chunks without
re-running OCR (scripts/complete_rejected_chunks.py).

A circuit breaker skips the retry ladder for a short window after a failure,
per endpoint, so a downed model does not cost every subsequent document its
retry delays.
"""

import json
import logging
import os
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from translate_accounts import _make_client_for_env
from translate_batch import with_api_retry

logger = logging.getLogger("ocr_quality_gate")

__all__ = [
    "OcrQualityGate",
    "OcrGateError",
    "OcrGateVerdictError",
    "MATH_SPAN_RE",
    "REPAIR_SYSTEM_PROMPT",
    "resolve_gate_enabled",
]

# How long a failed judge endpoint stays "circuit-broken" (fail fast, no
# retry ladder) before the next chunk attempt tries it again.
CIRCUIT_BREAK_SECONDS = 300.0

# Roles whose output is a small schema-bounded JSON verdict (vs "repair",
# which outputs the full corrected chunk text and must stay uncapped by
# default). Verdicts are typically <150 tokens; the cap bounds degenerate
# repetition loops (observed 2026-11-29: gemma4 looped on one typo artifact
# for 20k+ tokens of unterminated JSON, ~20 min of GPU time per attempt) to
# a few seconds. The cap cannot truncate a legitimate verdict. Overridable
# per LLM section via ``max_tokens`` in config.yaml.
_JUDGE_ROLES = ("judge", "judge2", "verify")
_JUDGE_MAX_TOKENS = 1000

# Malformed verdicts (degenerate repetition loop or a formatting slip inside
# the issues array) still carry the judgment: the clean flag is emitted
# before the issues array in every observed case (2026-12-01 rollout: all 61
# malformed verdicts had it within the first 30 chars), and strict
# json_schema decoding fixes the property order. Search a bounded prefix only.
_SALVAGE_CLEAN_RE = re.compile(r'"clean"\s*:\s*(true|false)\b')
_SALVAGE_WINDOW = 512


def _salvage_verdict(raw, parse_error):
    """Recover a usable verdict from a malformed JSON response.

    Returns a verdict dict (issues dropped to [] — they are audit metadata,
    the raw prefix is kept in the summary) or None when even the clean flag
    is absent (the response is unusable from the first byte).
    """
    m = _SALVAGE_CLEAN_RE.search(str(raw)[:_SALVAGE_WINDOW])
    if m is None:
        return None
    clean = m.group(1) == "true"
    return {
        "clean": clean,
        "issues": [],
        "summary": (
            f"malformed verdict JSON ({parse_error}); clean={m.group(1)} "
            f"salvaged; raw: {str(raw)[:160]}"
        ),
    }


def resolve_gate_enabled(qg_cfg, ocr_enabled):
    """Resolve quality-gate enablement from the ``quality_gate`` config block.

    An explicit ``enabled`` value wins; an omitted one (or a null) follows
    OCR enablement — the gate is on by default when OCR is on (the Gemma4
    reject shape is the safe default for OCR'd documents) and off when OCR
    is off. The ingester and scripts/complete_rejected_chunks.py must both
    use this so their defaults never diverge.
    """
    value = qg_cfg.get("enabled")
    if value is None:
        return bool(ocr_enabled)
    return bool(value)

# LaTeX math spans. A repair must leave these byte-identical (compared as the
# ordered list of spans): 33% of the dirty chunks on the measurement sample
# carry garbled formulas, and "fixing" a formula silently corrupts the
# corpus — a repair that touches math is rejected outright.
MATH_SPAN_RE = re.compile(r"\$\$.+?\$\$|\\\(.+?\\\)|\$[^$\n]+\$", re.DOTALL)


class OcrGateError(Exception):
    """A gate LLM could not produce a verdict/output (transport/parse failure
    after retries). The ingester quarantines the document when the PRIMARY
    JUDGE raises this; repair/verify raise it per chunk instead (see the
    module docstring)."""


class OcrGateVerdictError(OcrGateError):
    """The judge returned a response that is not a usable verdict (invalid
    JSON, missing keys, degenerate repetition that never closes). Unlike a
    transport :class:`OcrGateError` the endpoint is healthy and the OTHER
    chunks have valid verdicts, so the ingester rejects ONLY the affected
    chunk(s) instead of quarantining the whole document. A judge that is
    unparseable on EVERY chunk still fails the document (see
    :meth:`OcrQualityGate.process_chunks`)."""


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

# Measured prompt: the one whose repair behavior was graded 8/8 clean on the
# 8-chunk sample (vs 1/8 for the model that wrote its own repairs). Rule 4 is
# load-bearing — it is what keeps the model from inventing plausible proper
# names for unresolvable garbles.
REPAIR_SYSTEM_PROMPT = (
    "You are fixing recognition errors in OCR text from a scanned Russian "
    "book. The text contains OCR defects: confused look-alike characters "
    "(I/l/1, O/0, B/8, Cyrillic/Latin homoglyphs), words cut off mid-word, "
    "missing spaces between words, duplicated or garbled fragments, and "
    "garbage spans.\n\n"
    "Fix ONLY the recognition errors. Rules:\n"
    "1. Preserve the author's meaning, word order, and punctuation. Do not "
    "rephrase, summarize, add, or delete content.\n"
    "2. LaTeX math inside $$...$$ or \\(...\\) spans must be reproduced "
    "EXACTLY, byte for byte — never modify math, even if it looks wrong.\n"
    "3. Markdown headings, table markup, and list markers stay as they are; "
    "fix only the words inside them.\n"
    "4. If a fragment is too garbled to reconstruct with confidence, leave "
    "it unchanged rather than guessing.\n\n"
    "Output only the corrected text. No commentary, no markdown fences."
)


class _Endpoint:
    """One LLM endpoint: client + model + its own circuit breaker."""

    def __init__(self, llm_cfg, role):
        self.role = role
        self.client = _make_client_for_env(
            llm_cfg, llm_cfg.get("api_key_env", "OPENAI_API_KEY")
        )
        self.model = str(llm_cfg.get("model", role))
        self.max_retries = int(llm_cfg.get("max_retries", 3))
        self.max_tokens = llm_cfg.get(
            "max_tokens", _JUDGE_MAX_TOKENS if role in _JUDGE_ROLES else None
        )
        self._circuit_until = 0.0
        self._lock = threading.Lock()

    def circuit_open(self):
        with self._lock:
            return time.monotonic() < self._circuit_until

    def trip(self):
        with self._lock:
            self._circuit_until = time.monotonic() + CIRCUIT_BREAK_SECONDS

    def call(self, system_prompt, user_content, response_format, label):
        """One chat completion; returns the raw content string. Raises
        OcrGateError on transport failure (after the retry ladder) or when
        the circuit breaker is open."""
        if self.circuit_open():
            raise OcrGateError(
                f"{self.role} circuit open "
                f"(last failure {time.monotonic() - self._circuit_until:.0f}s ago)"
            )
        kwargs = {
            "model": self.model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
        }
        if self.max_tokens is not None:
            kwargs["max_tokens"] = self.max_tokens
        if response_format is not None:
            kwargs["response_format"] = response_format
        try:
            result = with_api_retry(
                lambda: self.client.chat.completions.create(**kwargs),
                label,
                max_retries=self.max_retries,
            )
        except Exception as e:
            self.trip()
            raise OcrGateError(f"{self.role} call failed: {e}")
        return result.choices[0].message.content


class OcrQualityGate:
    """Judge (and optionally repair) chunks in parallel via a thread pool.

    ``llm_cfg`` is the primary judge's named LLM section from config.yaml
    (base_url, model, api_key_env, timeout, max_retries, optional proxy).
    ``judge2_cfg`` optionally adds a second judge with OR semantics (dirty if
    either says dirty). In ``mode="repair"`` the dirty chunks additionally
    go through ``repair_cfg`` (one repair attempt) and ``verify_cfg``
    (re-judge of the repaired text; defaults to the repairer upstream in the
    ingester). ``reject_log`` is an append-only JSONL audit log (path
    relative to the instance dir); ``store_dir`` holds the per-document
    JSONL store of every gated chunk (full original text + verdicts + repair
    attempt), upserted by chunk index so re-ingests stay idempotent.
    """

    def __init__(
        self,
        llm_cfg: dict,
        workers: int = 8,
        reject_log: str = "ocr_gate_rejects.jsonl",
        mode: str = "reject",
        judge2_cfg: dict = None,
        repair_cfg: dict = None,
        verify_cfg: dict = None,
        store_dir: str = None,
    ):
        if mode not in ("reject", "repair"):
            raise ValueError(f"gate mode must be 'reject' or 'repair', got {mode!r}")
        self.mode = mode
        self.workers = max(1, int(workers))
        self.reject_log = reject_log
        self.store_dir = store_dir
        self.judge = _Endpoint(llm_cfg, "judge")
        self.judge2 = _Endpoint(judge2_cfg, "judge2") if judge2_cfg else None
        self.repairer = (
            _Endpoint(repair_cfg, "repair") if mode == "repair" and repair_cfg else None
        )
        self.verifier = (
            _Endpoint(verify_cfg, "verify") if mode == "repair" and verify_cfg else None
        )
        self._log_lock = threading.Lock()
        self._store_lock = threading.Lock()
        # Back-compat attribute (startup banner, older callers).
        self.model = self.judge.model

    @property
    def description(self):
        """One-line model split for banners and logs."""
        parts = [f"{self.mode}:{self.judge.model}"]
        if self.judge2 is not None:
            parts.append(f"judge2:{self.judge2.model}")
        if self.mode == "repair" and self.repairer is not None:
            parts.append(
                f"repair:{self.repairer.model}"
                + (f"/verify:{self.verifier.model}" if self.verifier is not None else "")
            )
        return "+".join(parts)

    # -- circuit breaker lives on the endpoints -----------------------------

    # -- judging -------------------------------------------------------------

    def _judge_call(self, endpoint, rel_path, idx, text):
        """Return the verdict dict for one chunk. A malformed JSON response
        is salvaged when it carries the clean flag (see
        :func:`_salvage_verdict`); OcrGateVerdictError is raised only when no
        judgment is recoverable, OcrGateError on transport failure after
        retries."""
        raw = endpoint.call(
            JUDGE_SYSTEM_PROMPT, text, JUDGE_RESPONSE_FORMAT, f"ocr-gate {rel_path}:{idx}"
        )
        try:
            data = json.loads(raw)
            clean = bool(data["clean"])
            issues = [str(i) for i in data.get("issues", [])]
            summary = str(data.get("summary", ""))
        except Exception as e:
            salvaged = _salvage_verdict(raw, e)
            if salvaged is not None:
                logger.warning(
                    f"judge verdict salvaged from malformed JSON for "
                    f"{rel_path}:{idx} ({e}); clean={salvaged['clean']}"
                )
                return salvaged
            raise OcrGateVerdictError(
                f"judge verdict unparseable ({e}): {str(raw)[:200]}"
            )
        return {"clean": clean, "issues": issues, "summary": summary}

    # -- repair stage ---------------------------------------------------------

    def try_repair(self, rel_path, idx, text):
        """Run the repair stage on one chunk: repair -> math-span invariance
        -> verifier re-judge. Returns ``(ok, fixed_text, verdict, reason)``.

        ``ok`` is True only when a repaired text passed BOTH the
        deterministic math-span check and the verifier. The math check is
        deterministic and non-negotiable (33% of dirty chunks on the
        measurement sample touch math; a "fixed" formula is a corrupted
        formula). No side effects — the caller records the outcome.
        """
        if self.repairer is None:
            return False, None, None, "repair_unconfigured"
        try:
            fixed = self.repairer.call(
                REPAIR_SYSTEM_PROMPT, text, None, f"ocr-repair {rel_path}:{idx}"
            )
        except OcrGateError as e:
            logger.warning(f"OCR repair unavailable for {rel_path}:{idx}: {e}")
            return False, None, None, "repair_unavailable"
        fixed = (fixed or "").strip()
        if not fixed:
            return False, None, None, "repair_empty"
        if MATH_SPAN_RE.findall(text) != MATH_SPAN_RE.findall(fixed):
            return False, fixed, None, "repair_touched_math"
        if self.verifier is None:
            # An unverified rewrite is never trusted (fail-closed at chunk
            # level): the ingester always configures a verifier in repair
            # mode, this guards direct gate usage.
            return False, fixed, None, "verify_unconfigured"
        try:
            verdict = self._judge_call(self.verifier, rel_path, idx, fixed)
        except OcrGateVerdictError as e:
            # The repair happened; the verifier just could not confirm it.
            # Chunk-level rejection, same posture as a dirty verification.
            logger.warning(
                f"OCR verify verdict unparseable for {rel_path}:{idx}: {e}"
            )
            return False, fixed, None, "verify_unparseable"
        except OcrGateError as e:
            logger.warning(f"OCR verify unavailable for {rel_path}:{idx}: {e}")
            return False, fixed, None, "verify_unavailable"
        if verdict["clean"]:
            return True, fixed, verdict, None
        return False, fixed, verdict, "repair_verify_dirty"

    # -- persistence ----------------------------------------------------------

    def _log_rejection(self, rel_path, doc_sha, rec):
        """Append one line to the audit log (legacy fields preserved)."""
        issues = []
        for v in rec["judges"].values():
            if isinstance(v, dict):
                for i in v["issues"]:
                    if i not in issues:
                        issues.append(i)
        record = {
            "ts": rec["ts"],
            "rel_path": rel_path,
            "doc_sha256": doc_sha,
            "chunk_idx": rec["chunk_idx"],
            "mode": self.mode,
            "reason": rec["reject_reason"],
            "chunk_head": rec["text"][:200],
            "issues": issues[:10],
            "summary": rec["judges"]["judge"]["summary"],
        }
        line = json.dumps(record, ensure_ascii=False)
        with self._log_lock:
            with open(self.reject_log, "a", encoding="utf-8") as f:
                f.write(line + "\n")

    def store_file(self, doc_sha):
        """Path of this document's chunk store, or None when the store is
        disabled / no sha was given."""
        if not self.store_dir or not doc_sha:
            return None
        return os.path.join(self.store_dir, f"{doc_sha}.jsonl")

    def upsert_store(self, doc_sha, records):
        """Merge ``records`` into the document's store file, keyed by chunk
        index (newest run wins). Atomic: temp file + rename. Corrupt lines in
        a pre-existing file are kept out, and the file is backed up first."""
        path = self.store_file(doc_sha)
        if path is None:
            return
        with self._store_lock:
            os.makedirs(self.store_dir, exist_ok=True)
            existing, corrupt = {}, False
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            r = json.loads(line)
                            existing[int(r["chunk_idx"])] = r
                        except Exception:
                            corrupt = True
            if corrupt:
                bak = f"{path}.corrupt-{int(time.time())}"
                try:
                    shutil.copy2(path, bak)
                    logger.warning(f"OCR store {path} had corrupt lines; backed up to {bak}")
                except OSError as e:
                    logger.warning(f"Could not back up corrupt OCR store {path}: {e}")
            for r in records:
                existing[r["chunk_idx"]] = r
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                for idx in sorted(existing):
                    f.write(json.dumps(existing[idx], ensure_ascii=False) + "\n")
            os.replace(tmp, path)

    # -- main entry points ----------------------------------------------------

    def process_chunks(self, rel_path, doc_sha, chunks):
        """Run the full gate flow over one document's chunks.

        Returns ``(kept_chunks, records, error)``. ``records`` has one entry
        per input chunk (in order) with the full original text, the final
        (possibly repaired) text, status, reject reason and every LLM
        verdict — the same shape persisted to the store. ``kept_chunks`` is
        the list of texts that may enter the corpus. ``error`` is a message
        string when the gate must fail closed and the caller quarantines the
        document: a primary-judge TRANSPORT failure after retries (endpoint
        down), or an unparseable verdict on EVERY chunk (the judge is
        effectively degenerate on every input). An unparseable verdict on
        SOME chunks is not an error — those chunks come back rejected with
        reason ``judge_unparseable``.
        """
        n = len(chunks)
        if n == 0:
            return [], [], None

        # Stage 1: primary judge. Two failure classes, two responses:
        #   transport OcrGateError (endpoint down after retries) -> the whole
        #     document is undecidable, fail closed (caller quarantines);
        #   OcrGateVerdictError (endpoint up, verdict unusable — e.g. a
        #     degenerate repetition loop that never closes the JSON) -> reject
        #     only that chunk; the siblings still have valid verdicts.
        verdicts = [None] * n
        unparseable = {}  # chunk_idx -> error message
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            futs = {
                pool.submit(self._judge_call, self.judge, rel_path, i, t): i
                for i, t in enumerate(chunks)
            }
            for future in futs:
                i = futs[future]
                try:
                    verdicts[i] = future.result()
                except OcrGateVerdictError as e:
                    unparseable[i] = str(e)
                    logger.error(
                        f"OCR quality gate verdict unparseable for "
                        f"{rel_path}:{i}: {e}"
                    )
                except OcrGateError as e:
                    # One undecidable chunk stops the whole document, so no
                    # unvetted sibling chunk can slip through.
                    logger.error(f"OCR quality gate failed for {rel_path}:{i}: {e}")
                    return None, [], str(e)
        if len(unparseable) == n:
            # No usable verdict on any chunk: the judge is effectively down
            # on every input (degenerate repetition), fail closed.
            first = next(iter(unparseable.values()))
            return None, [], f"judge verdict unparseable on all {n} chunks: {first[:160]}"

        # Stage 2: optional second judge (OR semantics). A downed or
        # unparseable judge2 degrades to the primary verdict per chunk — it
        # is an enhancement layer, and its absence must not block ingestion.
        # Chunks the primary could not even parse are rejected outright;
        # judge2 (whose verdicts are not trusted alone) cannot save them.
        v2 = [None] * n
        if self.judge2 is not None:
            with ThreadPoolExecutor(max_workers=self.workers) as pool:
                futs = {
                    pool.submit(self._judge_call, self.judge2, rel_path, i, t): i
                    for i, t in enumerate(chunks)
                    if i not in unparseable
                }
                for future in futs:
                    i = futs[future]
                    try:
                        v2[i] = future.result()
                    except OcrGateError as e:
                        logger.warning(
                            f"OCR second judge unavailable for {rel_path}:{i}: "
                            f"{e} (primary verdict stands)"
                        )

        # Stage 3 (repair mode): repair the dirty chunks (repair -> math
        # invariance -> verify). Failures are per-chunk rejections, never a
        # document quarantine: the primary judge has already vetted the
        # clean chunks.
        dirty = [
            i
            for i in range(n)
            if i not in unparseable
            and ((not verdicts[i]["clean"]) or (v2[i] is not None and not v2[i]["clean"]))
        ]
        repairs = {}
        if self.mode == "repair" and dirty:
            if self.repairer is None:
                repairs = {i: (False, None, None, "repair_unconfigured") for i in dirty}
            else:
                with ThreadPoolExecutor(max_workers=self.workers) as pool:
                    futs = {
                        pool.submit(self.try_repair, rel_path, i, chunks[i]): i
                        for i in dirty
                    }
                    for future in futs:
                        i = futs[future]
                        repairs[i] = future.result()

        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        kept, records = [], []
        for i, text in enumerate(chunks):
            w2 = v2[i]
            if i in unparseable:
                # Keep the raw response (truncated into the OcrGateVerdictError
                # message) as the "verdict" so the store and reject log hold
                # the evidence for later repair.
                judges = {
                    "judge": {
                        "clean": None,
                        "issues": [],
                        "summary": unparseable[i],
                    }
                }
                if self.judge2 is not None:
                    judges["judge2"] = "not_run"
            else:
                judges = {"judge": verdicts[i]}
                if self.judge2 is not None:
                    judges["judge2"] = w2 if w2 is not None else "unavailable"
            rec = {
                "ts": now,
                "rel_path": rel_path,
                "chunk_idx": i,
                "text": text,
                "status": "kept",
                "reject_reason": None,
                "final_text": text,
                "repaired_text": None,
                "judges": judges,
                "verify": None,
            }
            if i in unparseable:
                rec["status"] = "rejected"
                rec["final_text"] = None
                rec["reject_reason"] = "judge_unparseable"
                self._log_rejection(rel_path, doc_sha, rec)
            elif i in dirty:
                rep = repairs.get(i)
                if rep is not None and rep[0]:
                    rec["status"] = "kept_repaired"
                    rec["final_text"] = rep[1]
                    rec["repaired_text"] = rep[1]
                    rec["verify"] = rep[2]
                else:
                    rec["status"] = "rejected"
                    rec["final_text"] = None
                    rec["reject_reason"] = (
                        rep[3]
                        if rep is not None
                        else ("judge_dirty" if self.mode == "reject" else "repair_unconfigured")
                    )
                    if rep is not None:
                        rec["repaired_text"] = rep[1]
                        rec["verify"] = rep[2]
                    self._log_rejection(rel_path, doc_sha, rec)
            if rec["status"] != "rejected":
                kept.append(rec["final_text"])
            records.append(rec)

        if self.store_dir and doc_sha:
            self.upsert_store(doc_sha, records)
        return kept, records, None

    def judge_chunks(self, rel_path, chunks):
        """Legacy entry point (reject-mode shape): ``(kept_chunks,
        rejected, error)`` with ``rejected`` as
        ``[{chunk_idx, text, verdict}]`` where ``verdict`` is the decisive
        dirty verdict (the primary's, merged with judge2's issues when
        both are dirty; judge2's alone when it is the only dirty verdict).
        New callers should use :meth:`process_chunks`."""
        kept, records, err = self.process_chunks(rel_path, None, chunks)
        if err is not None:
            return None, [], err
        rejected = []
        for rec in records:
            if rec["status"] != "rejected":
                continue
            v = dict(rec["judges"]["judge"])
            j2 = rec["judges"].get("judge2")
            if isinstance(j2, dict) and not j2["clean"]:
                if v["clean"]:
                    v = dict(j2)
                else:
                    v["issues"] = v["issues"] + [
                        i for i in j2["issues"] if i not in v["issues"]
                    ]
            rejected.append(
                {"chunk_idx": rec["chunk_idx"], "text": rec["text"], "verdict": v}
            )
        return kept, rejected, None
