#!/usr/bin/env python3
"""Check ingestion health, deduplication integrity, running processes, and progress.

Read-only diagnostic tool for inspecting:
1. Running processes (detecting duplicate daemons/workers).
2. Database deduplication integrity (rel_path uniqueness, sha256 duplicates, chunk integrity).
3. Disk vs DB ingestion status (PDFs on disk vs ingested, un-ingested remaining, progress %).
4. Live ingestion velocity (docs/sec, recent additions, estimated completion time).
5. OpenAI Batch API spend guard (verifying no accidental batch submissions).
6. Recent pipeline logs and errors.

Usage:
    # Single snapshot report:
    uv run python scripts/check_ingestion_health.py

    # Live monitoring mode (refreshes every 5s):
    uv run python scripts/check_ingestion_health.py --watch
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone, timedelta
import os
from pathlib import Path
import sys
import time
from typing import Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv
import psutil
from sqlalchemy import func
import yaml

from db_manager import DBManager
from models import APIBatch, Chunk, ChunkStatus, Document, DocumentStatus, TranslationRequest


LAUNCHER_NAMES = {"bash", "sh", "zsh", "dash", "uv"}
ALLOWED_ENTRYPOINT_SCRIPTS = {
    Path("main.py"),
    Path("scripts/drain_approver.py"),
    Path("drain_approver.py"),
    Path("scripts/reapprove_rejected_chunks.py"),
    Path("reapprove_rejected_chunks.py"),
}


def is_pipeline_entrypoint(
    cmdline: List[str],
    cwd: Optional[str] = None,
    project_root: Path = PROJECT_ROOT,
) -> bool:
    """Check if command line executes a designated pipeline entrypoint of this repository."""
    if not cmdline:
        return False
    exe = Path(cmdline[0]).name.lower()
    if not (exe.startswith("python") or exe == "pypy" or exe.startswith("pypy3")):
        return False

    allowed_abs_paths = {(project_root / p).resolve() for p in ALLOWED_ENTRYPOINT_SCRIPTS}

    idx = 1
    target_path = None
    while idx < len(cmdline):
        arg = cmdline[idx]
        if arg == "-m" and idx + 1 < len(cmdline):
            mod = cmdline[idx + 1]
            mod_path = Path(*mod.split(".")).with_suffix(".py")
            proc_cwd = Path(cwd).resolve() if cwd else project_root.resolve()
            target_path = (proc_cwd / mod_path).resolve()
            break
        elif arg == "-c":
            return False
        elif arg.startswith("-"):
            idx += 1
            continue
        else:
            p = Path(arg)
            if not p.is_absolute():
                proc_cwd = Path(cwd).resolve() if cwd else project_root.resolve()
                target_path = (proc_cwd / p).resolve()
            else:
                target_path = p.resolve()
            break

    if target_path is None:
        return False
    return target_path in allowed_abs_paths


def is_launcher_wrapper(
    cmdline: List[str],
    cwd: Optional[str] = None,
    project_root: Path = PROJECT_ROOT,
) -> bool:
    """Check if command line is a shell launcher wrapping a pipeline entrypoint."""
    if not cmdline:
        return False
    first_token = Path(cmdline[0]).name.lower()
    if first_token not in LAUNCHER_NAMES:
        return False
    cmd_str = " ".join(cmdline)
    root_str = str(project_root.resolve()).rstrip("/")
    proc_cwd = str(Path(cwd).resolve()) if cwd else root_str
    if proc_cwd != root_str and root_str not in cmd_str:
        return False
    return any(target in cmd_str for target in ("main.py", "drain_approver.py", "reapprove_rejected_chunks.py"))


def check_running_processes() -> Tuple[List[dict], List[dict]]:
    """Inspect system processes for running quick_pipeline instances.

    Returns:
        (root_instances, all_pipeline_procs)
    """
    all_procs = []
    current_pid = os.getpid()

    for proc in psutil.process_iter(["pid", "ppid", "name", "cmdline", "create_time", "cpu_percent", "memory_info", "cwd"]):
        try:
            pid = proc.info["pid"]
            if pid == current_pid:
                continue

            cmdline = proc.info.get("cmdline") or []
            cwd = proc.info.get("cwd") or ""

            is_entry = is_pipeline_entrypoint(cmdline, cwd)
            is_launcher = is_launcher_wrapper(cmdline, cwd)
            if not is_entry and not is_launcher:
                continue

            create_dt = datetime.fromtimestamp(proc.info["create_time"], tz=timezone.utc)
            uptime = datetime.now(timezone.utc) - create_dt
            uptime_str = str(uptime).split(".")[0]
            mem_mb = (proc.info["memory_info"].rss / (1024 * 1024)) if proc.info["memory_info"] else 0

            all_procs.append({
                "pid": pid,
                "ppid": proc.info["ppid"],
                "name": proc.info["name"],
                "cmd": " ".join(cmdline),
                "cmdline": cmdline,
                "cwd": cwd,
                "is_entrypoint": is_entry,
                "is_launcher": is_launcher,
                "started_at": create_dt.strftime("%Y-%m-%d %H:%M:%S UTC"),
                "uptime": uptime_str,
                "cpu_pct": proc.info["cpu_percent"],
                "mem_mb": round(mem_mb, 1),
            })
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue

    children_pids = {p["ppid"] for p in all_procs}
    proc_by_pid = {p["pid"]: p for p in all_procs}

    root_instances = []
    for p in all_procs:
        ppid = p["ppid"]
        # If this process is a launcher that spawned child pipeline processes, omit the wrapper
        if p.get("is_launcher") and p["pid"] in children_pids:
            continue
        # If this process is an actual entrypoint, it is always a root daemon instance
        if p.get("is_entrypoint"):
            root_instances.append(p)
            continue
        # If parent is an actual entrypoint (not a launcher), this process is a child worker
        if ppid in proc_by_pid and not proc_by_pid[ppid].get("is_launcher"):
            continue
        root_instances.append(p)

    return root_instances, all_procs


class DomainDiskCounts(dict):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.paths = set()
        self.paths_by_domain = {}


def scan_pdfs_on_disk(input_root: str, domain_dirs: Dict[str, str]) -> Dict[str, int]:
    """Count PDF files on disk grouped by domain."""
    counts = DomainDiskCounts({dom: 0 for dom in domain_dirs.values()})
    for dom in domain_dirs.values():
        counts.paths_by_domain[dom] = set()
    if not os.path.isdir(input_root):
        return counts

    for entry in sorted(os.listdir(input_root)):
        dir_path = os.path.join(input_root, entry)
        if not os.path.isdir(dir_path):
            continue
        domain = domain_dirs.get(entry)
        if domain is None:
            continue
        pdf_count = 0
        for root, _dirs, files in os.walk(dir_path):
            for name in files:
                if name.lower().endswith(".pdf"):
                    pdf_count += 1
                    rel_path = os.path.relpath(os.path.join(root, name), input_root)
                    counts.paths.add(rel_path)
                    counts.paths_by_domain.setdefault(domain, set()).add(rel_path)
        counts[domain] = counts.get(domain, 0) + pdf_count

    return counts


def get_db_stats(db: DBManager) -> dict:
    """Fetch counts, deduplication checks, and velocity metrics from PostgreSQL."""
    stats = {}
    with db.get_session() as s:
        # 1. Document counts by status
        doc_status_counts = dict(
            s.query(Document.status, func.count(Document.id)).group_by(Document.status).all()
        )
        total_docs = sum(doc_status_counts.values())

        # Document counts by domain
        doc_domain_counts = dict(
            s.query(Document.domain, func.count(Document.id)).group_by(Document.domain).all()
        )

        # Quarantine reasons
        quarantine_counts = dict(
            s.query(Document.quarantine_reason, func.count(Document.id))
            .filter(Document.status == DocumentStatus.QUARANTINED)
            .group_by(Document.quarantine_reason)
            .all()
        )

        # 2. Chunk counts
        chunk_status_counts = dict(
            s.query(Chunk.status, func.count(Chunk.id)).group_by(Chunk.status).all()
        )
        total_chunks = sum(chunk_status_counts.values())

        chunk_appr_counts = dict(
            s.query(Chunk.approved, func.count(Chunk.id)).group_by(Chunk.approved).all()
        )

        # 3. Deduplication integrity checks
        # Duplicate rel_path (MUST be 0)
        dup_rel_path = (
            s.query(Document.rel_path, func.count(Document.id))
            .group_by(Document.rel_path)
            .having(func.count(Document.id) > 1)
            .count()
        )

        # Duplicate sha256 among ACTIVE documents (MUST be 0)
        dup_sha_active = (
            s.query(Document.sha256, func.count(Document.id))
            .filter(Document.status == DocumentStatus.ACTIVE)
            .group_by(Document.sha256)
            .having(func.count(Document.id) > 1)
            .count()
        )

        # Duplicate (document_id, chunk_idx) (MUST be 0)
        dup_chunk_idx = (
            s.query(Chunk.document_id, Chunk.chunk_idx, func.count(Chunk.id))
            .group_by(Chunk.document_id, Chunk.chunk_idx)
            .having(func.count(Chunk.id) > 1)
            .count()
        )

        # 4. Ingestion velocity: documents added in the last 1m, 5m, 15m
        now = datetime.now(timezone.utc)
        t_1m = now - timedelta(minutes=1)
        t_5m = now - timedelta(minutes=5)
        t_15m = now - timedelta(minutes=15)

        docs_last_1m = s.query(Document).filter(Document.created_at >= t_1m).count()
        docs_last_5m = s.query(Document).filter(Document.created_at >= t_5m).count()
        docs_last_15m = s.query(Document).filter(Document.created_at >= t_15m).count()

        # Latest 3 inserted documents
        latest_docs = (
            s.query(Document.id, Document.rel_path, Document.status, Document.created_at)
            .order_by(Document.id.desc())
            .limit(3)
            .all()
        )

        # 5. Spend / batch submissions check
        api_batches_count = s.query(APIBatch).count()
        requests_count = s.query(TranslationRequest).count()
        submitted_chunks = s.query(Chunk).filter(
            Chunk.status.in_((ChunkStatus.SUBMITTING, ChunkStatus.SUBMITTED, ChunkStatus.DONE))
        ).count()

        db_rel_paths = {row[0] for row in s.query(Document.rel_path).all()}

    stats["documents"] = {
        "total": total_docs,
        "rel_paths": db_rel_paths,
        "by_status": {str(k.value if hasattr(k, "value") else k): v for k, v in doc_status_counts.items()},
        "by_domain": doc_domain_counts,
        "quarantines": quarantine_counts,
        "latest": [
            {
                "id": d.id,
                "rel_path": d.rel_path,
                "status": str(d.status.value if hasattr(d.status, "value") else d.status),
                "created_at": d.created_at.strftime("%H:%M:%S UTC") if d.created_at else "N/A",
            }
            for d in latest_docs
        ],
    }
    stats["chunks"] = {
        "total": total_chunks,
        "by_status": {str(k.value if hasattr(k, "value") else k): v for k, v in chunk_status_counts.items()},
        "approved_true": chunk_appr_counts.get(True, 0),
        "approved_false": chunk_appr_counts.get(False, 0),
        "approved_null": chunk_appr_counts.get(None, 0),
    }
    stats["integrity"] = {
        "duplicate_rel_paths": dup_rel_path,
        "duplicate_active_sha256": dup_sha_active,
        "duplicate_chunk_indices": dup_chunk_idx,
    }
    stats["velocity"] = {
        "docs_last_1m": docs_last_1m,
        "docs_last_5m": docs_last_5m,
        "docs_last_15m": docs_last_15m,
        "rate_per_sec": round(docs_last_5m / 300.0, 2) if docs_last_5m > 0 else 0.0,
    }
    stats["submissions"] = {
        "api_batches": api_batches_count,
        "translation_requests": requests_count,
        "submitted_chunks": submitted_chunks,
    }
    return stats


def read_recent_logs(log_dir: str = "logs", n_lines: int = 15) -> List[str]:
    """Read the tail of logs/quick_pipeline.log."""
    log_file = os.path.join(log_dir, "quick_pipeline.log")
    if not os.path.exists(log_file):
        return [f"(Log file not found at {log_file})"]

    try:
        with open(log_file, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
            return [line.rstrip() for line in lines[-n_lines:]]
    except Exception as e:
        return [f"(Error reading log file: {e})"]


def render_report(root_instances: list[dict], all_procs: list[dict], disk_counts: dict[str, int], db_stats: dict, log_lines: list[str]) -> None:
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    print("=" * 80)
    print(f"  QUICK_PIPELINE INGESTION HEALTH & DEDUPLICATION AUDIT  ({now_str})")
    print("=" * 80)

    # 1. Process Status & Concurrency
    print("\n[1] PROCESS STATUS & CONCURRENCY")
    main_instances = [p for p in root_instances if "main.py" in p["cmd"]]
    if len(main_instances) > 1:
        print("  \033[91m\033[1m[WARNING] MULTIPLE DISTINCT main.py DAEMON INSTANCES DETECTED!\033[0m")
        print("  Running more than one daemon on the same database can cause concurrent double-submissions.")
        for p in main_instances:
            print(f"    - Root PID {p['pid']} | CPU: {p['cpu_pct']}% | MEM: {p['mem_mb']} MB | Up: {p['uptime']} | Cmd: {p['cmd'][:75]}")
    elif len(main_instances) == 1:
        p = main_instances[0]
        print("  \033[92m[OK] Exactly 1 active daemon instance running:\033[0m")
        print(f"    - Root PID {p['pid']} | CPU: {p['cpu_pct']}% | MEM: {p['mem_mb']} MB | Up: {p['uptime']}")
        print(f"      Command: {p['cmd']}")
        child_pids = [cp['pid'] for cp in all_procs if cp['ppid'] == p['pid']]
        if child_pids:
            print(f"      Child process worker(s): PIDs {child_pids}")
    else:
        print("  [INFO] No active main.py daemon process is running from this directory.")

    other_instances = [p for p in root_instances if "main.py" not in p["cmd"]]
    if other_instances:
        print("  Other pipeline worker/diagnostic processes:")
        for p in other_instances:
            print(f"    - PID {p['pid']} | Up: {p['uptime']} | Cmd: {p['cmd'][:75]}")

    # 2. Database Deduplication & Integrity
    integ = db_stats["integrity"]
    print("\n[2] DATABASE DEDUPLICATION & INTEGRITY")
    rel_ok = (integ["duplicate_rel_paths"] == 0)
    sha_ok = (integ["duplicate_active_sha256"] == 0)
    chk_ok = (integ["duplicate_chunk_indices"] == 0)

    print(f"  - Duplicate document rel_paths     : {integ['duplicate_rel_paths']} " + ("\033[92m[CLEAN]\033[0m" if rel_ok else "\033[91m[CORRUPT]\033[0m"))
    print(f"  - Duplicate active content sha256   : {integ['duplicate_active_sha256']} " + ("\033[92m[CLEAN]\033[0m" if sha_ok else "\033[91m[DUPLICATES EXIST]\033[0m"))
    print(f"  - Duplicate (doc_id, chunk_idx)    : {integ['duplicate_chunk_indices']} " + ("\033[92m[CLEAN]\033[0m" if chk_ok else "\033[91m[CORRUPT]\033[0m"))

    quar = db_stats["documents"]["quarantines"]
    if quar:
        print("  - Quarantined duplicates / corruptions safely handled:")
        for r, cnt in quar.items():
            r_str = str(r) if r is not None else "(none)"
            print(f"      * {r_str:<25}: {cnt:,} documents")

    # 3. Disk vs DB Ingestion Progress
    docs = db_stats["documents"]
    total_disk_pdfs = sum(disk_counts.values())
    total_db_docs = docs["total"]
    db_rel_paths = set(docs.get("rel_paths") or [])

    disk_paths = getattr(disk_counts, "paths", None)
    if disk_paths:
        remaining = len(disk_paths - db_rel_paths)
        ingested_disk = len(disk_paths & db_rel_paths)
        pct_done = (ingested_disk / total_disk_pdfs * 100.0) if total_disk_pdfs > 0 else 0.0
    else:
        remaining = max(0, total_disk_pdfs - total_db_docs)
        pct_done = (total_db_docs / total_disk_pdfs * 100.0) if total_disk_pdfs > 0 else 0.0

    print("\n[3] INGESTION PROGRESS (Discovered PDFs on Disk vs PostgreSQL)")
    if total_disk_pdfs > 0:
        print(f"  Total PDFs on disk:        {total_disk_pdfs:>8,}")
        print(f"  Already ingested in DB:    {total_db_docs:>8,} ({pct_done:5.1f}%)")
        print(f"  Remaining to ingest:       {remaining:>8,}")
    else:
        print(f"  Already ingested in DB:    {total_db_docs:>8,}")
        print("  (PDF disk tree root not found locally or configured path does not match this machine)")

    if total_disk_pdfs > 0:
        print("\n  Per-domain breakdown:")
        print(f"    {'Domain':<30} {'Disk':>8} {'In DB':>8} {'Remaining':>10} {'Done%':>7}")
        print("    " + "-" * 67)
        paths_by_dom = getattr(disk_counts, "paths_by_domain", {})
        for dom in sorted(set(list(disk_counts.keys()) + list(docs["by_domain"].keys()))):
            d_disk = disk_counts.get(dom, 0)
            d_db = docs["by_domain"].get(dom, 0)
            if dom in paths_by_dom and paths_by_dom[dom]:
                d_rem = len(paths_by_dom[dom] - db_rel_paths)
                d_ingested = len(paths_by_dom[dom] & db_rel_paths)
                d_pct = (d_ingested / d_disk * 100.0) if d_disk > 0 else 0.0
            else:
                d_rem = max(0, d_disk - d_db)
                d_pct = (d_db / d_disk * 100.0) if d_disk > 0 else 0.0
            print(f"    {dom[:30]:<30} {d_disk:>8,} {d_db:>8,} {d_rem:>10,} {d_pct:>6.1f}%")

    # 4. Live Velocity & ETA
    vel = db_stats["velocity"]
    print("\n[4] LIVE INGESTION VELOCITY & ESTIMATED COMPLETION")
    print(f"  - Ingested in last 1 min  : {vel['docs_last_1m']:,} docs")
    print(f"  - Ingested in last 5 min  : {vel['docs_last_5m']:,} docs  ({vel['rate_per_sec']} docs/sec)")
    print(f"  - Ingested in last 15 min : {vel['docs_last_15m']:,} docs")

    if vel["rate_per_sec"] > 0 and remaining > 0:
        eta_seconds = remaining / vel["rate_per_sec"]
        eta_td = timedelta(seconds=int(eta_seconds))
        print(f"  - \033[1mEstimated Time Remaining (ETA)\033[0m: {eta_td}  (~{eta_seconds/60:.1f} minutes)")
    elif remaining == 0 and total_disk_pdfs > 0:
        print("  - \033[92mAll discovered PDFs on disk are fully ingested!\033[0m")
    elif vel["docs_last_5m"] == 0:
        print("  - Ingestion currently idle or awaiting next batch cycle.")

    if docs["latest"]:
        print("  Latest documents committed to PostgreSQL:")
        for ld in docs["latest"]:
            print(f"    * ID {ld['id']:<6} | {ld['status']:<11} | {ld['created_at']} | {ld['rel_path']}")

    # 5. Spend / Submission Guard Check
    sub = db_stats["submissions"]
    print("\n[5] RECORDED TRANSLATION SUBMISSION COUNTERS")
    if sub["api_batches"] == 0 and sub["translation_requests"] == 0 and sub["submitted_chunks"] == 0:
        print("  [RECORDED SUBMISSIONS: NONE]: 0 translation batches, 0 translation requests submitted.")
    else:
        print(f"  [RECORDED SUBMISSIONS]: {sub['api_batches']} batches, {sub['submitted_chunks']} chunks submitted.")

    # 6. Recent Logs Preview
    print("\n[6] RECENT PIPELINE LOGS (tail logs/quick_pipeline.log)")
    for line in log_lines[-10:]:
        print(f"  {line}")
    print("\n" + "=" * 80)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config.yaml", help="Path to config.yaml")
    parser.add_argument("--watch", "-w", action="store_true", help="Continuously refresh health display")
    parser.add_argument("--interval", type=int, default=5, help="Refresh interval in seconds for --watch")
    args = parser.parse_args()

    load_dotenv()
    db_url = os.environ.get("POSTGRES_URL")
    if not db_url:
        print("ERROR: POSTGRES_URL not set in environment or .env", file=sys.stderr)
        sys.exit(1)

    with open(args.config, "r", encoding="utf-8") as f:
        full_cfg = yaml.safe_load(f)

    source_cfg = full_cfg.get("source", {})
    input_root = source_cfg.get("input_root", "")
    domain_dirs = dict(source_cfg.get("domain_dirs", {}))

    db = DBManager(db_url)

    while True:
        disk_counts = scan_pdfs_on_disk(input_root, domain_dirs)
        root_procs, all_procs = check_running_processes()
        db_stats = get_db_stats(db)
        log_lines = read_recent_logs()

        if args.watch:
            os.system("clear" if os.name == "posix" else "cls")

        render_report(root_procs, all_procs, disk_counts, db_stats, log_lines)

        if not args.watch:
            break

        time.sleep(args.interval)


if __name__ == "__main__":
    main()
