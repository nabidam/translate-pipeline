#!/usr/bin/env python3
"""Watch Quick Pipeline status in real-time with Rich terminal UI.

Displays:
  - Document ingestion counts (ACTIVE, COMPLETED, QUARANTINED + top reasons)
  - Chunk approval breakdown (Approved, Rejected, Pending evaluation)
  - Chunk pipeline execution states (PENDING, SUBMITTING, SUBMITTED, DONE, FAILED)
  - OpenAI Batch API activity (Active batches, completed, failed)
  - In-flight translation requests (prepared, submitted, accepted, provider_error)
  - Final translation output artifacts (final_translations.csv, preprocessed_translations.csv)
  - Domain-level distribution and approval rates
  - Live approval velocity (eval/sec, eval/min) and ETA for pending chunks
  - Translation cycle throughput (chunks/hour, sec/chunk) and ETA from daemon logs
  - Running process health (PID, CPU, Memory, Uptime)

Usage:
  # Real-time dashboard (refreshes every 3 seconds):
  uv run python scripts/watch_pipeline.py

  # Single snapshot (print once and exit):
  uv run python scripts/watch_pipeline.py --once

  # Custom refresh interval:
  uv run python scripts/watch_pipeline.py --interval 5
"""

from __future__ import annotations

import argparse
from collections import deque
import csv
from datetime import datetime, timezone, timedelta
import os
from pathlib import Path
import platform
import re
import sys
import time
from typing import Any, Dict, List, Optional

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv
import psutil
from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from sqlalchemy import text
import yaml

from db_manager import DBManager

load_dotenv()


def resolve_db_url(cli_url: Optional[str] = None) -> str:
    """Resolve database URL from CLI arg, environment, or config.yaml."""
    if cli_url:
        return cli_url
    url = os.environ.get("POSTGRES_URL") or os.environ.get("DATABASE_URL")
    if url:
        return url
    config_path = PROJECT_ROOT / "config.yaml"
    if config_path.is_file():
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                cfg = yaml.safe_load(f) or {}
            translate_cfg = cfg.get("translate", {})
            if isinstance(translate_cfg, dict) and "db_url" in translate_cfg:
                return translate_cfg["db_url"]
        except Exception:
            pass
    return "postgresql://pguser:pgpassword@localhost:5432/ru_papers_db"


try:
    from scripts.check_ingestion_health import is_pipeline_entrypoint
except ImportError:
    from check_ingestion_health import is_pipeline_entrypoint  # type: ignore[no-redef]


def get_pipeline_processes() -> List[Dict[str, Any]]:
    """Find running pipeline processes (main.py, approver, etc.)."""
    procs = []
    current_pid = os.getpid()

    for p in psutil.process_iter(["pid", "cmdline", "create_time", "cpu_percent", "memory_info", "cwd"]):
        try:
            if p.info["pid"] == current_pid:
                continue
            cmdline = p.info.get("cmdline") or []
            cwd = p.info.get("cwd") or ""
            if not is_pipeline_entrypoint(cmdline, cwd, PROJECT_ROOT):
                continue

            mem_mb = (p.info["memory_info"].rss / (1024 * 1024)) if p.info.get("memory_info") else 0.0
            create_dt = datetime.fromtimestamp(p.info["create_time"], tz=timezone.utc)
            uptime = datetime.now(timezone.utc) - create_dt
            procs.append({
                "pid": p.info["pid"],
                "cmd": " ".join(cmdline[:4]),
                "cpu": p.info.get("cpu_percent") or 0.0,
                "mem_mb": mem_mb,
                "uptime": str(timedelta(seconds=int(uptime.total_seconds()))),
            })
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return procs


def inspect_csv_file(path: Path) -> Dict[str, Any]:
    """Inspect CSV output file size and row count if present."""
    if not path.is_file():
        return {"exists": False, "size_mb": 0.0, "lines": 0}
    try:
        size_bytes = path.stat().st_size
        size_mb = size_bytes / (1024 * 1024)
    except Exception:
        return {"exists": False, "size_mb": 0.0, "lines": 0}

    prev_limit = csv.field_size_limit()
    try:
        try:
            csv.field_size_limit(50 * 1024 * 1024)
        except (OverflowError, ValueError):
            pass
        lines = 0
        with open(path, "r", encoding="utf-8", errors="replace", newline="") as f:
            reader = csv.reader(f)
            # Skip header row if present
            try:
                next(reader)
            except StopIteration:
                return {"exists": True, "size_mb": size_mb, "lines": 0}
            for _ in reader:
                lines += 1
        return {"exists": True, "size_mb": size_mb, "lines": lines}
    except Exception:
        return {"exists": True, "size_mb": size_mb, "lines": 0}
    finally:
        csv.field_size_limit(prev_limit)


