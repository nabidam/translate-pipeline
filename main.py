import argparse
import time
import logging
import threading
from logging.handlers import RotatingFileHandler
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv
import yaml
import os

from db_manager import DBManager
from models import APIBatch, BatchStatus, ChunkStatus
from pdf_ingester import PdfIngesterWorker
from worker_approver import ApproverWorker
from worker_extractor import ExtractorWorker, resolve_math_protection_config
from worker_syncer import SyncerWorker
from domain_limits import DomainLimitPolicy
from translate_accounts import build_accounts
from translate_batch import build_system_prompt
from operator_output import startup_record
from dns_fallback import install_dns_fallback

logger = logging.getLogger("translate_main")


def setup_logging(log_dir="logs", log_level=logging.INFO):
    """Configure logging with rotating file handler and console output."""
    os.makedirs(log_dir, exist_ok=True)
    log_file = os.path.join(log_dir, "quick_pipeline.log")

    root_logger = logging.getLogger()
    root_logger.setLevel(log_level)

    fmt = logging.Formatter(
        "%(asctime)s | %(levelname)-8s | %(name)-20s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = RotatingFileHandler(
        log_file, maxBytes=10 * 1024 * 1024, backupCount=10, encoding="utf-8"
    )
    file_handler.setLevel(log_level)
    file_handler.setFormatter(fmt)

    console_handler = logging.StreamHandler()
    console_handler.setLevel(log_level)
    console_handler.setFormatter(fmt)

    root_logger.addHandler(file_handler)
    root_logger.addHandler(console_handler)

    # Silence per-request HTTP spam from the OpenAI client so the pipeline's
    # own progress logs are actually visible.
    for noisy in ("httpx", "httpcore", "openai", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def load_config():
    with open("config.yaml", "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def _next_utc_midnight(today):
    return datetime.combine(
        today + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc
    )


def _sleep_until(dt):
    delta = (dt - datetime.now(timezone.utc)).total_seconds()
    if delta > 0:
        time.sleep(delta)


def main():
    parser = argparse.ArgumentParser(
        description="PostgreSQL-backed PDF Translation Daemon"
    )
    parser.add_argument(
        "--poll-only",
        action="store_true",
        help="Only poll and sync active batches. Do not submit new batches.",
    )
    parser.add_argument(
        "--once", action="store_true", help="Run exactly one loop and exit."
    )
    args = parser.parse_args()

    load_dotenv()
    setup_logging()
    # WSL2 NAT resolver black-holes intermittently (2026-11-30, 2026-12-01):
    # install the in-process A-record fallback before any name resolution.
    install_dns_fallback()
    logger.info("=" * 60)
    logger.info("quick_pipeline translation daemon — PDF sources, OpenAI-compatible backends")
    logger.info("=" * 60)
    logger.info("Loading configuration from config.yaml")
    full_cfg = load_config()
    cfg = full_cfg["translate"]
    source_cfg = full_cfg["source"]
    cfg["math_protection"] = resolve_math_protection_config(cfg)
    logger.info(
        f"Config loaded: input_root={source_cfg.get('input_root')}, "
        f"batches_dir={cfg.get('batches_dir')}"
    )
    logger.info(
        "%s",
        startup_record(
            enabled=cfg["math_protection"]["enabled"],
            contract_version=cfg["math_protection"]["contract_version"],
        ),
    )
    os.makedirs(cfg.get("batches_dir", "translate_batches"), exist_ok=True)

    db_url = os.getenv(
        "POSTGRES_URL", "postgresql://user:pass@localhost:5432/quick_pipeline_db"
    )
    logger.info(f"Connecting to database: {db_url.split('@')[-1]}")

    db = DBManager(db_url)
    db.init_db()
    logger.info("Database connection established")
    domain_limits = DomainLimitPolicy(db, cfg)

    # Recover any chunks left in SUBMITTING by a previous crash so they are not
    # stranded (lock_pending_chunks only ever picks PENDING).
    recovered, abandoned = db.reset_submitting_chunks()
    if recovered or abandoned:
        logger.warning(
            f"Recovered {recovered} orphaned SUBMITTING chunk(s) -> PENDING, "
            f"abandoned {abandoned} orphaned PREPARED request(s)"
        )

    backend = (cfg.get("backend") or cfg.get("method") or "batch").lower().strip()
    logger.info(f"Translation backend: {backend}")
    if backend == "codex":
        from translate_accounts import Accounts, AccountPool
        accounts = Accounts({}, AccountPool([]))
        logger.info("Using OpenAI Codex CLI translation backend (per-chunk translation)")
    else:
        logger.info("Building LLM accounts from config")
        accounts = build_accounts(cfg["llm"])
        logger.info(f"Built {len(accounts.clients)} LLM account(s)")

    logger.info("Building system prompt")
    system_prompt = build_system_prompt(
        cfg["fail_key"],
        math_contract_version=(
            cfg["math_protection"]["contract_version"]
            if cfg["math_protection"]["enabled"]
            else None
        ),
        source_language=cfg.get("source_language", "English"),
        include_domain_context=bool(cfg.get("include_domain_context", False)),
    )

    logger.info("Initializing workers...")
    ingester = PdfIngesterWorker(db, cfg, source_cfg)
    approver = ApproverWorker(db, cfg, load_dotenv_fn=load_dotenv)
    extractor = ExtractorWorker(db, cfg, accounts, system_prompt)
    syncer = SyncerWorker(db, cfg, accounts)
    logger.info("All workers initialized")

    mode_str = "POLL-ONLY MODE" if args.poll_only else "FULL MODE"
    logger.info(f"Starting Translation Daemon in {mode_str}...")

    # Ingester and approver each run in their own thread so the main
    # poll/submit loop never blocks on PDF extraction or approval.
    stop_event = threading.Event()
    bg_threads = []
    if not args.once and not args.poll_only:
        for name, target in (
            ("ingester", ingester.run_forever),
            ("approver", approver.run_forever),
        ):
            t = threading.Thread(
                target=target, args=(stop_event,), name=name, daemon=True
            )
            t.start()
            bg_threads.append(t)

    max_poll = cfg.get("poll_interval_minutes", 10) * 60
    min_poll = cfg.get("min_poll_seconds", 30)
    backoff = min_poll

    prev_done = None
    prev_time = None

    def log_stats():
        nonlocal prev_done, prev_time
        try:
            sc, ac = db.status_snapshot()
        except Exception as e:
            logger.warning(f"Stats snapshot failed: {e}")
            return
        g = lambda d, k: d.get(k, 0)
        done = g(sc, ChunkStatus.DONE)
        now = time.time()
        rate = ""
        if prev_time is not None and now > prev_time:
            rate = f" | done_rate={(done - prev_done) / (now - prev_time):.1f}/s"
        prev_done, prev_time = done, now
        logger.info(
            "STATS | chunks: pending=%d submitting=%d submitted=%d done=%d failed=%d "
            "| approval: unevaluated=%d approved=%d rejected=%d%s"
            % (
                g(sc, ChunkStatus.PENDING),
                g(sc, ChunkStatus.SUBMITTING),
                g(sc, ChunkStatus.SUBMITTED),
                done,
                g(sc, ChunkStatus.FAILED),
                g(ac, None),
                g(ac, True),
                g(ac, False),
                rate,
            )
        )

    while True:
        today = datetime.now(timezone.utc).date()
        logger.info(f"--- Loop iteration: {today} ---")
        domain_limits.log_summary()

        # 1. Ingest & approve run continuously in their own threads (started
        #    above). They are only called inline for --once.
        if args.once:
            logger.info("[1-a] Ingesting new PDFs (inline for --once)...")
            ingester.ingest_new_pdfs()
            logger.info("[1-a2] Approving chunks (inline for --once)...")
            approver.approve_pending_chunks()
        logger.info("[1-b] Polling active batches...")
        syncer.poll_active_batches()
        logger.info("[1-c] Marking fully-terminal documents completed...")
        syncer.mark_completed_documents()

        # 2. Extract / submit phase
        if not args.poll_only:
            logger.info("[2]: Extracting and submitting cycle...")
            extractor.run_submission_cycle(today)
        else:
            logger.info("Skipping submission phase (--poll-only is active).")

        log_stats()

        if args.once:
            logger.info("Run-once flag provided. Cycle complete, exiting pipeline.")
            break

        # 3. Global state check for backoff logic
        logger.info("[3]: Checking active batches...")
        with db.get_session() as session:
            active_batches = (
                session.query(APIBatch)
                .filter(
                    APIBatch.status.in_(
                        [
                            BatchStatus.VALIDATING,
                            BatchStatus.IN_PROGRESS,
                            BatchStatus.FINALIZING,
                        ]
                    )
                )
                .count()
            )

        # 4. Rate-limit rotation check
        if backend != "codex" and accounts.pool.all_exhausted(today):
            if active_batches > 0:
                logger.info(
                    f"Accounts exhausted but {active_batches} batches in flight, polling to drain."
                )
                backoff = min_poll
            else:
                reset_at = _next_utc_midnight(today)
                logger.error(
                    f"All {len(accounts.clients)} accounts rate-limited, sleeping until {reset_at.isoformat()}"
                )
                _sleep_until(reset_at)
                backoff = min_poll
                continue

        # 5. Adaptive backoff logic
        if active_batches > 0:
            backoff = min_poll
        else:
            backoff = min(backoff * 2, max_poll)

        logger.info(f"Next poll in {backoff:.0f}s ({active_batches} active batches)")
        time.sleep(backoff)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        logger.info("Interrupted, shutting down.")
