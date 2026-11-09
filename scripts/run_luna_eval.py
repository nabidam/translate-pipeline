#!/usr/bin/env python3
"""Run translation evaluation on verified chunks using OpenAI Batch API with GPT-6 Luna (effort=off).

Mimics the pipeline's actual Batch API workflow:
  1. Reads verified candidate chunks from scripts/out/eval_samples_candidate.csv.
  2. Applies math protection masking (mp.mask) and constructs a 10-request JSONL batch file.
  3. Uploads the batch file to OpenAI (/v1/files) and submits the batch job (/v1/batches)
     using model "gpt-6-luna" and reasoning effort "none" (effort=off).
  4. Saves durable batch state (batch_id, input_file_id, status, items, manifests)
     to scripts/out/.luna_batch_state.json for crash resilience.
  5. Polls OpenAI Batch API until completion with progress reporting and backoff.
     - CRASH RECOVERY: If killed, interrupted, or restarted, the script detects the
       in-flight batch state and automatically resumes polling/downloading without
       re-submitting a duplicate batch.
  6. Upon completion, downloads the output file, restores math protection tokens byte-for-byte,
     saves the translations to scripts/out/eval_results_gpt4o_vs_gpt6_luna.csv,
     and generates an interactive side-by-side comparison HTML report:
     scripts/out/eval_report_gpt4o_vs_gpt6_luna.html.

Usage:
    # Default: Submits 10-request batch or resumes an existing in-flight batch:
    uv run python scripts/run_luna_eval.py

    # Check status of in-flight batch without blocking:
    uv run python scripts/run_luna_eval.py --status-only

    # Force creating and submitting a brand new batch (ignores prior state):
    uv run python scripts/run_luna_eval.py --force-new

    # Recover/wait for an explicit batch ID:
    uv run python scripts/run_luna_eval.py --batch-id batch_abc123

    # Adjust polling interval (in seconds):
    uv run python scripts/run_luna_eval.py --poll-interval 20
"""

from __future__ import annotations

import argparse
import csv
import datetime
import html
import json
import logging
import os
import re
import sys
import time
from typing import Any

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

from dotenv import load_dotenv
import httpx
import openai
from openai import OpenAI
import yaml

from codex_translator import map_reasoning_effort
import math_protection as mp
from translate_accounts import _make_client_for_env, resolve_key_envs
from translate_batch import RESPONSE_FORMAT, build_system_prompt, with_api_retry
from worker_syncer import _load_manifest_v1

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("run_luna_eval")

DEFAULT_MODEL = "gpt-6-luna"
DEFAULT_EFFORT = "off"  # maps to 'none' in API
DEFAULT_STATE_FILE = os.path.join(REPO_ROOT, "scripts", "out", ".luna_batch_state.json")
DEFAULT_BATCH_FILE = os.path.join(REPO_ROOT, "scripts", "out", "eval_batch_luna_10.jsonl")
DEFAULT_CANDIDATE_CSV = os.path.join(REPO_ROOT, "scripts", "out", "eval_samples_candidate.csv")
DEFAULT_RESULTS_CSV = os.path.join(REPO_ROOT, "scripts", "out", "eval_results_gpt4o_vs_gpt6_luna.csv")
DEFAULT_REPORT_HTML = os.path.join(REPO_ROOT, "scripts", "out", "eval_report_gpt4o_vs_gpt6_luna.html")