_TS_FORMAT = "%Y-%m-%d %H:%M:%S"

_CYCLE_START_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*?"
    r"\[2\]: Extracting and submitting cycle"
)
_CYCLE_FINISH_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*?"
    r"Normal translation cycle finished: (?P<chunks>\d+) chunks"
)
# Fallback source for older logs: cumulative DONE counts per cycle.
_STATS_LINE_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*?"
    r"\bSTATS \| chunks:.*?\bdone=(?P<done>\d+)\b"
)


def resolve_log_path(cli_path: str | None = None) -> Path | None:
    """Find the daemon log whose STATS lines carry cumulative done counts."""
    if cli_path:
        path = Path(cli_path)
        return path if path.is_file() else None
    logs_dir = PROJECT_ROOT / "logs"
    for name in ("quick_pipeline.log", "daemon_service.log"):
        candidate = logs_dir / name
        if candidate.is_file():
            return candidate
    if logs_dir.is_dir():
        files = sorted(
            logs_dir.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True
        )
        if files:
            return files[0]
    return None


def _read_log_tail(path: Path | None, max_bytes: int) -> list[str]:
    if path is None or not path.is_file():
        return []
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
                f.readline()  # drop the partial first line
            raw = f.read()
    except OSError:
        return []
    return raw.decode("utf-8", errors="replace").splitlines()


def read_translation_cycles(
    path: Path | None, max_bytes: int = 4 * 1024 * 1024
) -> tuple[list[dict[str, Any]], datetime | None]:
    """Pair cycle start/finish log lines into completed translation cycles.

    Each entry has ``start``, ``finish`` (naive local wall clock) and ``chunks``.
    The second return value is the start of a cycle that has not finished yet.
    """
    cycles: list[dict[str, Any]] = []
    in_progress: datetime | None = None
    for line in _read_log_tail(path, max_bytes):
        start_match = _CYCLE_START_RE.match(line)
        if start_match:
            try:
                in_progress = datetime.strptime(start_match.group("ts"), _TS_FORMAT)
            except ValueError:
                in_progress = None
            continue
        finish_match = _CYCLE_FINISH_RE.match(line)
        if not finish_match or in_progress is None:
            continue
        try:
            finish = datetime.strptime(finish_match.group("ts"), _TS_FORMAT)
        except ValueError:
            continue
        chunks = int(finish_match.group("chunks"))
        if finish > in_progress:
            cycles.append({"start": in_progress, "finish": finish, "chunks": chunks})
        in_progress = None
    return cycles, in_progress


def read_translation_history(
    path: Path | None, max_bytes: int = 4 * 1024 * 1024
) -> list[tuple[datetime, int]]:
    """Read cumulative DONE counts from the daemon's STATS log lines.

    Kept as a fallback for logs that predate per-cycle completion messages.
    """
    points: list[tuple[datetime, int]] = []
    for line in _read_log_tail(path, max_bytes):
        match = _STATS_LINE_RE.match(line)
        if not match:
            continue
        try:
            ts = datetime.strptime(match.group("ts"), _TS_FORMAT)
            done = int(match.group("done"))
        except ValueError:
            continue
        # A DB reset restarts the counter; only keep the current run's points.
        if points and done < points[-1][1]:
            points.clear()
        if not points or done != points[-1][1]:
            points.append((ts, done))
    return points


