#!/usr/bin/env python3
"""Run translation evaluation on verified chunks using GPT-6 Luna (effort=off).

Reads the verified candidate chunks from CSV (produced by select_eval_samples.py),
translates them using OpenAI's model "gpt-6-luna" with reasoning effort disabled (effort=off),
preserves mathematical notation via math protection, and outputs:
  1. A results CSV: scripts/out/eval_results_gpt4o_vs_gpt6_luna.csv
  2. A beautiful side-by-side manual evaluation HTML report:
     scripts/out/eval_report_gpt4o_vs_gpt6_luna.html

Supported Backends:
  - 'codex' (default): Executes via OpenAI Codex CLI (`codex exec -m gpt-6-luna -c 'model_reasoning_effort="none"'`)
  - 'direct_api': Executes via OpenAI Python SDK (`client.chat.completions.create` or `responses`)

Usage:
    # Run evaluation with default Codex CLI backend (effort=off):
    uv run python scripts/run_luna_eval.py

    # Specify custom proxy, workers, or timeout:
    uv run python scripts/run_luna_eval.py --workers 2 --timeout 150 --proxy http://127.0.0.1:10808

    # Use direct OpenAI API client (requires OPENAI_API_KEY):
    uv run python scripts/run_luna_eval.py --backend direct_api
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
import yaml

from codex_translator import CodexConfig, CodexTranslator, map_reasoning_effort
import math_protection as mp
from translate_batch import build_system_prompt

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("run_luna_eval")

DEFAULT_MODEL = "gpt-6-luna"
DEFAULT_EFFORT = "off"  # mapped to 'none' in API
DEFAULT_PROXY = "http://127.0.0.1:10808"


def _load_config(config_path: str) -> dict:
    if os.path.exists(config_path):
        with open(config_path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    return {}


def _word_count(text: str) -> int:
    if not text:
        return 0
    return len(re.findall(r"\w+", text))


def run_translation_direct_api(
    items: list[tuple[str, str]],
    model: str,
    system_prompt: str,
    proxy: str | None,
    api_key: str | None,
    base_url: str | None,
    timeout: float,
    math_protection: bool = True,
) -> list[dict]:
    """Fallback translator using direct OpenAI Python SDK."""
    import openai
    import httpx

    http_client = httpx.Client(proxy=proxy) if proxy else None
    client = openai.OpenAI(
        api_key=api_key or os.environ.get("OPENAI_API_KEY"),
        base_url=base_url or "https://api.openai.com/v1",
        http_client=http_client,
        timeout=timeout,
    )

    results = []
    response_schema = {
        "type": "json_schema",
        "json_schema": {
            "name": "translation",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {
                    "fa": {"type": "string"},
                },
                "required": ["fa"],
                "additionalProperties": False,
            },
        },
    }

    for chunk_id, source_text in items:
        t0 = time.time()
        manifest = None
        masked_text = source_text
        if math_protection:
            mask_res = mp.mask(source_text)
            manifest = mask_res.manifest
            masked_text = mask_res.masked_text

        payload = {"target": masked_text}
        if manifest:
            payload["math_contract_version"] = 1

        try:
            # When reasoning effort is off/none, we pass reasoning_effort="none"
            kwargs: dict[str, Any] = {
                "model": model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
                ],
                "response_format": response_schema,
                "temperature": 0,
            }
            # Attempt to set reasoning_effort if supported by the endpoint
            try:
                resp = client.chat.completions.create(**kwargs, reasoning_effort="none")
            except Exception:
                resp = client.chat.completions.create(**kwargs)

            raw_fa = None
            choice_content = resp.choices[0].message.content or ""
            try:
                raw_fa = json.loads(choice_content).get("fa", "")
            except Exception:
                raw_fa = choice_content

            fa_text = raw_fa
            if manifest and raw_fa:
                fa_text = mp.restore(raw_fa, manifest)

            usage = resp.usage
            tokens = {
                "prompt": usage.prompt_tokens if usage else 0,
                "completion": usage.completion_tokens if usage else 0,
                "reasoning": getattr(usage, "completion_tokens_details", {}).get("reasoning_tokens", 0) if usage else 0,
            }

            results.append({
                "chunk_id": chunk_id,
                "source_text": source_text,
                "fa_text": fa_text,
                "success": bool(fa_text),
                "error_reason": None if fa_text else "empty_fa",
                "tokens": tokens,
                "duration_sec": round(time.time() - t0, 3),
            })
        except Exception as exc:
            results.append({
                "chunk_id": chunk_id,
                "source_text": source_text,
                "fa_text": None,
                "success": False,
                "error_reason": str(exc),
                "tokens": {"prompt": 0, "completion": 0, "reasoning": 0},
                "duration_sec": round(time.time() - t0, 3),
            })

    return results


def generate_comparison_html(
    eval_records: list[dict],
    out_html: str,
    csv_path: str,
    meta: dict[str, Any],
) -> None:
    """Generate a side-by-side human evaluation HTML dashboard."""
    os.makedirs(os.path.dirname(os.path.abspath(out_html)), exist_ok=True)

    items_html = []
    total_luna_duration = sum(r.get("luna_duration_sec", 0.0) for r in eval_records)
    avg_luna_duration = total_luna_duration / len(eval_records) if eval_records else 0.0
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

        luna_duration = r.get("luna_duration_sec", 0.0)
        p_tok = r.get("luna_prompt_tokens", 0)
        c_tok = r.get("luna_completion_tokens", 0)
        r_tok = r.get("luna_reasoning_tokens", 0)
        luna_success = r.get("luna_success", False)
        luna_error = html.escape(str(r.get("luna_error") or ""))

        # Highlight math tokens
        def _hl_math(raw: str) -> str:
            escaped = html.escape(raw)
            return re.sub(
                r"(\$[^$]+\$|\\\([^)]+\\\)|\\\[[^]]+\\\]|__QP_MATH_\d+__)",
                r'<span class="math-token">\1</span>',
                escaped,
            )

        src_hl = _hl_math(src_text)
        gpt4o_hl = _hl_math(gpt4o_text)
        luna_hl = _hl_math(luna_text) if luna_success else f'<span class="error-msg">Translation Error: {luna_error}</span>'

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
                    <span>Luna Time: <strong>{luna_duration:.2f}s</strong></span>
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
                        <div class="col-title"><span class="icon">🟣</span> gpt-6-luna (effort=off)</div>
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
                           placeholder="Reviewer notes (e.g. terminology fluency, formula preservation, missed words...)"
                           onchange="saveNote({idx})">
                </div>
            </div>
        </div>
        """
        items_html.append(card)

    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    html_page = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Model Evaluation: gpt-4o-mini vs gpt-6-luna (effort=off)</title>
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

        /* Header & Dashboard */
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

        /* Live Scoreboard Bar */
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

        /* Evaluation Cards */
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

        /* 3-Column Grid */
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

        /* Evaluation Toolbar */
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
                    <div class="kpi-subtext">Reasoning Effort: <strong>off (none)</strong></div>
                </div>
                <div class="kpi-card">
                    <div class="kpi-label">Baseline Model</div>
                    <div class="kpi-value" style="color: var(--gpt4o-color); font-size: 1.25rem;">gpt-4o-mini</div>
                    <div class="kpi-subtext">Production Accepted Translations</div>
                </div>
                <div class="kpi-card">
                    <div class="kpi-label">Luna Avg Latency</div>
                    <div class="kpi-value">{avg_luna_duration:.2f}s</div>
                    <div class="kpi-subtext">Total time: {total_luna_duration:.1f}s</div>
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
            Translations evaluated by <code>scripts/run_luna_eval.py</code> | quick_pipeline / ru_papers_pipeline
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

                // Update card styles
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
                delete state.verdicts[itemIdx]; // toggle off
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
        default=os.path.join(REPO_ROOT, "scripts", "out", "eval_samples_candidate.csv"),
        help="Input CSV containing verified chunks (from select_eval_samples.py)",
    )
    parser.add_argument(
        "--config",
        default="config.yaml",
        help="Path to pipeline config.yaml (default: config.yaml)",
    )
    parser.add_argument(
        "--out-csv",
        default=os.path.join(REPO_ROOT, "scripts", "out", "eval_results_gpt4o_vs_gpt6_luna.csv"),
        help="Output CSV path for comparison results",
    )
    parser.add_argument(
        "--out-html",
        default=os.path.join(REPO_ROOT, "scripts", "out", "eval_report_gpt4o_vs_gpt6_luna.html"),
        help="Output HTML path for manual evaluation report",
    )
    parser.add_argument(
        "--backend",
        choices=["codex", "direct_api"],
        default="codex",
        help="Backend translator: 'codex' (via OpenAI Codex CLI) or 'direct_api' (via OpenAI API SDK)",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"Model name for evaluation (default: {DEFAULT_MODEL})",
    )
    parser.add_argument(
        "--effort",
        default=DEFAULT_EFFORT,
        help="Reasoning effort: 'off' / 'none' (default: off)",
    )
    parser.add_argument(
        "--proxy",
        default=None,
        help="HTTP/HTTPS proxy URL (defaults to config or http://127.0.0.1:10808)",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=2,
        help="Concurrent workers for chunk translation (default: 2)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=120.0,
        help="Per-chunk timeout in seconds (default: 120.0)",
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
    args = parser.parse_args()

    load_dotenv()
    cfg = _load_config(args.config).get("translate", {})
    codex_cfg_raw = cfg.get("codex", {})

    proxy = (
        args.proxy
        or codex_cfg_raw.get("proxy")
        or cfg.get("llm", {}).get("proxy")
        or os.environ.get("HTTPS_PROXY")
        or os.environ.get("HTTP_PROXY")
        or DEFAULT_PROXY
    )
    source_lang = args.source_lang or cfg.get("source_language", "ru")
    fail_key = cfg.get("fail_key", "__TRANSLATION_FAILED__")

    if not os.path.exists(args.input_csv):
        print(f"[error] Verified candidate CSV not found: {args.input_csv}", file=sys.stderr)
        print("Please run scripts/select_eval_samples.py first to choose chunks.", file=sys.stderr)
        return 1

    # Load verified candidate chunks
    records = []
    with open(args.input_csv, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            records.append(row)

    if not records:
        print(f"[error] No rows found in {args.input_csv}", file=sys.stderr)
        return 1

    print("=" * 75)
    print("Run Model Evaluation: gpt-4o-mini vs gpt-6-luna (effort=off)")
    print(f"Candidate Count : {len(records)} chunks")
    print(f"Backend         : {args.backend}")
    print(f"Model           : {args.model}")
    print(f"Reasoning Effort: {args.effort} (mapped to '{map_reasoning_effort(args.effort)}')")
    print(f"Proxy           : {proxy}")
    print(f"Math Protection : {not args.no_math_protection}")
    print(f"Source Language : {source_lang}")
    print("=" * 75)

    system_prompt = build_system_prompt(
        fail_key=fail_key,
        math_contract_version=1 if not args.no_math_protection else None,
        source_language=source_lang,
    )

    items_to_translate = [(r["id"], r["source_text"]) for r in records]

    t_start = time.time()
    if args.backend == "codex":
        codex_config = CodexConfig(
            model=args.model,
            reasoning_effort=args.effort,
            proxy=proxy,
            timeout=args.timeout,
            workers=args.workers,
            max_retries=2,
        )
        translator = CodexTranslator(
            config=codex_config,
            system_prompt=system_prompt,
            math_protection=not args.no_math_protection,
            contract_version=1,
            fail_key=fail_key,
        )
        luna_results = translator.translate_many(items_to_translate)
        results_by_id = {str(r.chunk_id): r for r in luna_results}
    else:
        direct_results = run_translation_direct_api(
            items=items_to_translate,
            model=args.model,
            system_prompt=system_prompt,
            proxy=proxy,
            api_key=os.environ.get("OPENAI_API_KEY"),
            base_url=cfg.get("llm", {}).get("base_url"),
            timeout=args.timeout,
            math_protection=not args.no_math_protection,
        )
        results_by_id = {str(r["chunk_id"]): r for r in direct_results}

    total_wall_sec = time.time() - t_start

    # Merge results
    eval_records = []
    for r in records:
        cid = str(r["id"])
        res = results_by_id.get(cid)

        if hasattr(res, "success"):  # CodexTranslationResult
            success = res.success
            fa_luna = res.fa_text or ""
            error_reason = res.error_reason or ""
            duration_sec = res.duration_sec
            tokens = res.tokens
        elif isinstance(res, dict):  # dict from run_translation_direct_api
            success = res.get("success", False)
            fa_luna = res.get("fa_text") or ""
            error_reason = res.get("error_reason") or ""
            duration_sec = res.get("duration_sec", 0.0)
            tokens = res.get("tokens", {})
        else:
            success = False
            fa_luna = ""
            error_reason = "missing_result"
            duration_sec = 0.0
            tokens = {}

        p_tok = tokens.get("prompt", 0)
        c_tok = tokens.get("completion", 0)
        r_tok = tokens.get("reasoning", 0)

        source_words = _word_count(r["source_text"])
        gpt4o_chars = len(r.get("gpt4o_mini_translation") or "")
        luna_chars = len(fa_luna)

        eval_records.append({
            "id": cid,
            "chunk_id": r.get("chunk_id", ""),
            "document_id": r.get("document_id", ""),
            "chunk_idx": r.get("chunk_idx", ""),
            "domain": r.get("domain", "General"),
            "source_text": r["source_text"],
            "gpt4o_mini_translation": r.get("gpt4o_mini_translation", ""),
            "gpt6_luna_translation": fa_luna,
            "luna_success": success,
            "luna_error": error_reason,
            "luna_duration_sec": duration_sec,
            "luna_prompt_tokens": p_tok,
            "luna_completion_tokens": c_tok,
            "luna_reasoning_tokens": r_tok,
            "source_words": source_words,
            "gpt4o_chars": gpt4o_chars,
            "luna_chars": luna_chars,
            "char_diff": luna_chars - gpt4o_chars,
        })

    # Save to CSV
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
    print(f"[output] Evaluation results CSV written to: {args.out_csv}")

    # Generate HTML Comparison Report
    meta = {
        "model": args.model,
        "effort": args.effort,
        "backend": args.backend,
        "wall_time": total_wall_sec,
    }
    generate_comparison_html(
        eval_records=eval_records,
        out_html=args.out_html,
        csv_path=args.out_csv,
        meta=meta,
    )
    print(f"[output] Comparison HTML report written to: {args.out_html}")

    success_count = sum(1 for r in eval_records if r["luna_success"])
    print("\n" + "=" * 75)
    print("EVALUATION RUN COMPLETE")
    print(f"Chunks Processed : {len(eval_records)}")
    print(f"Luna Success     : {success_count}/{len(eval_records)} ({success_count / len(eval_records) * 100:.1f}%)")
    print(f"Total Wall Clock : {total_wall_sec:.2f}s")
    print("=" * 75)
    print("\nNext Action:")
    print(f"  Open the HTML comparison report in your browser to evaluate translations manually:")
    print(f"  file://{os.path.abspath(args.out_html)}\n")

    return 0


if __name__ == "__main__":
    sys.exit(main())
