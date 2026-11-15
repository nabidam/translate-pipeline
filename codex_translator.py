"""OpenAI Codex CLI translation adapter for quick_pipeline.

Translates text chunks on a per-chunk basis via the Codex CLI (`codex exec`)
using OpenAI models such as GPT-6 Luna, configured reasoning effort (e.g.
off/none or low), and an HTTP/HTTPS proxy.
"""

from __future__ import annotations

import concurrent.futures
from dataclasses import dataclass, field
import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
from typing import Any

from math_protection import (
    ManifestV1,
    MathProtectionError,
    ProtectionMode,
    mask,
    restore,
    validate_protected,
    validate_restored_candidate,
)
from translate_batch import build_system_prompt

logger = logging.getLogger("codex_translator")

DEFAULT_PROXY = "http://127.0.0.1:10808"
DEFAULT_MODEL = "gpt-6-luna"
DEFAULT_EFFORT = "low"

TRANSLATION_SCHEMA = {
    "type": "object",
    "properties": {
        "fa": {"type": "string"},
    },
    "required": ["fa"],
    "additionalProperties": False,
}


def map_reasoning_effort(effort: str | None) -> str:
    """Map human or configuration effort names to OpenAI-supported reasoning effort values.

    OpenAI response.create supports:
      'none', 'minimal', 'low', 'medium', 'high', 'xhigh', and 'max'.

    'off' and 'none' map to 'none' (reasoning output disabled / effort 0).
    'low' maps to 'low'.
    """
    if not effort:
        return "none"
    val = str(effort).strip().lower()
    if val in ("off", "none", "0", "false", "no", "disabled"):
        return "none"
    if val in ("minimal", "low", "medium", "high", "xhigh", "max"):
        return val
    logger.warning("Unrecognized reasoning effort %r; defaulting to 'low'", effort)
    return "low"


@dataclass
class CodexConfig:
    model: str = DEFAULT_MODEL
    reasoning_effort: str = DEFAULT_EFFORT
    proxy: str | None = DEFAULT_PROXY
    bin_path: str = "codex"
    timeout: float = 120.0
    max_retries: int = 3
    workers: int = 2
    batch_size: int = 50

    @classmethod
    def from_dict(cls, data: dict | None = None) -> "CodexConfig":
        data = data or {}
        proxy = (
            data.get("proxy")
            or os.environ.get("HTTPS_PROXY")
            or os.environ.get("HTTP_PROXY")
            or DEFAULT_PROXY
        )
        return cls(
            model=str(data.get("model", DEFAULT_MODEL)).strip(),
            reasoning_effort=str(data.get("reasoning_effort", DEFAULT_EFFORT)).strip(),
            proxy=proxy.strip() if proxy else None,
            bin_path=str(data.get("bin_path", "codex")).strip(),
            timeout=float(data.get("timeout", 120.0)),
            max_retries=int(data.get("max_retries", 3)),
            workers=max(1, int(data.get("workers", 2))),
            batch_size=max(1, int(data.get("batch_size", 50))),
        )


@dataclass
class CodexTranslationResult:
    chunk_id: str | int | None = None
    source_text: str = ""
    raw_fa: str | None = None
    fa_text: str | None = None
    success: bool = False
    error_reason: str | None = None
    tokens: dict[str, int] = field(default_factory=dict)
    duration_sec: float = 0.0
    protection_mode: str = "plain"
    manifest: ManifestV1 | None = None


class CodexCLIError(RuntimeError):
    """Raised when the codex CLI command fails or returns an error."""


def _execute_codex_raw(
    prompt: str,
    config: CodexConfig,
    *,
    schema: dict | None = None,
) -> tuple[int, str | None, dict[str, int], str]:
    """Execute codex non-interactively via subprocess and parse structured output.

    Returns: (returncode, raw_output_text, usage_tokens, stderr_text)
    """
    codex_bin = shutil.which(config.bin_path) or config.bin_path
    schema_obj = schema or TRANSLATION_SCHEMA
    effort = map_reasoning_effort(config.reasoning_effort)

    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as sf:
        json.dump(schema_obj, sf, ensure_ascii=False)
        schema_path = sf.name

    out_file = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8")
    out_path = out_file.name
    out_file.close()

    env = os.environ.copy()
    if config.proxy:
        env["HTTP_PROXY"] = config.proxy
        env["HTTPS_PROXY"] = config.proxy
        env["ALL_PROXY"] = config.proxy

    cmd = [
        codex_bin,
        "exec",
        "--json",
        "--ephemeral",
        "-s", "read-only",
        "--skip-git-repo-check",
        "-m", config.model,
        "-c", f'model_reasoning_effort="{effort}"',
        "--output-schema", schema_path,
        "-o", out_path,
        "-",
    ]

    try:
        proc = subprocess.run(
            cmd,
            input=prompt,
            text=True,
            capture_output=True,
            env=env,
            timeout=config.timeout,
        )

        output_text = None
        if os.path.exists(out_path):
            with open(out_path, "r", encoding="utf-8") as f:
                content = f.read().strip()
                if content:
                    output_text = content

        usage: dict[str, int] = {}
        error_msg = ""
        # Parse stdout JSONL events for usage and error diagnostics
        if proc.stdout:
            for line in proc.stdout.splitlines():
                line = line.strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue

                event_type = event.get("type")
                if event_type == "turn.completed" and "usage" in event:
                    u = event["usage"]
                    usage = {
                        "prompt": u.get("input_tokens", 0),
                        "completion": u.get("output_tokens", 0),
                        "reasoning": u.get("reasoning_output_tokens", 0),
                    }
                elif event_type == "item.completed":
                    item = event.get("item", {})
                    if item.get("type") == "agent_message" and not output_text:
                        output_text = item.get("text", "").strip()
                elif event_type in ("error", "turn.failed"):
                    err = event.get("error") or event.get("message")
                    if err:
                        error_msg = str(err)

        if proc.returncode != 0 and not error_msg:
            error_msg = proc.stderr.strip() or f"process returned code {proc.returncode}"

        return proc.returncode, output_text, usage, error_msg

    finally:
        if os.path.exists(schema_path):
            try:
                os.unlink(schema_path)
            except OSError:
                pass
        if os.path.exists(out_path):
            try:
                os.unlink(out_path)
            except OSError:
                pass