def summarize_translation_rates(
    cycles: list[dict[str, Any]],
    window_seconds: int = 4 * 3600,
    fallback_points: list[tuple[datetime, int]] | None = None,
) -> dict[str, Any]:
    """Turn completed cycles into last-cycle and rolling-window rates.

    ``cycles`` come from :func:`read_translation_cycles`. When they are empty
    (old log format) a cumulative-DONE series is diffed instead.
    """
    summary: dict[str, Any] = {
        "recent_per_sec": None,
        "window_per_sec": None,
        "last_cycle_chunks": None,
        "last_cycle_seconds": None,
        "window_chunks": None,
        "window_cycles": 0,
        "last_ts": cycles[-1]["finish"] if cycles else None,
        "cycles": len(cycles),
    }

    if cycles:
        last = cycles[-1]
        seconds = (last["finish"] - last["start"]).total_seconds()
        if seconds > 0:
            summary["last_cycle_chunks"] = last["chunks"]
            summary["last_cycle_seconds"] = seconds
            summary["recent_per_sec"] = last["chunks"] / seconds

        end = cycles[-1]["finish"]
        cutoff = end - timedelta(seconds=window_seconds)
        selected = [c for c in cycles if c["finish"] >= cutoff]
        if selected:
            total_seconds = sum(
                (c["finish"] - c["start"]).total_seconds() for c in selected
            )
            total_chunks = sum(c["chunks"] for c in selected)
            if total_seconds > 0:
                summary["window_per_sec"] = total_chunks / total_seconds
                summary["window_chunks"] = total_chunks
                summary["window_cycles"] = len(selected)
        return summary

    points = fallback_points or []
    if len(points) < 2:
        return summary

    end_ts, end_done = points[-1]
    summary["last_ts"] = end_ts

    def rate_since(start_ts: datetime, start_done: int) -> float | None:
        dt = (end_ts - start_ts).total_seconds()
        if dt <= 0:
            return None
        return max(0.0, (end_done - start_done) / dt)

    start_ts, start_done = points[-2]
    summary["recent_per_sec"] = rate_since(start_ts, start_done)

    cutoff = end_ts - timedelta(seconds=window_seconds)
    baseline = [p for p in points if p[0] <= cutoff]
    window_start = baseline[-1] if baseline else points[0]
    if window_start[0] < end_ts:
        summary["window_per_sec"] = rate_since(window_start[0], window_start[1])
        summary["window_chunks"] = end_done - window_start[1]
        summary["window_cycles"] = len([p for p in points if p[0] >= window_start[0]]) - 1

    return summary