def _load_config(config_path: str) -> dict:
    if os.path.exists(config_path):
        with open(config_path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    return {}


def _word_count(text: str) -> int:
    if not text:
        return 0
    return len(re.findall(r"\w+", text))


def _save_state(state_path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(state_path)), exist_ok=True)
    with open(state_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def _load_state(state_path: str) -> dict | None:
    if os.path.exists(state_path):
        try:
            with open(state_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as exc:
            logger.warning(f"Could not read state file {state_path}: {exc}")
    return None


def get_openai_client(
    cfg: dict,
    env_override: str | None = None,
    proxy_override: str | None = None,
) -> tuple[OpenAI, str]:
    """Resolve an OpenAI client matching pipeline configuration and account rotation."""
    llm_cfg = cfg.get("llm", {})
    envs = resolve_key_envs(llm_cfg)
    disabled = set(llm_cfg.get("disabled_keys", []))

    if env_override:
        selected_env = env_override
    else:
        active_envs = [e for e in envs if e not in disabled and os.environ.get(e)]
        if not active_envs:
            if os.environ.get("OPENAI_API_KEY"):
                active_envs = ["OPENAI_API_KEY"]
            elif any(os.environ.get(e) for e in envs):
                active_envs = [e for e in envs if os.environ.get(e)]
            else:
                raise RuntimeError(
                    f"No OpenAI API key found in environment! Checked: {envs} and OPENAI_API_KEY"
                )
        selected_env = active_envs[0]

    proxy = (
        proxy_override
        or llm_cfg.get("proxy")
        or (os.environ.get(llm_cfg["proxy_env"]) if llm_cfg.get("proxy_env") else None)
        or cfg.get("codex", {}).get("proxy")
        or os.environ.get("HTTPS_PROXY")
        or os.environ.get("HTTP_PROXY")
        or "http://127.0.0.1:10808"
    )

    llm_copy = dict(llm_cfg)
    if proxy:
        llm_copy["proxy"] = proxy

    logger.info(
        f"Initializing OpenAI client using key '{selected_env}', base_url='{llm_copy.get('base_url', 'https://api.openai.com/v1')}', proxy='{proxy}'"
    )
    client = _make_client_for_env(llm_copy, selected_env)
    return client, selected_env


def build_luna_batch_lines(
    records: list[dict],
    model: str,
    effort: str,
    system_prompt: str,
    math_protection: bool = True,
) -> tuple[list[dict], dict[str, str]]:
    """Build Batch API request lines mimicking the pipeline's exact JSON contract."""
    batch_lines = []
    manifests: dict[str, str] = {}
    reasoning_param = map_reasoning_effort(effort)

    for r in records:
        custom_id = str(r["id"])
        source_text = r["source_text"]

        if math_protection:
            mask_res = mp.mask(source_text)
            masked_text = mask_res.masked_text
            manifest = mask_res.manifest
            if manifest is not None:
                manifests[custom_id] = manifest.to_json()
        else:
            masked_text = source_text

        payload: dict[str, Any] = {"target": masked_text}
        if math_protection and custom_id in manifests:
            payload["math_contract_version"] = 1

        body: dict[str, Any] = {
            "model": model,
            "temperature": 0,
            "response_format": RESPONSE_FORMAT,
            "messages": [
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": json.dumps(
                        payload,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                },
            ],
        }

        # Reasoning effort: "none" for effort=off
        if reasoning_param:
            body["reasoning_effort"] = reasoning_param

        batch_lines.append({
            "custom_id": custom_id,
            "method": "POST",
            "url": "/v1/chat/completions",
            "body": body,
        })

    return batch_lines, manifests


def submit_batch_job(
    client: OpenAI,
    batch_lines: list[dict],
    batch_file_path: str,
) -> tuple[Any, Any]:
    """Write lines to JSONL, upload to /v1/files, and create batch job via /v1/batches."""
    os.makedirs(os.path.dirname(os.path.abspath(batch_file_path)), exist_ok=True)
    with open(batch_file_path, "w", encoding="utf-8") as f:
        for line in batch_lines:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")

    logger.info(f"Uploading batch file ({len(batch_lines)} requests) to OpenAI...")
    with open(batch_file_path, "rb") as fh:
        input_file = with_api_retry(
            lambda: client.files.create(file=fh, purpose="batch"),
            "files.create payload upload",
        )
    logger.info(f"Uploaded batch file successfully: input_file_id={input_file.id}")

    logger.info("Submitting batch job to OpenAI Batch API (/v1/chat/completions, 24h window)...")
    batch_job = with_api_retry(
        lambda: client.batches.create(
            input_file_id=input_file.id,
            endpoint="/v1/chat/completions",
            completion_window="24h",
        ),
        "batches.create submission",
    )
    logger.info(f"Batch job created: id={batch_job.id}, status={batch_job.status}")
    return input_file, batch_job


def poll_batch_completion(
    client: OpenAI,
    batch_id: str,
    state_file: str,
    poll_interval: int = 15,
) -> Any:
    """Poll batch status until terminal state, updating state file on each cycle."""
    logger.info(f"Beginning poll loop for batch {batch_id} (interval: {poll_interval}s)...")
    t0 = time.time()

    while True:
        job = with_api_retry(
            lambda: client.batches.retrieve(batch_id),
            f"retrieve batch {batch_id}",
        )
        elapsed = round(time.time() - t0, 1)

        counts = job.request_counts
        total = counts.total if counts else 0
        completed = counts.completed if counts else 0
        failed = counts.failed if counts else 0

        logger.info(
            f"[{datetime.datetime.now().strftime('%H:%M:%S')}] Batch {batch_id} status: {job.status} "
            f"(progress: {completed}/{total} completed, {failed} failed) | Elapsed: {elapsed}s"
        )

        # Update persistent state
        state = _load_state(state_file) or {}
        state["status"] = job.status
        state["output_file_id"] = getattr(job, "output_file_id", None)
        state["error_file_id"] = getattr(job, "error_file_id", None)
        state["last_polled_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        state["completed_count"] = completed
        state["failed_count"] = failed
        _save_state(state_file, state)

        if job.status == "completed":
            logger.info(f"Batch {batch_id} COMPLETED successfully on OpenAI!")
            return job
        elif job.status in ("failed", "expired", "cancelled"):
            logger.error(f"Batch {batch_id} terminated with status: {job.status}")
            if getattr(job, "error_file_id", None):
                try:
                    err_text = client.files.content(job.error_file_id).text
                    logger.error(f"Batch error details:\n{err_text}")
                except Exception:
                    pass
            raise RuntimeError(f"Batch job failed on OpenAI with status: '{job.status}'")

        time.sleep(poll_interval)


def process_batch_results(
    client: OpenAI,
    job: Any,
    records: list[dict],
    manifests: dict[str, str],
    fail_key: str = "__TRANSLATION_FAILED__",
) -> list[dict]:
    """Download output file, unmask math tokens byte-for-byte, and build evaluation records."""
    if not job.output_file_id:
        raise RuntimeError(f"Batch {job.id} has no output_file_id!")

    logger.info(f"Downloading results file: {job.output_file_id}...")
    output_content = with_api_retry(
        lambda: client.files.content(job.output_file_id).text,
        f"download output {job.output_file_id}",
    )

    outputs_by_custom_id: dict[str, dict] = {}
    for line in output_content.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        cid = obj.get("custom_id")
        if cid:
            outputs_by_custom_id[cid] = obj

    # Also check error file if present
    errors_by_custom_id: dict[str, str] = {}
    if getattr(job, "error_file_id", None):
        try:
            err_content = client.files.content(job.error_file_id).text
            for line in err_content.splitlines():
                if not line.strip():
                    continue
                try:
                    err_obj = json.loads(line)
                    cid = err_obj.get("custom_id")
                    if cid:
                        errors_by_custom_id[cid] = str(err_obj.get("error", "batch_item_error"))
                except Exception:
                    pass
        except Exception as exc:
            logger.warning(f"Failed to read error file: {exc}")

    eval_records = []
    for r in records:
        cid = str(r["id"])
        out_obj = outputs_by_custom_id.get(cid)
        err_msg = errors_by_custom_id.get(cid)

        fa_text: str | None = None
        raw_fa: str | None = None
        success = False
        tokens = {"prompt": 0, "completion": 0, "reasoning": 0}

        if out_obj and not err_msg:
            resp = out_obj.get("response")
            if resp and resp.get("status_code") == 200:
                body = resp.get("body", {})
                choices = body.get("choices", [])
                if choices:
                    content_str = choices[0].get("message", {}).get("content", "")
                    try:
                        parsed = json.loads(content_str)
                        raw_fa = parsed.get("fa", "")
                    except Exception:
                        raw_fa = content_str

                    if raw_fa:
                        raw_fa = raw_fa.replace("\x00", "")
                        # Restore math if protected manifest exists
                        if cid in manifests:
                            try:
                                manifest_obj = _load_manifest_v1(manifests[cid])
                                fa_text = mp.restore(raw_fa, manifest_obj)
                            except Exception as exc:
                                logger.warning(f"Math restoration failed for {cid}: {exc}")
                                fa_text = raw_fa
                        else:
                            fa_text = raw_fa

                        success = bool(fa_text and fa_text != fail_key)

                usage = body.get("usage", {})
                tokens = {
                    "prompt": usage.get("prompt_tokens", 0),
                    "completion": usage.get("completion_tokens", 0),
                    "reasoning": usage.get("completion_tokens_details", {}).get("reasoning_tokens", 0),
                }
            else:
                err_msg = f"HTTP {resp.get('status_code') if resp else 'NoResponse'}"

        source_words = _word_count(r["source_text"])
        gpt4o_chars = len(r.get("gpt4o_mini_translation") or "")
        luna_chars = len(fa_text or "")

        eval_records.append({
            "id": cid,
            "chunk_id": r.get("chunk_id", ""),
            "document_id": r.get("document_id", ""),
            "chunk_idx": r.get("chunk_idx", ""),
            "domain": r.get("domain", "General"),
            "source_text": r["source_text"],
            "gpt4o_mini_translation": r.get("gpt4o_mini_translation", ""),
            "gpt6_luna_translation": fa_text or "",
            "luna_success": success,
            "luna_error": err_msg or ("empty_translation" if not success else ""),
            "luna_duration_sec": 0.0,
            "luna_prompt_tokens": tokens["prompt"],
            "luna_completion_tokens": tokens["completion"],
            "luna_reasoning_tokens": tokens["reasoning"],
            "source_words": source_words,
            "gpt4o_chars": gpt4o_chars,
            "luna_chars": luna_chars,
            "char_diff": luna_chars - gpt4o_chars,
        })

    return eval_records


def generate_comparison_html(
    eval_records: list[dict],
    out_html: str,
    meta: dict[str, Any],
) -> None:
    """Generate a side-by-side human evaluation HTML dashboard."""
    os.makedirs(os.path.dirname(os.path.abspath(out_html)), exist_ok=True)

    items_html = []
    total_prompt_tok = sum(r.get("luna_prompt_tokens", 0) for r in eval_records)
    total_completion_tok = sum(r.get("luna_completion_tokens", 0) for r in eval_records)
    total_reasoning_tok = sum(r.get("luna_reasoning_tokens", 0) for r in eval_records)
    successful_luna = sum(1 for r in eval_records if r.get("luna_success"))

    for idx, r in enumerate(eval_records, 1):
        chunk_id = html.escape(str(r["id"]))
        domain = html.escape(r.get("domain", "General"))
        src_text = r["source_text"]
        gpt4o_text = r.get("gpt4o_mini_translation") or ""
        luna_text = r.get("gpt6_luna_translation") or ""

        src_words = _word_count(src_text)
        src_chars = len(src_text)
        gpt4o_chars = len(gpt4o_text)
        luna_chars = len(luna_text)
        char_diff = luna_chars - gpt4o_chars
        diff_badge = f"+{char_diff}" if char_diff > 0 else f"{char_diff}"
        diff_class = "diff-pos" if char_diff > 0 else ("diff-neg" if char_diff < 0 else "diff-zero")

        p_tok = r.get("luna_prompt_tokens", 0)
        c_tok = r.get("luna_completion_tokens", 0)
        r_tok = r.get("luna_reasoning_tokens", 0)
        luna_success = r.get("luna_success", False)
        luna_error = html.escape(str(r.get("luna_error") or ""))

        def _hl_math(raw: str) -> str:
            escaped = html.escape(raw)
            return re.sub(
                r"(\$[^$]+\$|\\\([^)]+\\\)|\\\[[^]]+\\\]|__QP_MATH_\d+__)",
                r'<span class="math-token">\1</span>',
                escaped,
            )

        src_hl = _hl_math(src_text)
        gpt4o_hl = _hl_math(gpt4o_text)
        luna_hl = _hl_math(luna_text) if luna_success else f'<span class="error-msg">Batch Error: {luna_error}</span>'

        status_badge = (
            '<span class="badge badge-success">Luna OK</span>'
            if luna_success
            else f'<span class="badge badge-error">Luna Failed</span>'
        )

        card = f"""
        <div class="eval-card" id="card-{idx}" data-chunk-id="{chunk_id}" data-domain="{domain}">
            <div class="card-header">
                <div class="header-left">
                    <span class="card-num">#{idx}</span>
                    <span class="chunk-title">Chunk <strong>{chunk_id}</strong></span>
                    <span class="badge domain-badge">{domain}</span>
                    {status_badge}
                </div>
                <div class="header-telemetry">
                    <span>Source: <strong>{src_words}</strong> words</span>
                    <span>Luna Tokens: <code>in={p_tok}</code> <code>out={c_tok}</code> <code>reason={r_tok}</code></span>
                    <span>Length Delta: <span class="delta-badge {diff_class}">{diff_badge} chars</span></span>
                </div>
            </div>

            <div class="comparison-grid">
                <!-- Column 1: Source -->
                <div class="grid-col col-source">
                    <div class="col-header">
                        <div class="col-title"><span class="icon">📖</span> Source Text (Academic)</div>
                        <div class="col-meta">{src_chars} chars | {src_words} words</div>
                    </div>
                    <div class="col-content ltr-text">{src_hl}</div>
                </div>

                <!-- Column 2: GPT-4o-mini -->
                <div class="grid-col col-baseline">
                    <div class="col-header">
                        <div class="col-title"><span class="icon">🔵</span> gpt-4o-mini (Production Baseline)</div>
                        <div class="col-meta">{gpt4o_chars} chars</div>
                    </div>
                    <div class="col-content rtl-text">{gpt4o_hl}</div>
                </div>

                <!-- Column 3: GPT-6 Luna -->
                <div class="grid-col col-evaluated">
                    <div class="col-header">
                        <div class="col-title"><span class="icon">🟣</span> gpt-6-luna (effort=off, Batch API)</div>
                        <div class="col-meta">{luna_chars} chars</div>
                    </div>
                    <div class="col-content rtl-text">{luna_hl}</div>
                </div>
            </div>

            <!-- Manual Evaluation Toolbar per Item -->
            <div class="eval-toolbar">
                <div class="toolbar-verdict">
                    <span class="toolbar-label">Evaluation Verdict:</span>
                    <div class="verdict-buttons" data-item="{idx}">
                        <button type="button" class="btn-verdict btn-gpt4o" onclick="setVerdict({idx}, 'gpt4o_mini')">
                            🔵 GPT-4o-mini Better
                        </button>
                        <button type="button" class="btn-verdict btn-tie" onclick="setVerdict({idx}, 'tie')">
                            ⚪ Equal / Tied
                        </button>
                        <button type="button" class="btn-verdict btn-luna" onclick="setVerdict({idx}, 'gpt6_luna')">
                            🟣 GPT-6 Luna Better
                        </button>
                    </div>
                </div>

                <div class="toolbar-notes">
                    <input type="text" class="notes-input" id="notes-{idx}"
                           placeholder="Reviewer notes (e.g. terminology fluency, formula preservation, omissions...)"
                           onchange="saveNote({idx})">
                </div>
            </div>
        </div>
        """
        items_html.append(card)

    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    batch_id_str = html.escape(str(meta.get("batch_id", "N/A")))

    html_page = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Model Evaluation: gpt-4o-mini vs gpt-6-luna (effort=off, Batch API)</title>
    <style>
        :root {{
            --bg-page: #f1f5f9;
            --surface: #ffffff;
            --border: #e2e8f0;
            --border-hover: #cbd5e1;
            --text-main: #0f172a;
            --text-sub: #475569;
            --text-muted: #64748b;
            --gpt4o-color: #2563eb;
            --gpt4o-bg: #eff6ff;
            --luna-color: #7c3aed;
            --luna-bg: #f5f3ff;
            --tie-color: #475569;
            --tie-bg: #f8fafc;
            --success: #16a34a;
            --error: #dc2626;
            --code-bg: #e2e8f0;
        }}

        * {{
            box-sizing: border-box;
            margin: 0;
            padding: 0;
        }}

        body {{
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
            background-color: var(--bg-page);
            color: var(--text-main);
            line-height: 1.6;
            padding: 24px;
        }}

        .layout-container {{
            max-width: 1600px;
            margin: 0 auto;
        }}

        header.dashboard-header {{
            background: var(--surface);
            border: 1px solid var(--border);
            border-radius: 14px;
            padding: 28px 36px;
            margin-bottom: 24px;
            box-shadow: 0 2px 4px rgba(0,0,0,0.04);
        }}

        .header-headline {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            flex-wrap: wrap;
            gap: 16px;
            margin-bottom: 20px;
        }}

        h1 {{
            font-size: 1.65rem;
            font-weight: 700;
            color: var(--text-main);
            display: flex;
            align-items: center;
            gap: 12px;
        }}

        .kpi-row {{
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
            gap: 16px;
            margin-bottom: 24px;
        }}

        .kpi-card {{
            background: #f8fafc;
            border: 1px solid var(--border);
            border-radius: 10px;
            padding: 16px 20px;
        }}

        .kpi-label {{
            font-size: 0.8rem;
            font-weight: 600;
            text-transform: uppercase;
            letter-spacing: 0.5px;
            color: var(--text-muted);
            margin-bottom: 4px;
        }}

        .kpi-value {{
            font-size: 1.4rem;
            font-weight: 700;
            color: var(--text-main);
        }}

        .kpi-subtext {{
            font-size: 0.8rem;
            color: var(--text-sub);
            margin-top: 4px;
        }}

        .scoreboard-panel {{
            background: #fdfdfd;
            border: 2px dashed #cbd5e1;
            border-radius: 10px;
            padding: 16px 20px;
            display: flex;
            align-items: center;
            justify-content: space-between;
            flex-wrap: wrap;
            gap: 16px;
        }}

        .scoreboard-tallies {{
            display: flex;
            align-items: center;
            gap: 20px;
            flex-wrap: wrap;
        }}

        .tally-badge {{
            font-size: 0.95rem;
            font-weight: 600;
            padding: 6px 14px;
            border-radius: 8px;
            display: flex;
            align-items: center;
            gap: 8px;
        }}

        .tally-gpt4o {{
            background: var(--gpt4o-bg);
            color: var(--gpt4o-color);
            border: 1px solid #bfdbfe;
        }}

        .tally-tie {{
            background: var(--tie-bg);
            color: var(--tie-color);
            border: 1px solid #cbd5e1;
        }}

        .tally-luna {{
            background: var(--luna-bg);
            color: var(--luna-color);
            border: 1px solid #ddd6fe;
        }}

        .action-btns {{
            display: flex;
            gap: 10px;
        }}

        .btn {{
            font-size: 0.85rem;
            font-weight: 600;
            padding: 8px 14px;
            border-radius: 8px;
            border: 1px solid var(--border);
            background: var(--surface);
            cursor: pointer;
            transition: all 0.15s ease;
        }}

        .btn:hover {{
            background: #f1f5f9;
            border-color: #94a3b8;
        }}

        .btn-primary {{
            background: #2563eb;
            color: #ffffff;
            border-color: #1d4ed8;
        }}

        .btn-primary:hover {{
            background: #1d4ed8;
        }}

        .eval-card {{
            background: var(--surface);
            border: 1px solid var(--border);
            border-radius: 14px;
            margin-bottom: 28px;
            box-shadow: 0 2px 4px rgba(0,0,0,0.03);
            overflow: hidden;
            transition: border-color 0.2s ease, box-shadow 0.2s ease;
        }}

        .eval-card:hover {{
            border-color: var(--border-hover);
            box-shadow: 0 4px 8px rgba(0,0,0,0.05);
        }}

        .eval-card.voted-gpt4o {{
            border-left: 6px solid var(--gpt4o-color);
        }}

        .eval-card.voted-tie {{
            border-left: 6px solid var(--tie-color);
        }}

        .eval-card.voted-luna {{
            border-left: 6px solid var(--luna-color);
        }}

        .card-header {{
            background: #f8fafc;
            border-bottom: 1px solid var(--border);
            padding: 14px 24px;
            display: flex;
            justify-content: space-between;
            align-items: center;
            flex-wrap: wrap;
            gap: 12px;
        }}

        .header-left {{
            display: flex;
            align-items: center;
            gap: 12px;
            flex-wrap: wrap;
        }}

        .card-num {{
            font-size: 1.15rem;
            font-weight: 700;
            color: var(--luna-color);
        }}

        .chunk-title strong {{
            color: var(--text-main);
        }}

        .badge {{
            font-size: 0.75rem;
            font-weight: 600;
            padding: 2px 8px;
            border-radius: 6px;
            text-transform: uppercase;
        }}

        .domain-badge {{
            background: #e0e7ff;
            color: #3730a3;
        }}

        .badge-success {{
            background: #dcfce7;
            color: #15803d;
        }}

        .badge-error {{
            background: #fee2e2;
            color: #b91c1c;
        }}

        .header-telemetry {{
            display: flex;
            align-items: center;
            gap: 16px;
            font-size: 0.85rem;
            color: var(--text-muted);
            flex-wrap: wrap;
        }}

        .header-telemetry code {{
            background: var(--code-bg);
            padding: 1px 5px;
            border-radius: 4px;
            color: var(--text-main);
        }}

        .delta-badge {{
            font-weight: 700;
            padding: 2px 6px;
            border-radius: 4px;
            font-size: 0.8rem;
        }}

        .diff-pos {{
            background: #f0fdf4;
            color: #15803d;
        }}

        .diff-neg {{
            background: #fef2f2;
            color: #b91c1c;
        }}

        .diff-zero {{
            background: #f1f5f9;
            color: #475569;
        }}

        .comparison-grid {{
            display: grid;
            grid-template-columns: 1fr 1fr 1fr;
            border-bottom: 1px solid var(--border);
        }}

        @media (max-width: 1100px) {{
            .comparison-grid {{
                grid-template-columns: 1fr;
            }}
            .grid-col:not(:last-child) {{
                border-bottom: 1px solid var(--border);
                border-right: none !important;
            }}
        }}

        .grid-col {{
            padding: 20px 24px;
        }}

        .col-source {{
            border-right: 1px solid var(--border);
            background: #ffffff;
        }}

        .col-baseline {{
            border-right: 1px solid var(--border);
            background: #fcfdfe;
        }}

        .col-evaluated {{
            background: #fafafa;
        }}

        .col-header {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 14px;
            padding-bottom: 8px;
            border-bottom: 1px solid #f1f5f9;
        }}

        .col-title {{
            font-size: 0.85rem;
            font-weight: 700;
            letter-spacing: 0.3px;
            display: flex;
            align-items: center;
            gap: 6px;
        }}

        .col-source .col-title {{
            color: var(--text-sub);
        }}

        .col-baseline .col-title {{
            color: var(--gpt4o-color);
        }}

        .col-evaluated .col-title {{
            color: var(--luna-color);
        }}

        .col-meta {{
            font-size: 0.8rem;
            color: var(--text-muted);
        }}

        .col-content {{
            font-size: 0.98rem;
            line-height: 1.85;
            white-space: pre-wrap;
            word-break: break-word;
        }}

        .ltr-text {{
            direction: ltr;
            text-align: left;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            color: #1e293b;
        }}

        .rtl-text {{
            direction: rtl;
            text-align: right;
            font-family: "Vazirmatn", "Tahoma", "Segoe UI", sans-serif;
            color: #0f172a;
        }}

        .math-token {{
            background: #fef3c7;
            color: #92400e;
            padding: 1px 4px;
            border-radius: 4px;
            font-family: "Courier New", monospace;
            font-size: 0.9em;
        }}

        .error-msg {{
            color: #dc2626;
            font-style: italic;
        }}

        .eval-toolbar {{
            background: #f8fafc;
            padding: 14px 24px;
            display: flex;
            align-items: center;
            justify-content: space-between;
            flex-wrap: wrap;
            gap: 16px;
        }}

        .toolbar-verdict {{
            display: flex;
            align-items: center;
            gap: 12px;
            flex-wrap: wrap;
        }}

        .toolbar-label {{
            font-size: 0.85rem;
            font-weight: 600;
            color: var(--text-sub);
        }}

        .verdict-buttons {{
            display: flex;
            gap: 8px;
        }}

        .btn-verdict {{
            font-size: 0.85rem;
            font-weight: 600;
            padding: 6px 12px;
            border-radius: 6px;
            border: 1px solid var(--border);
            background: var(--surface);
            cursor: pointer;
            transition: all 0.15s ease;
        }}

        .btn-verdict:hover {{
            background: #f1f5f9;
        }}

        .btn-verdict.active-gpt4o {{
            background: var(--gpt4o-color);
            color: #ffffff;
            border-color: #1d4ed8;
        }}

        .btn-verdict.active-tie {{
            background: var(--tie-color);
            color: #ffffff;
            border-color: #334155;
        }}

        .btn-verdict.active-luna {{
            background: var(--luna-color);
            color: #ffffff;
            border-color: #6d28d9;
        }}

        .toolbar-notes {{
            flex: 1;
            min-width: 280px;
        }}

        .notes-input {{
            width: 100%;
            padding: 6px 12px;
            border: 1px solid var(--border);
            border-radius: 6px;
            font-size: 0.85rem;
            color: var(--text-main);
            background: var(--surface);
        }}

        .notes-input:focus {{
            outline: none;
            border-color: var(--luna-color);
            box-shadow: 0 0 0 2px rgba(124, 58, 237, 0.15);
        }}

        footer.report-footer {{
            text-align: center;
            font-size: 0.85rem;
            color: var(--text-muted);
            margin-top: 40px;
            padding: 24px 0;
            border-top: 1px solid var(--border);
        }}
    </style>