def translate_chunk_with_codex(
    chunk_text: str,
    config: CodexConfig,
    system_prompt: str,
    *,
    chunk_id: str | int | None = None,
    math_protection: bool = True,
    contract_version: int = 1,
    fail_key: str = "__TRANSLATION_FAILED__",
    domain_context: str | None = None,
) -> CodexTranslationResult:
    """Translate one text chunk using OpenAI Codex CLI.

    Handles:
    - Math protection masking (if enabled)
    - Prompt construction (system prompt + user JSON payload)
    - Retry logic on transient subprocess/CLI failures
    - Persian candidate extraction and math restoration validation
    """
    t0 = time.time()
    source = chunk_text or ""
    if not source.strip():
        return CodexTranslationResult(
            chunk_id=chunk_id,
            source_text=source,
            success=False,
            error_reason="empty_source",
            duration_sec=round(time.time() - t0, 3),
        )

    mask_res = None
    manifest = None
    if math_protection:
        mask_res = mask(source)
        manifest = mask_res.manifest
        target_payload = {"target": mask_res.masked_text}
        if mask_res.mode == ProtectionMode.PROTECTED:
            target_payload["math_contract_version"] = contract_version
        protection_mode = mask_res.mode.value
    else:
        target_payload = {"target": source}
        protection_mode = "plain"
    if domain_context:
        # Per-document data (domain / subfield) for terminology guidance;
        # the system prompt marks it as non-instructional source data.
        target_payload["context"] = domain_context

    user_json = json.dumps(target_payload, ensure_ascii=False, separators=(",", ":"))
    full_prompt = f"{system_prompt}\n\nTranslate the following JSON object:\n{user_json}"

    last_error = None
    last_usage: dict[str, int] = {}
    last_raw_fa = None

    for attempt in range(1, config.max_retries + 1):
        try:
            rc, raw_output, usage, stderr = _execute_codex_raw(full_prompt, config)
            last_usage = usage
            if rc != 0:
                last_error = f"codex_exit_{rc}: {stderr}"
                logger.warning(
                    "Codex translation attempt %d/%d failed for chunk %s: %s",
                    attempt,
                    config.max_retries,
                    chunk_id,
                    last_error,
                )
                if attempt < config.max_retries:
                    time.sleep(1.0 * attempt)
                continue

            if not raw_output:
                last_error = "empty_codex_output"
                logger.warning(
                    "Codex translation attempt %d/%d returned empty output for chunk %s",
                    attempt,
                    config.max_retries,
                    chunk_id,
                )
                if attempt < config.max_retries:
                    time.sleep(1.0 * attempt)
                continue

            try:
                parsed = json.loads(raw_output)
            except json.JSONDecodeError:
                last_error = "invalid_json_output"
                logger.warning(
                    "Codex translation attempt %d/%d returned non-JSON for chunk %s: %r",
                    attempt,
                    config.max_retries,
                    chunk_id,
                    raw_output[:200],
                )
                if attempt < config.max_retries:
                    time.sleep(1.0 * attempt)
                continue

            fa_cand = parsed.get("fa")
            last_raw_fa = fa_cand
            if not isinstance(fa_cand, str) or not fa_cand.strip() or fa_cand == fail_key:
                return CodexTranslationResult(
                    chunk_id=chunk_id,
                    source_text=source,
                    raw_fa=fa_cand,
                    success=False,
                    error_reason="provider_output_invalid",
                    tokens=last_usage,
                    duration_sec=round(time.time() - t0, 3),
                    protection_mode=protection_mode,
                    manifest=manifest,
                )

            # Strip PostgreSQL-incompatible NUL bytes
            fa_cand = fa_cand.replace("\x00", "")

            # Math protection validation and restoration
            if manifest is not None:
                validation = validate_protected(fa_cand, manifest)
                if not validation.accepted:
                    return CodexTranslationResult(
                        chunk_id=chunk_id,
                        source_text=source,
                        raw_fa=fa_cand,
                        success=False,
                        error_reason=validation.reason or "restoration_mismatch",
                        tokens=last_usage,
                        duration_sec=round(time.time() - t0, 3),
                        protection_mode=protection_mode,
                        manifest=manifest,
                    )
                try:
                    restored = restore(fa_cand, manifest)
                except MathProtectionError:
                    return CodexTranslationResult(
                        chunk_id=chunk_id,
                        source_text=source,
                        raw_fa=fa_cand,
                        success=False,
                        error_reason="restoration_mismatch",
                        tokens=last_usage,
                        duration_sec=round(time.time() - t0, 3),
                        protection_mode=protection_mode,
                        manifest=manifest,
                    )
                return CodexTranslationResult(
                    chunk_id=chunk_id,
                    source_text=source,
                    raw_fa=fa_cand,
                    fa_text=restored,
                    success=True,
                    tokens=last_usage,
                    duration_sec=round(time.time() - t0, 3),
                    protection_mode=protection_mode,
                    manifest=manifest,
                )
            else:
                legacy_val = validate_restored_candidate(source, fa_cand)
                if not legacy_val.accepted:
                    return CodexTranslationResult(
                        chunk_id=chunk_id,
                        source_text=source,
                        raw_fa=fa_cand,
                        success=False,
                        error_reason="legacy_raw_math_mismatch",
                        tokens=last_usage,
                        duration_sec=round(time.time() - t0, 3),
                        protection_mode=protection_mode,
                        manifest=manifest,
                    )
                return CodexTranslationResult(
                    chunk_id=chunk_id,
                    source_text=source,
                    raw_fa=fa_cand,
                    fa_text=fa_cand,
                    success=True,
                    tokens=last_usage,
                    duration_sec=round(time.time() - t0, 3),
                    protection_mode=protection_mode,
                    manifest=manifest,
                )

        except subprocess.TimeoutExpired:
            last_error = f"timeout_after_{config.timeout}s"
            logger.warning(
                "Codex translation attempt %d/%d timed out for chunk %s",
                attempt,
                config.max_retries,
                chunk_id,
            )
            if attempt < config.max_retries:
                time.sleep(1.0 * attempt)
        except Exception as exc:
            last_error = f"unexpected_exception: {exc}"
            logger.exception(
                "Codex translation attempt %d/%d raised unexpected exception for chunk %s",
                attempt,
                config.max_retries,
                chunk_id,
            )
            if attempt < config.max_retries:
                time.sleep(1.0 * attempt)

    return CodexTranslationResult(
        chunk_id=chunk_id,
        source_text=source,
        raw_fa=last_raw_fa,
        success=False,
        error_reason=last_error or "translation_failed",
        tokens=last_usage,
        duration_sec=round(time.time() - t0, 3),
        protection_mode=protection_mode,
        manifest=manifest,
    )