class PipelineMetricsCollector:
    def __init__(
        self,
        db: DBManager,
        log_path: str | None = None,
        rate_window_seconds: int = 4 * 3600,
    ):
        self.db = db
        self.history: deque = deque(maxlen=20)  # (timestamp, evaluated_count)
        self.log_path = resolve_log_path(log_path)
        self.rate_window_seconds = rate_window_seconds
        self._translation_cache: tuple[Any, dict[str, Any]] | None = None
        self._translation_cache_at = 0.0

    def _translation_summary(self) -> dict[str, Any]:
        """Read translation history at most once every 10 seconds."""
        now = time.monotonic()
        if (
            self._translation_cache is not None
            and now - self._translation_cache_at < 10.0
        ):
            return self._translation_cache[1]
        cycles, in_progress = read_translation_cycles(self.log_path)
        summary = summarize_translation_rates(
            cycles,
            self.rate_window_seconds,
            fallback_points=read_translation_history(self.log_path) if not cycles else None,
        )
        summary["in_progress_since"] = in_progress
        self._translation_cache = (now, summary)
        self._translation_cache_at = now
        return summary

    def fetch_all(self) -> Dict[str, Any]:
        """Fetch all metrics in fast, optimized queries."""
        with self.db.get_session() as s:
            # 1. Chunks Summary
            chunks_row = s.execute(text("""
                SELECT
                    count(*) as total,
                    count(*) FILTER (WHERE approved IS TRUE) as approved,
                    count(*) FILTER (WHERE approved IS FALSE) as rejected,
                    count(*) FILTER (WHERE approved IS NULL) as pending_eval,
                    count(*) FILTER (WHERE status = 'PENDING') as st_pending,
                    count(*) FILTER (WHERE status = 'SUBMITTING') as st_submitting,
                    count(*) FILTER (WHERE status = 'SUBMITTED') as st_submitted,
                    count(*) FILTER (WHERE status = 'DONE') as st_done,
                    count(*) FILTER (WHERE approved IS TRUE
                                     AND status NOT IN ('DONE', 'FAILED')) as approved_remaining,
                    count(*) FILTER (WHERE status = 'FAILED') as st_failed
                FROM chunks;
            """)).mappings().first()

            # 2. Documents Summary
            docs_row = s.execute(text("""
                SELECT
                    count(*) as total,
                    count(*) FILTER (WHERE status = 'ACTIVE') as active,
                    count(*) FILTER (WHERE status = 'COMPLETED') as completed,
                    count(*) FILTER (WHERE status = 'QUARANTINED') as quarantined
                FROM documents;
            """)).mappings().first()

            # 3. Top Quarantine Reasons
            quarantine_reasons = s.execute(text("""
                SELECT quarantine_reason, count(*) as count
                FROM documents
                WHERE status = 'QUARANTINED'
                GROUP BY quarantine_reason
                ORDER BY count DESC
                LIMIT 4;
            """)).fetchall()

            # 4. API Batches
            batches = s.execute(text("""
                SELECT status, count(*)
                FROM api_batches
                GROUP BY status;
            """)).fetchall()

            # 5. Translation Requests (if table exists)
            tr_counts = []
            try:
                tr_counts = s.execute(text("""
                    SELECT status, count(*)
                    FROM translation_requests
                    GROUP BY status;
                """)).fetchall()
            except Exception:
                pass

            # 6. Domain Breakdown
            domains = s.execute(text("""
                SELECT domain,
                       count(*) as total,
                       count(*) FILTER (WHERE approved IS TRUE) as approved,
                       count(*) FILTER (WHERE approved IS FALSE) as rejected,
                       count(*) FILTER (WHERE approved IS NULL) as pending_eval,
                       count(*) FILTER (WHERE status = 'DONE') as done
                FROM chunks
                GROUP BY domain
                ORDER BY total DESC;
            """)).fetchall()

        # Update evaluation history for velocity
        now = time.time()
        evaluated = (chunks_row["approved"] or 0) + (chunks_row["rejected"] or 0)
        self.history.append((now, evaluated))

        velocity_per_sec = 0.0
        if len(self.history) >= 2:
            dt = self.history[-1][0] - self.history[0][0]
            de = self.history[-1][1] - self.history[0][1]
            if dt > 0.5:
                velocity_per_sec = max(0.0, de / dt)

        translation = self._translation_summary()

        # Output CSV files
        final_csv = inspect_csv_file(PROJECT_ROOT / "final_translations.csv")
        prep_csv = inspect_csv_file(PROJECT_ROOT / "preprocessed_translations.csv")

        return {
            "timestamp": datetime.now(timezone.utc),
            "chunks": chunks_row,
            "docs": docs_row,
            "quarantine_reasons": quarantine_reasons,
            "batches": dict(batches),
            "translation_requests": dict(tr_counts),
            "domains": domains,
            "velocity_per_sec": velocity_per_sec,
            "translation": translation,
            "rate_window_seconds": self.rate_window_seconds,
            "final_csv": final_csv,
            "prep_csv": prep_csv,
            "processes": get_pipeline_processes(),
        }


