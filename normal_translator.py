"""Non-batch chat-completions translation backend for quick_pipeline.

The OpenAI Batch API is not available on every OpenAI-compatible server
(e.g. a local vLLM deployment).  This backend sends the *same* request body
that the batch path writes into its JSONL input file, one
``chat.completions.create`` call per chunk, and applies the same math
protection contract.

The backend deliberately does not write ``api_batches``/
``translation_requests`` rows: there is no provider batch identity to poll.
Retries are bounded by the configured provider client and by the pipeline's
own chunk-attempt counter.
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
from dataclasses import dataclass, field

from math_protection import (
    ManifestV1,
    MathProtectionError,
    ProtectionMode,
    mask,
    restore,
    validate_protected,
    validate_restored_candidate,
)
from translate_batch import (
    build_batch_line,
    is_daily_limit_error,
    with_api_retry,
)

logger = logging.getLogger("normal_translator")

DEFAULT_WORKERS = 8
DEFAULT_BATCH_SIZE = 500


@dataclass
class NormalConfig:
    """Tuning knobs for the non-batch backend."""

    workers: int = DEFAULT_WORKERS
    batch_size: int = DEFAULT_BATCH_SIZE
    # Extra JSON-body fields for every chat-completions call (e.g.
    # {"reasoning_effort": "none"}).  Forwarded through the OpenAI SDK's
    # ``extra_body`` so provider-specific knobs never collide with the SDK's
    # own method signature.
    extra_body: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict | None = None) -> NormalConfig:
        data = data or {}
        extra_body = data.get("extra_body")
        if not isinstance(extra_body, dict):
            extra_body = {}
        return cls(
            workers=max(1, int(data.get("workers", DEFAULT_WORKERS))),
            batch_size=max(1, int(data.get("batch_size", DEFAULT_BATCH_SIZE))),
            extra_body=dict(extra_body),
        )


@dataclass(frozen=True)
class NormalRequest:
    """One prepared request: the exact JSONL line plus its source contract."""

    chunk_id: int
    source_text: str
    line: dict
    protection_mode: str
    manifest: ManifestV1 | None
    # Accept inline placeholders in target order (display ones stay pinned).
    # Off unless the instance opts in.
    allow_reorder: bool = False


@dataclass
class NormalTranslationResult:
    chunk_id: int | None = None
    source_text: str = ""
    raw_fa: str | None = None
    fa_text: str | None = None
    success: bool = False
    error_reason: str | None = None
    protection_mode: str = "plain"
    manifest: ManifestV1 | None = None
    usage: dict[str, int] = field(default_factory=dict)
    account_exhausted: bool = False


def build_normal_request(
    chunk_id: int,
    corpus_id: str,
    chunk_idx: int,
    chunk_text: str,
    model: str,
    system_prompt: str,
    *,
    math_protection: bool,
    contract_version: int = 1,
    domain_context: str | None = None,
    allow_reorder: bool = False,
) -> NormalRequest:
    """Build the same line the batch builder would have written.

    With ``math_protection`` enabled this is byte-for-byte the protected
    batch request (masked target + contract version).  Without it, it is the
    legacy ``protected_math`` request.  The manifest stays in memory so the
    response can be validated and restored without a second mask pass.
    """
    if not isinstance(chunk_text, str):
        raise TypeError("chunk_text must be str")
    if math_protection:
        if contract_version != 1:
            raise ValueError("unsupported math protection contract version")
        mask_result = mask(chunk_text)
        line = build_batch_line(
            corpus_id,
            chunk_idx,
            chunk_text,
            model,
            system_prompt,
            mask_result=mask_result,
            domain_context=domain_context,
        )
        return NormalRequest(
            chunk_id=chunk_id,
            source_text=chunk_text,
            line=line,
            protection_mode=mask_result.mode.value,
            manifest=mask_result.manifest,
            allow_reorder=allow_reorder,
        )
    line = build_batch_line(
        corpus_id,
        chunk_idx,
        chunk_text,
        model,
        system_prompt,
        domain_context=domain_context,
    )
    return NormalRequest(
        chunk_id=chunk_id,
        source_text=chunk_text,
        line=line,
        protection_mode=ProtectionMode.PLAIN.value,
        manifest=None,
    )


def _response_content(response) -> str | None:
    try:
        content = response.choices[0].message.content
    except (AttributeError, IndexError, TypeError):
        return None
    if isinstance(content, str):
        return content
    # Some OpenAI-compatible servers return content parts. Join the text parts
    # rather than inventing a schema.
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                text = item.get("text")
            else:
                text = getattr(item, "text", None)
            if isinstance(text, str):
                parts.append(text)
        return "".join(parts) if parts else None
    return None


def _usage_dict(response) -> dict[str, int]:
    usage = getattr(response, "usage", None)
    if usage is None:
        return {}
    if isinstance(usage, dict):
        return {str(k): int(v) for k, v in usage.items() if isinstance(v, int)}
    data = {}
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = getattr(usage, key, None)
        if isinstance(value, int):
            data[key] = value
    return data


def _failure(
    request: NormalRequest,
    reason: str,
    *,
    raw_fa: str | None = None,
    usage: dict[str, int] | None = None,
    account_exhausted: bool = False,
) -> NormalTranslationResult:
    return NormalTranslationResult(
        chunk_id=request.chunk_id,
        source_text=request.source_text,
        raw_fa=raw_fa,
        success=False,
        error_reason=reason,
        protection_mode=request.protection_mode,
        manifest=request.manifest,
        usage=usage or {},
        account_exhausted=account_exhausted,
    )


def translate_normal_request(
    client,
    request: NormalRequest,
    *,
    fail_key: str = "__TRANSLATION_FAILED__",
    extra_body: dict | None = None,
) -> NormalTranslationResult:
    """Send one exact batch-line body as a synchronous chat completion."""
    if not request.source_text.strip():
        return _failure(request, "empty_source")

    body = request.line.get("body")
    if not isinstance(body, dict):
        return _failure(request, "invalid_request_body")

    # `extra_body` is merged by the SDK into the JSON payload, so provider
    # specific knobs (reasoning_effort, chat_template_kwargs, ...) do not have
    # to be part of the batch-line body or the SDK method signature.
    call_kwargs = {**body, "extra_body": dict(extra_body)} if extra_body else body

    try:
        response = with_api_retry(
            lambda: client.chat.completions.create(**call_kwargs),
            f"chat completion {request.line.get('custom_id')}",
        )
    except Exception as exc:  # noqa: BLE001 - keep one chunk failure local
        reason = "rate_limit" if is_daily_limit_error(exc) else "api_error"
        logger.warning(
            "Normal translation request %s failed (%s): %s",
            request.line.get("custom_id"),
            type(exc).__name__,
            str(exc)[:300],
        )
        return _failure(
            request,
            reason,
            account_exhausted=is_daily_limit_error(exc),
        )

    usage = _usage_dict(response)
    content = _response_content(response)
    if not isinstance(content, str) or not content.strip():
        return _failure(request, "provider_output_invalid", usage=usage)

    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        return _failure(
            request,
            "provider_output_invalid",
            raw_fa=content,
            usage=usage,
        )
    fa = data.get("fa") if isinstance(data, dict) else None
    if not isinstance(fa, str) or not fa.strip() or fa == fail_key:
        return _failure(
            request,
            "provider_output_invalid",
            raw_fa=fa if isinstance(fa, str) else None,
            usage=usage,
        )

    # PostgreSQL text/varchar cannot store NUL bytes.
    fa = fa.replace("\x00", "")

    if request.manifest is not None:
        validation = validate_protected(
            fa, request.manifest, allow_reorder=request.allow_reorder
        )
        if not validation.accepted:
            return _failure(
                request,
                validation.reason or "restoration_mismatch",
                raw_fa=fa,
                usage=usage,
            )
        try:
            restored = restore(
                fa, request.manifest, allow_reorder=request.allow_reorder
            )
        except MathProtectionError:
            return _failure(
                request,
                "restoration_mismatch",
                raw_fa=fa,
                usage=usage,
            )
        return NormalTranslationResult(
            chunk_id=request.chunk_id,
            source_text=request.source_text,
            raw_fa=fa,
            fa_text=restored,
            success=True,
            protection_mode=request.protection_mode,
            manifest=request.manifest,
            usage=usage,
        )

    legacy = validate_restored_candidate(request.source_text, fa)
    if not legacy.accepted:
        return _failure(
            request,
            "legacy_raw_math_mismatch",
            raw_fa=fa,
            usage=usage,
        )
    return NormalTranslationResult(
        chunk_id=request.chunk_id,
        source_text=request.source_text,
        raw_fa=fa,
        fa_text=fa,
        success=True,
        protection_mode=request.protection_mode,
        manifest=None,
        usage=usage,
    )


class NormalTranslator:
    """Thread-safe runner for synchronous chat-completion translation."""

    def __init__(
        self,
        client,
        config: NormalConfig,
        *,
        fail_key: str = "__TRANSLATION_FAILED__",
    ):
        self.client = client
        self.config = config
        self.fail_key = fail_key

    def translate(self, request: NormalRequest) -> NormalTranslationResult:
        return translate_normal_request(
            self.client,
            request,
            fail_key=self.fail_key,
            extra_body=self.config.extra_body,
        )

    def translate_many(
        self,
        requests: list[NormalRequest],
        on_result=None,
    ) -> list[NormalTranslationResult]:
        """Translate requests concurrently, preserving input order.

        ``on_result`` is invoked once per completed request, in completion order,
        so a caller can persist progress without waiting for the whole batch. It
        must not raise; the ordered list is still returned for callers that only
        want the batch.
        """
        if not requests:
            return []
        if self.config.workers <= 1 or len(requests) == 1:
            results = [self.translate(request) for request in requests]
            if on_result is not None:
                for result in results:
                    on_result(result)
            return results

        results: dict[int, NormalTranslationResult] = {}
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=self.config.workers
        ) as pool:
            futures = {
                pool.submit(self.translate, request): idx
                for idx, request in enumerate(requests)
            }
            for future in concurrent.futures.as_completed(futures):
                idx = futures[future]
                result = future.result()
                results[idx] = result
                if on_result is not None:
                    on_result(result)
        return [results[i] for i in range(len(requests))]
