#!/usr/bin/env python3
"""Select candidate translated chunks from production PostgreSQL for manual verification.

Selects 10 accepted, diverse chunks already translated (by gpt-4o-mini baseline),
loads their original source text from the chunk cache, and outputs:
  1. A candidate CSV: scripts/out/eval_samples_candidate.csv
  2. An HTML verification report: scripts/out/eval_verification.html
  3. A persistent history file: scripts/out/.eval_sample_history.json

If the user rejects or wishes to change the candidate set, running with `--resample`
records the rejected IDs and selects 10 fresh, non-overlapping candidate chunks.

Usage:
    # First selection run
    uv run python scripts/select_eval_samples.py

    # If not satisfied with current set, select another 10:
    uv run python scripts/select_eval_samples.py --resample

    # Filter by specific domain or minimum words:
    uv run python scripts/select_eval_samples.py --domain Physics --min-words 35
"""

from __future__ import annotations

import argparse
import csv
import datetime
import html
import json
import os
import random
import re
import sys
from collections import Counter

# Ensure repo root is in python path
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

from dotenv import load_dotenv
import yaml

from chunk_cache import cache_path, load_chunk_texts
from db_manager import DBManager
from models import Chunk, ChunkStatus, Document


def _load_config(config_path: str) -> dict:
    if os.path.exists(config_path):
        with open(config_path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    return {}


def _word_count(text: str) -> int:
    if not text:
        return 0
    return len(re.findall(r"\w+", text))


def _clean_text_preview(text: str, limit: int = 140) -> str:
    cleaned = re.sub(r"\s+", " ", text or "").strip()
    return cleaned[:limit] + "..." if len(cleaned) > limit else cleaned


def _load_history(history_path: str) -> dict:
    if os.path.exists(history_path):
        try:
            with open(history_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"current_candidate_ids": [], "all_seen_ids": [], "history": []}


def _save_history(history_path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(history_path)), exist_ok=True)
    with open(history_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def generate_verification_html(
    candidates: list[dict],
    out_html: str,
    csv_path: str,
    domain_counts: dict[str, int],
) -> None:
    """Generate a clean, responsive HTML report for manual sample verification."""
    os.makedirs(os.path.dirname(os.path.abspath(out_html)), exist_ok=True)

    items_html = []
    for idx, c in enumerate(candidates, 1):
        src_raw = c["source_text"]
        fa_raw = c["gpt4o_mini_translation"]
        src_escaped = html.escape(src_raw)
        fa_escaped = html.escape(fa_raw)

        # Highlight LaTeX/math tokens for visual clarity
        src_highlighted = re.sub(
            r"(\$[^$]+\$|\\\([^)]+\\\)|\\\[[^]]+\\\]|__QP_MATH_\d+__)",
            r'<span class="math-token">\1</span>',
            src_escaped,
        )
        fa_highlighted = re.sub(
            r"(\$[^$]+\$|\\\([^)]+\\\)|\\\[[^]]+\\\]|__QP_MATH_\d+__)",
            r'<span class="math-token">\1</span>',
            fa_escaped,
        )

        domain_badge = html.escape(c.get("domain", "General"))
        chunk_id = html.escape(str(c["id"]))
        doc_id = c.get("document_id", "")
        chunk_idx = c.get("chunk_idx", "")
        src_words = c.get("source_word_count", 0)
        src_chars = c.get("source_char_count", 0)
        fa_chars = len(fa_raw)

        card_html = f"""
        <div class="sample-card" id="card-{idx}">
            <div class="sample-header">
                <div class="sample-title-group">
                    <span class="sample-number">#{idx}</span>
                    <span class="chunk-id-tag">Chunk: <strong>{chunk_id}</strong></span>
                    <span class="badge domain-badge">{domain_badge}</span>
                </div>
                <div class="sample-meta">
                    <span>Doc ID: <code>{doc_id}</code></span>
                    <span>Index: <code>{chunk_idx}</code></span>
                    <span>Source: <strong>{src_words}</strong> words ({src_chars} chars)</span>
                    <span>Persian: <strong>{fa_chars}</strong> chars</span>
                    <label class="verify-checkbox-label">
                        <input type="checkbox" class="verify-checkbox" data-idx="{idx}" checked>
                        <span>Verified</span>
                    </label>
                </div>
            </div>

            <div class="sample-body">
                <div class="col-pane col-source">
                    <div class="pane-title">
                        <span class="pane-icon">📄</span> Source Text (Academic / Input)
                    </div>
                    <div class="pane-content ltr-text">{src_highlighted}</div>
                </div>

                <div class="col-pane col-baseline">
                    <div class="pane-title">
                        <span class="pane-icon">🤖</span> Production Translation (<code>gpt-4o-mini</code>)
                    </div>
                    <div class="pane-content rtl-text">{fa_highlighted}</div>
                </div>
            </div>
        </div>
        """
        items_html.append(card_html)

    domain_summary_pills = "".join(
        f'<span class="domain-pill">{html.escape(dom)}: <strong>{cnt}</strong></span>'
        for dom, cnt in sorted(domain_counts.items())
    )

    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    html_content = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Sample Verification — Model Translation Evaluation (10 Chunks)</title>
    <style>
        :root {{
            --bg-color: #f8fafc;
            --surface-color: #ffffff;
            --border-color: #e2e8f0;
            --border-hover: #cbd5e1;
            --text-primary: #0f172a;
            --text-secondary: #475569;
            --text-muted: #64748b;
            --primary: #2563eb;
            --primary-light: #eff6ff;
            --success: #16a34a;
            --success-light: #f0fdf4;
            --warning: #ca8a04;
            --warning-light: #fefce8;
            --accent: #7c3aed;
            --code-bg: #f1f5f9;
        }}

        * {{
            box-sizing: border-box;
            margin: 0;
            padding: 0;
        }}

        body {{
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
            background-color: var(--bg-color);
            color: var(--text-primary);
            line-height: 1.6;
            padding: 24px;
        }}

        .container {{
            max-width: 1300px;
            margin: 0 auto;
        }}

        header.top-header {{
            background: var(--surface-color);
            border: 1px solid var(--border-color);
            border-radius: 12px;
            padding: 24px 32px;
            margin-bottom: 24px;
            box-shadow: 0 1px 3px rgba(0,0,0,0.05);
        }}

        .header-top-row {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            flex-wrap: wrap;
            gap: 16px;
            margin-bottom: 12px;
        }}

        h1 {{
            font-size: 1.5rem;
            font-weight: 700;
            color: var(--text-primary);
            display: flex;
            align-items: center;
            gap: 10px;
        }}

        .status-pill {{
            font-size: 0.85rem;
            font-weight: 600;
            background: var(--warning-light);
            color: var(--warning);
            padding: 4px 12px;
            border-radius: 9999px;
            border: 1px solid #fef08a;
        }}

        .action-banner {{
            background: #f0fdfa;
            border: 1px solid #99f6e4;
            border-radius: 8px;
            padding: 16px 20px;
            margin: 16px 0;
            font-size: 0.95rem;
            color: #115e59;
        }}

        .action-banner strong {{
            color: #042f2e;
        }}

        .action-banner ul {{
            margin-left: 20px;
            margin-top: 8px;
        }}

        .action-banner code {{
            background: #ccfbf1;
            padding: 2px 6px;
            border-radius: 4px;
            font-size: 0.9rem;
            color: #0f766e;
        }}

        .summary-stats {{
            display: flex;
            gap: 16px;
            flex-wrap: wrap;
            margin-top: 16px;
            padding-top: 16px;
            border-top: 1px solid var(--border-color);
            font-size: 0.9rem;
            color: var(--text-secondary);
        }}

        .domain-pill {{
            background: var(--code-bg);
            padding: 2px 8px;
            border-radius: 6px;
            margin-right: 6px;
            font-size: 0.85rem;
        }}

        .sample-card {{
            background: var(--surface-color);
            border: 1px solid var(--border-color);
            border-radius: 12px;
            margin-bottom: 24px;
            box-shadow: 0 1px 3px rgba(0,0,0,0.03);
            overflow: hidden;
            transition: border-color 0.15s ease;
        }}

        .sample-card:hover {{
            border-color: var(--border-hover);
        }}

        .sample-header {{
            background: #f8fafc;
            border-bottom: 1px solid var(--border-color);
            padding: 12px 20px;
            display: flex;
            justify-content: space-between;
            align-items: center;
            flex-wrap: wrap;
            gap: 12px;
        }}

        .sample-title-group {{
            display: flex;
            align-items: center;
            gap: 12px;
        }}

        .sample-number {{
            font-size: 1.1rem;
            font-weight: 700;
            color: var(--primary);
        }}

        .chunk-id-tag {{
            font-size: 0.9rem;
            color: var(--text-secondary);
        }}

        .badge {{
            display: inline-block;
            font-size: 0.75rem;
            font-weight: 600;
            padding: 2px 8px;
            border-radius: 6px;
            text-transform: uppercase;
            letter-spacing: 0.5px;
        }}

        .domain-badge {{
            background: #e0e7ff;
            color: #3730a3;
        }}

        .sample-meta {{
            display: flex;
            align-items: center;
            gap: 16px;
            font-size: 0.85rem;
            color: var(--text-muted);
            flex-wrap: wrap;
        }}

        .sample-meta code {{
            background: var(--code-bg);
            padding: 2px 6px;
            border-radius: 4px;
            color: var(--text-primary);
        }}

        .verify-checkbox-label {{
            display: flex;
            align-items: center;
            gap: 6px;
            cursor: pointer;
            font-weight: 600;
            color: var(--success);
            background: var(--success-light);
            padding: 4px 10px;
            border-radius: 6px;
            border: 1px solid #bbf7d0;
        }}

        .sample-body {{
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 0;
        }}

        @media (max-width: 900px) {{
            .sample-body {{
                grid-template-columns: 1fr;
            }}
        }}

        .col-pane {{
            padding: 20px;
        }}

        .col-source {{
            border-right: 1px solid var(--border-color);
            background: #ffffff;
        }}

        .col-baseline {{
            background: #fafafa;
        }}

        .pane-title {{
            font-size: 0.85rem;
            font-weight: 600;
            text-transform: uppercase;
            letter-spacing: 0.5px;
            color: var(--text-muted);
            margin-bottom: 12px;
            display: flex;
            align-items: center;
            gap: 6px;
        }}

        .pane-content {{
            font-size: 0.95rem;
            line-height: 1.8;
            white-space: pre-wrap;
            word-break: break-word;
        }}

        .ltr-text {{
            direction: ltr;
            text-align: left;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Liberation Sans", sans-serif;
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

        footer.report-footer {{
            text-align: center;
            font-size: 0.85rem;
            color: var(--text-muted);
            margin-top: 40px;
            padding: 20px 0;
            border-top: 1px solid var(--border-color);
        }}
    </style>
</head>
<body>
    <div class="container">
        <header class="top-header">
            <div class="header-top-row">
                <h1>🔍 Translation Evaluation Sample Verification</h1>
                <span class="status-pill">Step 1 of 2: Awaiting User Verification</span>
            </div>
            <p style="color: var(--text-secondary); font-size: 0.95rem;">
                Selected <strong>{len(candidates)}</strong> candidate chunks from accepted production database records.
                Please inspect the text quality below.
            </p>

            <div class="action-banner">
                <strong>Next Steps:</strong>
                <ul>
                    <li><strong>If Verified &amp; Ready:</strong> Proceed to execute translation evaluation with <code>gpt-6-luna (effort=off)</code>:
                        <br><code>uv run python scripts/run_luna_eval.py</code>
                    </li>
                    <li><strong>If Not Satisfied:</strong> Reject this candidate set and draw 10 fresh chunks:
                        <br><code>uv run python scripts/select_eval_samples.py --resample</code>
                    </li>
                </ul>
            </div>

            <div class="summary-stats">
                <div>Selected Samples: <strong>{len(candidates)}</strong></div>
                <div>Domains Represented: {domain_summary_pills}</div>
                <div>Generated: <strong>{now_str}</strong></div>
                <div>CSV Saved: <code>{os.path.basename(csv_path)}</code></div>
            </div>
        </header>

        <main>
            {"".join(items_html)}
        </main>

        <footer class="report-footer">
            Generated by <code>scripts/select_eval_samples.py</code> | quick_pipeline / ru_papers_pipeline
        </footer>
    </div>
</body>
</html>
"""
    with open(out_html, "w", encoding="utf-8") as f:
        f.write(html_content)


def select_diverse_candidates(
    db: DBManager,
    chunks_dir: str,
    fail_key: str,
    limit: int = 10,
    excluded_chunk_ids: set[int] | None = None,
    domain_filter: str | None = None,
    min_words: int = 25,
    max_per_doc: int = 1,
    seed: int | None = None,
) -> list[dict]:
    """Select accepted DONE chunks from the database and load source text from cache."""
    excluded_ids = set(excluded_chunk_ids or [])
    if seed is not None:
        random.seed(seed)

    candidates: list[dict] = []
    doc_chunk_counts: Counter = Counter()

    with db.get_session() as session:
        # 1. Fetch document IDs that have DONE chunks
        doc_query = (
            session.query(Chunk.document_id)
            .filter(
                Chunk.status == ChunkStatus.DONE,
                Chunk.fa_text.isnot(None),
                Chunk.fa_text != fail_key,
                Chunk.fa_text != "",
            )
        )
        if domain_filter:
            doc_query = doc_query.filter(Chunk.domain == domain_filter)

        doc_rows = doc_query.distinct().all()
        doc_ids = [r[0] for r in doc_rows]

        if not doc_ids:
            print(f"[warning] No documents found with DONE chunks (filter={domain_filter})", file=sys.stderr)
            return []

        # Shuffle documents for uniform random sampling across the corpus
        random.shuffle(doc_ids)

        for doc_id in doc_ids:
            if len(candidates) >= limit:
                break

            cache_file = cache_path(chunks_dir, doc_id)
            if not os.path.exists(cache_file):
                continue

            doc_texts_dict = load_chunk_texts(cache_file)
            chunk_texts = doc_texts_dict.get(str(doc_id)) or []
            if not chunk_texts:
                continue

            # Query candidate DONE chunks for this document
            chunk_query = (
                session.query(Chunk)
                .filter(
                    Chunk.document_id == doc_id,
                    Chunk.status == ChunkStatus.DONE,
                    Chunk.fa_text.isnot(None),
                    Chunk.fa_text != fail_key,
                    Chunk.fa_text != "",
                )
            )
            # Prefer approved chunks when available
            chunk_query = chunk_query.filter(
                (Chunk.approved == True) | (Chunk.approved.is_(None))
            )
            if domain_filter:
                chunk_query = chunk_query.filter(Chunk.domain == domain_filter)

            doc_chunks = chunk_query.all()
            if not doc_chunks:
                continue

            random.shuffle(doc_chunks)

            for c in doc_chunks:
                if len(candidates) >= limit:
                    break

                if c.id in excluded_ids:
                    continue

                if doc_chunk_counts[c.document_id] >= max_per_doc:
                    continue

                if c.chunk_idx >= len(chunk_texts):
                    continue

                source_text = chunk_texts[c.chunk_idx]
                if not source_text or not source_text.strip():
                    continue

                words = _word_count(source_text)
                if words < min_words:
                    continue

                fa_text = c.fa_text.strip()
                if not fa_text or fa_text == fail_key:
                    continue

                candidates.append({
                    "id": f"{c.document_id}:{c.chunk_idx}",
                    "chunk_id": c.id,
                    "document_id": c.document_id,
                    "chunk_idx": c.chunk_idx,
                    "domain": c.domain,
                    "source_text": source_text.strip(),
                    "gpt4o_mini_translation": fa_text,
                    "source_word_count": words,
                    "source_char_count": len(source_text.strip()),
                    "selected_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                })
                doc_chunk_counts[c.document_id] += 1
                excluded_ids.add(c.id)

    return candidates


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config",
        default="config.yaml",
        help="Path to pipeline config.yaml (default: config.yaml)",
    )
    parser.add_argument(
        "--env",
        default=".env",
        help="Path to .env file containing POSTGRES_URL (default: .env)",
    )
    parser.add_argument(
        "--project-dir",
        default=None,
        help="Optional root directory of the project on prod machine (e.g. /mnt/g/Translator/projects/abaspour_test/ru_papers_pipeline)",
    )
    parser.add_argument(
        "--count",
        type=int,
        default=10,
        help="Number of chunks to select (default: 10)",
    )
    parser.add_argument(
        "--out-csv",
        default=os.path.join(REPO_ROOT, "scripts", "out", "eval_samples_candidate.csv"),
        help="Output CSV path for selected candidates",
    )
    parser.add_argument(
        "--out-html",
        default=os.path.join(REPO_ROOT, "scripts", "out", "eval_verification.html"),
        help="Output HTML path for verification",
    )
    parser.add_argument(
        "--history-file",
        default=os.path.join(REPO_ROOT, "scripts", "out", ".eval_sample_history.json"),
        help="Persistent JSON file tracking seen/rejected chunk IDs",
    )
    parser.add_argument(
        "--resample",
        action="store_true",
        help="Reject current candidate batch and sample a new set of chunks",
    )
    parser.add_argument(
        "--domain",
        default=None,
        help="Filter candidates by specific domain (optional)",
    )
    parser.add_argument(
        "--min-words",
        type=int,
        default=25,
        help="Minimum word count in source chunk to filter out trivial fragments (default: 25)",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Optional random seed for reproducibility",
    )
    args = parser.parse_args()

    project_dir = args.project_dir or REPO_ROOT
    config_file = os.path.join(project_dir, args.config) if not os.path.isabs(args.config) else args.config
    env_file = os.path.join(project_dir, args.env) if not os.path.isabs(args.env) else args.env

    if os.path.exists(env_file):
        load_dotenv(env_file)
    else:
        load_dotenv()

    cfg = _load_config(config_file).get("translate", {})
    chunks_dir_cfg = cfg.get("chunks_dir", "translate_chunks")
    chunks_dir = os.path.join(project_dir, chunks_dir_cfg) if not os.path.isabs(chunks_dir_cfg) else chunks_dir_cfg
    fail_key = cfg.get("fail_key", "__TRANSLATION_FAILED__")

    db_url = os.getenv(
        "POSTGRES_URL",
        "postgresql://baaham:baaham_password@localhost:5432/quick_pipeline_db",
    )

    print("=" * 75)
    print("Select Translation Evaluation Samples (Baseline: gpt-4o-mini)")
    print(f"Database URL   : {db_url.split('@')[-1] if '@' in db_url else db_url}")
    print(f"Chunks Cache   : {chunks_dir}")
    print(f"Target Count   : {args.count}")
    print(f"Resample Flag  : {args.resample}")
    print(f"Domain Filter  : {args.domain or 'All Domains (Diverse Sampling)'}")
    print("=" * 75)

    history = _load_history(args.history_file)
    all_seen_ids = set(history.get("all_seen_ids", []))
    current_ids = set(history.get("current_candidate_ids", []))

    if args.resample:
        if current_ids:
            print(f"[history] Resampling: blacklisting previous {len(current_ids)} candidate chunk(s)...")
            all_seen_ids.update(current_ids)
        else:
            print("[history] Resampling requested; no prior candidate set found to blacklist.")

    db = DBManager(db_url)
    candidates = select_diverse_candidates(
        db=db,
        chunks_dir=chunks_dir,
        fail_key=fail_key,
        limit=args.count,
        excluded_chunk_ids=all_seen_ids,
        domain_filter=args.domain,
        min_words=args.min_words,
        max_per_doc=1,
        seed=args.seed,
    )

    if not candidates:
        print("[error] Failed to select candidate chunks. Check DB connection and chunk cache.", file=sys.stderr)
        return 1

    print(f"[selection] Successfully selected {len(candidates)} candidate chunks.")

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
        "source_word_count",
        "source_char_count",
        "selected_at",
    ]
    with open(args.out_csv, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for c in candidates:
            writer.writerow(c)
    print(f"[output] Candidate CSV written to: {args.out_csv}")

    # Generate HTML verification report
    domain_counts = Counter(c["domain"] for c in candidates)
    generate_verification_html(
        candidates=candidates,
        out_html=args.out_html,
        csv_path=args.out_csv,
        domain_counts=domain_counts,
    )
    print(f"[output] Verification HTML report written to: {args.out_html}")

    # Update history
    new_candidate_ids = [c["chunk_id"] for c in candidates]
    all_seen_ids.update(new_candidate_ids)
    history["current_candidate_ids"] = new_candidate_ids
    history["all_seen_ids"] = list(all_seen_ids)
    history.setdefault("history", []).append({
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "candidate_ids": new_candidate_ids,
        "count": len(candidates),
        "resampled": args.resample,
    })
    _save_history(args.history_file, history)

    print("\n" + "=" * 75)
    print("CANDIDATE SELECTION SUMMARY")
    for i, c in enumerate(candidates, 1):
        print(f"  #{i:2d} | ID: {c['id']:<10} | Domain: {c['domain']:<22} | Words: {c['source_word_count']:3d} | Source: {_clean_text_preview(c['source_text'], 60)}")
    print("=" * 75)
    print("\nNext Action:")
    print(f"  1. Review & verify candidates in browser: file://{os.path.abspath(args.out_html)}")
    print(f"  2. If NOT satisfied, draw another set of 10 chunks:")
    print(f"     uv run python scripts/select_eval_samples.py --resample")
    print(f"  3. Once verified, run GPT-6 Luna (effort=off) evaluation:")
    print(f"     uv run python scripts/run_luna_eval.py\n")

    return 0


if __name__ == "__main__":
    sys.exit(main())