</head>
<body>
    <div class="layout-container">
        <header class="dashboard-header">
            <div class="header-headline">
                <h1>⚖️ Model Translation Evaluation Dashboard</h1>
                <span style="font-size: 0.85rem; color: var(--text-muted);">Generated: {now_str}</span>
            </div>

            <div class="kpi-row">
                <div class="kpi-card">
                    <div class="kpi-label">Chunks Evaluated</div>
                    <div class="kpi-value">{len(eval_records)}</div>
                    <div class="kpi-subtext">Success: {successful_luna}/{len(eval_records)}</div>
                </div>
                <div class="kpi-card">
                    <div class="kpi-label">Evaluated Model</div>
                    <div class="kpi-value" style="color: var(--luna-color); font-size: 1.25rem;">gpt-6-luna</div>
                    <div class="kpi-subtext">Batch API | Reasoning: <strong>off (none)</strong></div>
                </div>
                <div class="kpi-card">
                    <div class="kpi-label">Baseline Model</div>
                    <div class="kpi-value" style="color: var(--gpt4o-color); font-size: 1.25rem;">gpt-4o-mini</div>
                    <div class="kpi-subtext">Production Accepted Translations</div>
                </div>
                <div class="kpi-card">
                    <div class="kpi-label">OpenAI Batch ID</div>
                    <div class="kpi-value" style="font-size: 1.05rem; word-break: break-all;"><code>{batch_id_str}</code></div>
                    <div class="kpi-subtext">Status: COMPLETED</div>
                </div>
                <div class="kpi-card">
                    <div class="kpi-label">Luna Tokens</div>
                    <div class="kpi-value">{total_prompt_tok + total_completion_tok}</div>
                    <div class="kpi-subtext">In: {total_prompt_tok} | Out: {total_completion_tok} | Reason: {total_reasoning_tok}</div>
                </div>
            </div>

            <div class="scoreboard-panel">
                <div class="scoreboard-tallies">
                    <span style="font-weight: 700; font-size: 0.95rem;">Reviewer Scoreboard:</span>
                    <span class="tally-badge tally-gpt4o" id="tally-gpt4o">🔵 GPT-4o-mini Wins: <strong>0</strong></span>
                    <span class="tally-badge tally-tie" id="tally-tie">⚪ Ties / Equal: <strong>0</strong></span>
                    <span class="tally-badge tally-luna" id="tally-luna">🟣 GPT-6 Luna Wins: <strong>0</strong></span>
                    <span style="font-size: 0.85rem; color: var(--text-muted);" id="tally-progress">(0 / {len(eval_records)} evaluated)</span>
                </div>
                <div class="action-btns">
                    <button class="btn btn-primary" onclick="exportEvaluation()">💾 Export Evaluation (JSON)</button>
                    <button class="btn" onclick="clearEvaluation()">Reset Ratings</button>
                </div>
            </div>
        </header>

        <main>
            {"".join(items_html)}
        </main>

        <footer class="report-footer">
            Translations evaluated via OpenAI Batch API (<code>scripts/run_luna_eval.py</code>) | quick_pipeline / ru_papers_pipeline
        </footer>
    </div>

    <script>
        const STORAGE_KEY = "quick_pipeline_luna_eval_ratings";
        const TOTAL_ITEMS = {len(eval_records)};

        function loadSavedState() {{
            try {{
                const raw = localStorage.getItem(STORAGE_KEY);
                return raw ? JSON.parse(raw) : {{ verdicts: {{}}, notes: {{}} }};
            }} catch (e) {{
                return {{ verdicts: {{}}, notes: {{}} }};
            }}
        }}

        function saveState(state) {{
            try {{
                localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
            }} catch (e) {{}}
        }}

        function updateScoreboard() {{
            const state = loadSavedState();
            let count4o = 0, countTie = 0, countLuna = 0, evaluated = 0;

            for (let i = 1; i <= TOTAL_ITEMS; i++) {{
                const v = state.verdicts[i];
                if (v === 'gpt4o_mini') count4o++;
                else if (v === 'tie') countTie++;
                else if (v === 'gpt6_luna') countLuna++;
                if (v) evaluated++;

                const card = document.getElementById("card-" + i);
                if (card) {{
                    card.classList.remove("voted-gpt4o", "voted-tie", "voted-luna");
                    if (v === 'gpt4o_mini') card.classList.add("voted-gpt4o");
                    else if (v === 'tie') card.classList.add("voted-tie");
                    else if (v === 'gpt6_luna') card.classList.add("voted-luna");

                    const btn4o = card.querySelector(".btn-gpt4o");
                    const btnTie = card.querySelector(".btn-tie");
                    const btnLuna = card.querySelector(".btn-luna");
                    if (btn4o) btn4o.classList.toggle("active-gpt4o", v === 'gpt4o_mini');
                    if (btnTie) btnTie.classList.toggle("active-tie", v === 'tie');
                    if (btnLuna) btnLuna.classList.toggle("active-luna", v === 'gpt6_luna');

                    const notesInput = document.getElementById("notes-" + i);
                    if (notesInput && state.notes[i] !== undefined) {{
                        notesInput.value = state.notes[i];
                    }}
                }}
            }}

            document.getElementById("tally-gpt4o").innerHTML = `🔵 GPT-4o-mini Wins: <strong>${{count4o}}</strong>`;
            document.getElementById("tally-tie").innerHTML = `⚪ Ties / Equal: <strong>${{countTie}}</strong>`;
            document.getElementById("tally-luna").innerHTML = `🟣 GPT-6 Luna Wins: <strong>${{countLuna}}</strong>`;
            document.getElementById("tally-progress").innerText = `(${{evaluated}} / ${{TOTAL_ITEMS}} evaluated)`;
        }}

        function setVerdict(itemIdx, verdict) {{
            const state = loadSavedState();
            if (state.verdicts[itemIdx] === verdict) {{
                delete state.verdicts[itemIdx];
            }} else {{
                state.verdicts[itemIdx] = verdict;
            }}
            saveState(state);
            updateScoreboard();
        }}

        function saveNote(itemIdx) {{
            const state = loadSavedState();
            const input = document.getElementById("notes-" + itemIdx);
            if (input) {{
                state.notes[itemIdx] = input.value;
                saveState(state);
            }}
        }}

        function exportEvaluation() {{
            const state = loadSavedState();
            const payload = {{
                exported_at: new Date().toISOString(),
                total_chunks: TOTAL_ITEMS,
                state: state
            }};
            const blob = new Blob([JSON.stringify(payload, null, 2)], {{ type: "application/json" }});
            const url = URL.createObjectURL(blob);
            const a = document.createElement("a");
            a.href = url;
            a.download = `translation_eval_luna_vs_gpt4o_${{Date.now()}}.json`;
            a.click();
            URL.revokeObjectURL(url);
        }}

        function clearEvaluation() {{
            if (confirm("Reset all manual evaluation ratings and notes?")) {{
                localStorage.removeItem(STORAGE_KEY);
                location.reload();
            }}
        }}

        document.addEventListener("DOMContentLoaded", updateScoreboard);
    </script>