def make_dashboard(data: Dict[str, Any]) -> Group:
    """Build Rich Renderables for live pipeline dashboard."""
    chunks = data["chunks"]
    docs = data["docs"]
    total_chunks = chunks["total"] or 0
    approved = chunks["approved"] or 0
    rejected = chunks["rejected"] or 0
    pending_eval = chunks["pending_eval"] or 0
    evaluated = approved + rejected

    app_pct = (approved / evaluated * 100) if evaluated > 0 else 0.0
    rej_pct = (rejected / evaluated * 100) if evaluated > 0 else 0.0
    eval_pct = (evaluated / total_chunks * 100) if total_chunks > 0 else 0.0

    velocity = data["velocity_per_sec"]
    velocity_min = velocity * 60.0
    eta_str = "Completed" if pending_eval == 0 else "Calculating..."
    if pending_eval > 0 and velocity > 0.1:
        eta_sec = pending_eval / velocity
        eta_str = str(timedelta(seconds=int(eta_sec)))

    translation = data.get("translation", {})
    window_hours = data.get("rate_window_seconds", 4 * 3600) / 3600.0
    approved_remaining = chunks.get("approved_remaining") or 0

    def _rate_text(rate: float | None) -> str:
        if not rate or rate <= 0:
            return "[dim]no data[/dim]"
        return f"[bold cyan]{rate * 3600:,.0f}[/bold cyan] chunks/hour"

    def _eta_text(rate: float | None) -> str:
        if approved_remaining <= 0:
            return "[bold green]Completed[/bold green]"
        if not rate or rate <= 0:
            return "[dim]—[/dim]"
        return f"[bold yellow]{timedelta(seconds=int(approved_remaining / rate))}[/bold yellow]"

    last_ts = translation.get("last_ts")
    last_ts_str = (
        last_ts.strftime("%Y-%m-%d %H:%M:%S")
        if last_ts is not None
        else "[dim]no cycle history[/dim]"
    )
    last_cycle_str = "[dim]no completed cycle[/dim]"
    if translation.get("last_cycle_seconds") and translation.get("last_cycle_chunks"):
        last_cycle_str = (
            f"{translation['last_cycle_chunks']:,} chunks in "
            f"{timedelta(seconds=int(translation['last_cycle_seconds']))}"
        )

    window_str = (
        f"{translation['window_chunks']:,} chunks over "
        f"{translation['window_cycles']} cycles"
        if translation.get("window_chunks") is not None
        else "[dim]not enough history[/dim]"
    )

    in_progress = translation.get("in_progress_since")
    if in_progress is not None:
        elapsed = datetime.now() - in_progress
        if elapsed.total_seconds() >= 0:
            cycle_state = (
                f"[bold green]running[/bold green] "
                f"({timedelta(seconds=int(elapsed.total_seconds()))}, "
                f"since {in_progress.strftime('%H:%M:%S')})"
            )
        else:
            cycle_state = "[bold green]running[/bold green]"
    else:
        cycle_state = "[dim]idle / between cycles[/dim]"

    # Header Panel
    hostname = platform.node()
    now_str = data["timestamp"].strftime("%Y-%m-%d %H:%M:%S UTC")
    procs = data["processes"]
    if procs:
        p0 = procs[0]
        proc_str = f"[bold green]RUNNING[/bold green] (PID {p0['pid']} | RAM {p0['mem_mb']:.1f} MB | Uptime {p0['uptime']})"
    else:
        proc_str = "[yellow]IDLE / NO DAEMON[/yellow]"

    batches = data["batches"]
    active_batch_count = sum(v for k, v in batches.items() if str(k).upper() in ("VALIDATING", "IN_PROGRESS", "FINALIZING"))
    spend_badge = "[bold red]ACTIVE BATCHES SUBMITTED[/bold red]" if active_batch_count > 0 else "[bold green]NO ACTIVE BATCHES[/bold green]"

    header_text = Text.from_markup(
        f"[bold cyan]⚡ QUICK PIPELINE MONITOR[/bold cyan]  •  Host: [bold]{hostname}[/bold]  •  "
        f"Time: {now_str}  •  Process: {proc_str}  •  {spend_badge}"
    )

    # Card 1: Chunk Approval Status
    t_app = Table(show_header=False, box=None, padding=(0, 1))
    t_app.add_column("Key", style="bold")
    t_app.add_column("Val", justify="right")
    t_app.add_row("Total Chunks:", f"[bold white]{total_chunks:,}[/bold white]")
    t_app.add_row("Evaluated:", f"{evaluated:,} ({eval_pct:.1f}%)")
    t_app.add_row("  ✓ Approved:", f"[bold green]{approved:,}[/bold green] ({app_pct:.1f}%)")
    t_app.add_row("  ✗ Rejected:", f"[bold red]{rejected:,}[/bold red] ({rej_pct:.1f}%)")
    t_app.add_row("  ⏳ Pending Eval:", f"[bold yellow]{pending_eval:,}[/bold yellow]")
    p_approval = Panel(t_app, title="[bold]1. Chunk Gate & Approval[/bold]", border_style="cyan")

    # Card 2: Pipeline Execution State
    t_exec = Table(show_header=False, box=None, padding=(0, 1))
    t_exec.add_column("Key", style="bold")
    t_exec.add_column("Val", justify="right")
    t_exec.add_row("Queue (Pending):", f"[white]{(chunks['st_pending'] or 0):,}[/white]")
    t_exec.add_row("Submitting:", f"[yellow]{(chunks['st_submitting'] or 0):,}[/yellow]")
    t_exec.add_row("Submitted (In-Flight):", f"[cyan]{(chunks['st_submitted'] or 0):,}[/cyan]")
    t_exec.add_row("Done (Translated):", f"[bold green]{(chunks['st_done'] or 0):,}[/bold green]")
    t_exec.add_row("Failed:", f"[bold red]{(chunks['st_failed'] or 0):,}[/bold red]")
    p_exec = Panel(t_exec, title="[bold]2. Execution Lifecycle[/bold]", border_style="magenta")

    # Card 3: Batch API & Translation Files
    t_api = Table(show_header=False, box=None, padding=(0, 1))
    t_api.add_column("Key", style="bold")
    t_api.add_column("Val", justify="right")
    t_api.add_row("Active Batches:", f"[bold yellow]{active_batch_count}[/bold yellow]")
    completed_batches = sum(v for k, v in batches.items() if str(k).upper() == "COMPLETED")
    t_api.add_row("Completed Batches:", f"[green]{completed_batches}[/green]")
    tr = data["translation_requests"]
    in_flight_tr = sum(v for k, v in tr.items() if str(k).lower() in ("prepared", "submitted"))
    t_api.add_row("In-Flight Requests:", f"[cyan]{in_flight_tr:,}[/cyan]")

    f_csv = data["final_csv"]
    p_csv = data["prep_csv"]
    final_info = f"{f_csv['lines']:,} rows ({f_csv['size_mb']:.1f} MB)" if f_csv["exists"] else "[dim]not created[/dim]"
    prep_info = f"{p_csv['lines']:,} rows ({p_csv['size_mb']:.1f} MB)" if p_csv["exists"] else "[dim]not created[/dim]"
    t_api.add_row("final_translations:", f"[bold green]{final_info}[/bold green]")
    t_api.add_row("preprocessed_csv:", f"[bold blue]{prep_info}[/bold blue]")
    p_api = Panel(t_api, title="[bold]3. OpenAI Batches & Output CSVs[/bold]", border_style="green")

    # Top Cards Layout (3 columns)
    cards_table = Table.grid(expand=True)
    cards_table.add_column(ratio=1)
    cards_table.add_column(ratio=1)
    cards_table.add_column(ratio=1)
    cards_table.add_row(p_approval, p_exec, p_api)

    # Middle: Domain Breakdown Table
    dom_table = Table(title="Domain Distribution & Approval Progress", expand=True, box=None, header_style="bold cyan")
    dom_table.add_column("Domain", style="bold", ratio=3)
    dom_table.add_column("Total Chunks", justify="right", ratio=1)
    dom_table.add_column("Approved", justify="right", style="green", ratio=1)
    dom_table.add_column("Rejected", justify="right", style="red", ratio=1)
    dom_table.add_column("Approval %", justify="right", ratio=1)
    dom_table.add_column("Pending Eval", justify="right", style="yellow", ratio=1)
    dom_table.add_column("Done (Trans)", justify="right", style="cyan", ratio=1)

    for r in data["domains"]:
        d_name, d_total, d_app, d_rej, d_pend, d_done = r[0], r[1], r[2], r[3], r[4], r[5]
        d_eval = d_app + d_rej
        d_pct = (d_app / d_eval * 100) if d_eval > 0 else 0.0
        dom_table.add_row(
            str(d_name),
            f"{d_total:,}",
            f"{d_app:,}",
            f"{d_rej:,}",
            f"{d_pct:.1f}%",
            f"{d_pend:,}",
            f"{d_done:,}",
        )
    p_domains = Panel(dom_table, border_style="blue")

    # Bottom: Ingestion, Quarantine, and Velocity
    t_bot = Table.grid(expand=True)
    t_bot.add_column(ratio=1)
    t_bot.add_column(ratio=1)
    t_bot.add_column(ratio=1)

    # Docs & Quarantine info
    t_docs = Table(show_header=False, box=None, padding=(0, 1))
    t_docs.add_column("Key", style="bold")
    t_docs.add_column("Val", justify="right")
    t_docs.add_row("Total PDFs:", f"[bold white]{(docs['total'] or 0):,}[/bold white]")
    t_docs.add_row("Active Docs:", f"[green]{(docs['active'] or 0):,}[/green]")
    t_docs.add_row("Completed Docs:", f"[cyan]{(docs['completed'] or 0):,}[/cyan]")
    t_docs.add_row("Quarantined Docs:", f"[bold red]{(docs['quarantined'] or 0):,}[/bold red]")

    # Top quarantine reasons
    q_reasons = data["quarantine_reasons"]
    if q_reasons:
        t_docs.add_row("[dim]Top Quarantine Causes:[/dim]", "")
        for reason, count in q_reasons:
            clean_reason = (reason or "unknown").split(":")[0][:30]
            t_docs.add_row(f"  • {clean_reason}:", f"[red]{count:,}[/red]")

    # Velocity & ETA info
    t_vel = Table(show_header=False, box=None, padding=(0, 1))
    t_vel.add_column("Key", style="bold")
    t_vel.add_column("Val", justify="right")
    t_vel.add_row("Evaluation Velocity:", f"[bold green]{velocity:.1f}[/bold green] chunks/sec")
    t_vel.add_row("Evaluation Rate:", f"[bold cyan]{velocity_min:.0f}[/bold cyan] chunks/min")
    t_vel.add_row("Est. Completion ETA:", f"[bold yellow]{eta_str}[/bold yellow]")
    t_vel.add_row("Live Refresh Interval:", "3.0s (interactive)")
    t_vel.add_row("Keyboard Shortcut:", "Ctrl+C to exit")

    p_docs = Panel(t_docs, title="[bold]Document Ingestion & Quarantine[/bold]", border_style="yellow")
    p_vel = Panel(t_vel, title="[bold]Throughput & Velocity[/bold]", border_style="green")

    # Translation throughput derived from daemon cycle start/finish lines
    t_trans = Table(show_header=False, box=None, padding=(0, 1))
    t_trans.add_column("Key", style="bold")
    t_trans.add_column("Val", justify="right")
    t_trans.add_row("Done (Translated):", f"[bold green]{(chunks['st_done'] or 0):,}[/bold green]")
    t_trans.add_row("Last cycle:", last_cycle_str)
    t_trans.add_row("Rate (last cycle):", _rate_text(translation.get("recent_per_sec")))
    t_trans.add_row(
        f"Rate ({window_hours:g}h average):",
        _rate_text(translation.get("window_per_sec")),
    )
    t_trans.add_row(f"{window_hours:g}h window:", window_str)
    t_trans.add_row(
        "Effective sec/chunk:",
        (
            f"[bold]{1.0 / translation['window_per_sec']:.1f}s[/bold]"
            if translation.get("window_per_sec")
            else "[dim]—[/dim]"
        ),
    )
    t_trans.add_row(
        "Approved remaining:",
        f"[bold yellow]{approved_remaining:,}[/bold yellow]",
    )
    t_trans.add_row(
        f"ETA ({window_hours:g}h rate):",
        _eta_text(translation.get("window_per_sec")),
    )
    t_trans.add_row("Current cycle:", cycle_state)
    t_trans.add_row("Last finish:", f"[dim]{last_ts_str}[/dim]")

    p_trans = Panel(
        t_trans,
        title="[bold]Translation Throughput & ETA[/bold]",
        border_style="bright_green",
    )

    t_bot.add_row(p_docs, p_vel, p_trans)

    return Group(
        Panel(header_text, style="white on navy_blue" if not data.get("no_color") else "none"),
        cards_table,
        p_domains,
        t_bot,
    )