class CodexTranslator:
    """Thread-safe runner for translating text chunks via Codex CLI."""

    def __init__(
        self,
        config: CodexConfig,
        system_prompt: str,
        *,
        math_protection: bool = True,
        contract_version: int = 1,
        fail_key: str = "__TRANSLATION_FAILED__",
    ):
        self.config = config
        self.system_prompt = system_prompt
        self.math_protection = math_protection
        self.contract_version = contract_version
        self.fail_key = fail_key

    def translate(
        self,
        chunk_text: str,
        *,
        chunk_id: str | int | None = None,
        domain_context: str | None = None,
    ) -> CodexTranslationResult:
        """Translate a single chunk."""
        return translate_chunk_with_codex(
            chunk_text,
            self.config,
            self.system_prompt,
            chunk_id=chunk_id,
            math_protection=self.math_protection,
            contract_version=self.contract_version,
            fail_key=self.fail_key,
            domain_context=domain_context,
        )

    def translate_many(
        self,
        items: list[tuple],
    ) -> list[CodexTranslationResult]:
        """Translate multiple chunks concurrently up to config.workers.

        Each item is ``(chunk_id, text)`` or ``(chunk_id, text,
        domain_context)``; the optional third element is forwarded as the
        per-request "context" field.
        """
        if not items:
            return []

        def _split(item):
            cid, text = item[0], item[1]
            ctx = item[2] if len(item) > 2 else None
            return cid, text, ctx

        if self.config.workers <= 1 or len(items) == 1:
            return [
                self.translate(text, chunk_id=cid, domain_context=ctx)
                for cid, text, ctx in map(_split, items)
            ]

        results: dict[int, CodexTranslationResult] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=self.config.workers) as pool:
            futures = {
                pool.submit(self.translate, text, chunk_id=cid, domain_context=ctx): idx
                for idx, (cid, text, ctx) in enumerate(map(_split, items))
            }
            for fut in concurrent.futures.as_completed(futures):
                idx = futures[fut]
                results[idx] = fut.result()

        return [results[i] for i in range(len(items))]