</body>
</html>
"""
    with open(out_html, "w", encoding="utf-8") as f:
        f.write(html_page)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--input-csv",
        default=DEFAULT_CANDIDATE_CSV,
        help=f"Input CSV containing verified chunks (default: {DEFAULT_CANDIDATE_CSV})",
    )
    parser.add_argument(
        "--config",
        default="config.yaml",
        help="Path to pipeline config.yaml (default: config.yaml)",
    )
    parser.add_argument(
        "--batch-file",
        default=DEFAULT_BATCH_FILE,
        help=f"JSONL batch file path (default: {DEFAULT_BATCH_FILE})",
    )
    parser.add_argument(
        "--state-file",
        default=DEFAULT_STATE_FILE,
        help=f"Persistent state file for crash recovery (default: {DEFAULT_STATE_FILE})",
    )
    parser.add_argument(
        "--out-csv",
        default=DEFAULT_RESULTS_CSV,
        help=f"Output CSV path for comparison results (default: {DEFAULT_RESULTS_CSV})",
    )
    parser.add_argument(
        "--out-html",
        default=DEFAULT_REPORT_HTML,
        help=f"Output HTML path for manual evaluation report (default: {DEFAULT_REPORT_HTML})",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"OpenAI model for evaluation (default: {DEFAULT_MODEL})",
    )
    parser.add_argument(
        "--effort",
        default=DEFAULT_EFFORT,
        help="Reasoning effort: 'off' / 'none' (default: off)",
    )
    parser.add_argument(
        "--proxy",
        default=None,
        help="HTTP/HTTPS proxy URL override",
    )
    parser.add_argument(
        "--poll-interval",
        type=int,
        default=15,
        help="Seconds between batch status polling checks (default: 15)",
    )
    parser.add_argument(
        "--source-lang",
        default=None,
        help="Source language for prompt: 'ru' or 'en' (default: from config or ru)",
    )
    parser.add_argument(
        "--no-math-protection",
        action="store_true",
        help="Disable formula masking/protection",
    )
    parser.add_argument(
        "--force-new",
        action="store_true",
        help="Ignore any existing batch recovery state and create a new batch",
    )
    parser.add_argument(
        "--batch-id",
        default=None,
        help="Explicit OpenAI batch ID to recover and poll",
    )
    parser.add_argument(
        "--status-only",
        action="store_true",
        help="Check current status of the active batch and exit immediately",
    )
    args = parser.parse_args()

    load_dotenv()
    cfg = _load_config(args.config).get("translate", {})
    source_lang = args.source_lang or cfg.get("source_language", "ru")
    fail_key = cfg.get("fail_key", "__TRANSLATION_FAILED__")

    # 1. Check for Crash Recovery State
    saved_state = _load_state(args.state_file)
    active_batch_id = args.batch_id or (saved_state.get("batch_id") if (saved_state and not args.force_new) else None)
    is_resuming = bool(active_batch_id and not args.force_new)

    if is_resuming:
        logger.info("=" * 75)
        logger.info(f"CRASH RECOVERY: Found active batch state for id='{active_batch_id}'")
        logger.info(f"Status from state: {saved_state.get('status', 'unknown')}")
        logger.info(f"Submitted at: {saved_state.get('created_at', 'unknown')}")
        logger.info("Resuming batch monitoring without re-submitting duplicate requests.")
        logger.info("=" * 75)

        saved_env = saved_state.get("env_key")
        client, selected_env = get_openai_client(cfg, env_override=saved_env, proxy_override=args.proxy)
        records = saved_state.get("records") or []
        manifests = saved_state.get("manifests") or {}

        if not records and os.path.exists(args.input_csv):
            with open(args.input_csv, "r", encoding="utf-8") as f:
                records = list(csv.DictReader(f))

        batch_id = active_batch_id

    else:
        # Load verified candidate chunks from CSV
        if not os.path.exists(args.input_csv):
            print(f"[error] Verified candidate CSV not found: {args.input_csv}", file=sys.stderr)
            print("Please run scripts/select_eval_samples.py first to choose chunks.", file=sys.stderr)
            return 1

        records = []
        with open(args.input_csv, "r", encoding="utf-8") as f:
            records = list(csv.DictReader(f))

        if not records:
            print(f"[error] No rows found in {args.input_csv}", file=sys.stderr)
            return 1

        client, selected_env = get_openai_client(cfg, proxy_override=args.proxy)

        print("=" * 75)
        print("Submit OpenAI Batch API Translation Evaluation")
        print(f"Chunks Count    : {len(records)} chunks")
        print(f"Model           : {args.model}")
        print(f"Reasoning Effort: {args.effort} (mapped to '{map_reasoning_effort(args.effort)}')")
        print(f"Account Env     : {selected_env}")
        print(f"Math Protection : {not args.no_math_protection}")
        print(f"Source Language : {source_lang}")
        print("=" * 75)

        system_prompt = build_system_prompt(
            fail_key=fail_key,
            math_contract_version=1 if not args.no_math_protection else None,
            source_language=source_lang,
        )

        batch_lines, manifests = build_luna_batch_lines(
            records=records,
            model=args.model,
            effort=args.effort,
            system_prompt=system_prompt,
            math_protection=not args.no_math_protection,
        )

        input_file, batch_job = submit_batch_job(
            client=client,
            batch_lines=batch_lines,
            batch_file_path=args.batch_file,
        )

        batch_id = batch_job.id

        # Save durable recovery state immediately
        initial_state = {
            "batch_id": batch_id,
            "input_file_id": input_file.id,
            "output_file_id": None,
            "error_file_id": None,
            "status": batch_job.status,
            "env_key": selected_env,
            "model": args.model,
            "effort": args.effort,
            "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "batch_file": args.batch_file,
            "records": records,
            "manifests": manifests,
        }
        _save_state(args.state_file, initial_state)
        logger.info(f"Durable batch state saved to: {args.state_file}")

    if args.status_only:
        job = client.batches.retrieve(batch_id)
        print(f"Batch {batch_id} status: {job.status}")
        return 0

    # 2. Wait / Poll for Completion
    completed_job = poll_batch_completion(
        client=client,
        batch_id=batch_id,
        state_file=args.state_file,
        poll_interval=args.poll_interval,
    )

    # 3. Process Output Results
    eval_records = process_batch_results(
        client=client,
        job=completed_job,
        records=records,
        manifests=manifests,
        fail_key=fail_key,
    )

    # 4. Save Results to CSV
    os.makedirs(os.path.dirname(os.path.abspath(args.out_csv)), exist_ok=True)
    fieldnames = [
        "id",
        "chunk_id",
        "document_id",
        "chunk_idx",
        "domain",
        "source_text",
        "gpt4o_mini_translation",
        "gpt6_luna_translation",
        "luna_success",
        "luna_error",
        "luna_duration_sec",
        "luna_prompt_tokens",
        "luna_completion_tokens",
        "luna_reasoning_tokens",
        "source_words",
        "gpt4o_chars",
        "luna_chars",
        "char_diff",
    ]
    with open(args.out_csv, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for rec in eval_records:
            writer.writerow(rec)
    logger.info(f"Evaluation results CSV written to: {args.out_csv}")

    # 5. Generate Side-by-Side Comparison HTML Report
    meta = {
        "batch_id": batch_id,
        "model": args.model,
        "effort": args.effort,
        "account_env": selected_env,
    }
    generate_comparison_html(
        eval_records=eval_records,
        out_html=args.out_html,
        meta=meta,
    )
    logger.info(f"Comparison HTML report written to: {args.out_html}")

    # 6. Mark State as Done
    final_state = _load_state(args.state_file) or {}
    final_state["status"] = "completed"
    final_state["completed_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    _save_state(args.state_file, final_state)

    success_count = sum(1 for r in eval_records if r["luna_success"])
    print("\n" + "=" * 75)
    print("BATCH EVALUATION COMPLETE")
    print(f"Batch ID         : {batch_id}")
    print(f"Chunks Processed : {len(eval_records)}")
    print(f"Luna Success     : {success_count}/{len(eval_records)} ({success_count / len(eval_records) * 100:.1f}%)")
    print(f"CSV Output       : {args.out_csv}")
    print(f"HTML Report      : {args.out_html}")
    print("=" * 75)
    print("\nOpen the HTML report in your browser to evaluate translations manually:")
    print(f"  file://{os.path.abspath(args.out_html)}\n")

    return 0


if __name__ == "__main__":
    sys.exit(main())