def main():
    parser = argparse.ArgumentParser(description="Watch Quick Pipeline status in real-time.")
    parser.add_argument("--once", action="store_true", help="Print single snapshot and exit")
    parser.add_argument("--interval", type=float, default=3.0, help="Refresh interval in seconds (default: 3.0)")
    parser.add_argument("--db-url", type=str, default=None, help="Database connection URL override")
    parser.add_argument(
        "--log-file",
        type=str,
        default=None,
        help="Daemon log with cycle/STATS lines (default: logs/quick_pipeline.log)",
    )
    parser.add_argument(
        "--rate-window",
        type=float,
        default=4.0,
        help="Translation-rate averaging window in hours (default: 4.0)",
    )
    parser.add_argument("--no-color", action="store_true", help="Disable colored output")
    args = parser.parse_args()

    db_url = resolve_db_url(args.db_url)
    console = Console(no_color=args.no_color)
    db = DBManager(db_url)
    collector = PipelineMetricsCollector(
        db,
        log_path=args.log_file,
        rate_window_seconds=max(60, int(args.rate_window * 3600)),
    )

    if args.once:
        data = collector.fetch_all()
        data["no_color"] = args.no_color
        dashboard = make_dashboard(data)
        console.print(dashboard)
        return

    # Live UI mode
    console.clear()
    with Live(console=console, refresh_per_second=4, screen=True) as live:
        try:
            while True:
                data = collector.fetch_all()
                data["no_color"] = args.no_color
                dashboard = make_dashboard(data)
                live.update(dashboard)
                time.sleep(max(1.0, args.interval))
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
