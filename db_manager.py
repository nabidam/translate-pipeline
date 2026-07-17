from sqlalchemy import create_engine, select, update, func, or_
from sqlalchemy.orm import aliased, sessionmaker
from models import Base, Chunk, ChunkStatus
import logging

logger = logging.getLogger("db_manager")


class DBManager:
    def __init__(self, db_url: str):
        logger.info(f"Creating database engine (pool_size=20, max_overflow=10)")
        # Pool size accommodates your max concurrent workers
        self.engine = create_engine(db_url, pool_size=20, max_overflow=10)
        self.SessionLocal = sessionmaker(
            autocommit=False, autoflush=False, bind=self.engine
        )
        logger.info("Database engine created")

    def init_db(self):
        logger.info("Initializing database tables...")
        Base.metadata.create_all(bind=self.engine)
        logger.info("Database tables initialized.")

    def get_session(self):
        logger.debug("Creating new database session")
        return self.SessionLocal()

    def reset_submitting_chunks(self) -> int:
        """Recover chunks orphaned in SUBMITTING by a crash mid-submission.

        SUBMITTING is a transient lock held by the extractor only while it is
        building/uploading a batch. Nothing is mid-flight at process startup, so
        any chunk still in SUBMITTING was abandoned by a killed process and would
        otherwise be stuck forever (lock_pending_chunks only picks PENDING).
        Call this once on startup, before workers run.
        """
        with self.get_session() as session:
            n = (
                session.query(Chunk)
                .filter(Chunk.status == ChunkStatus.SUBMITTING)
                .update({Chunk.status: ChunkStatus.PENDING}, synchronize_session=False)
            )
            session.commit()
            return n

    def status_snapshot(self):
        """Return (status_counts, approval_counts) dicts for progress logging.

        Two cheap GROUP BY aggregates over the chunks table. Keys are the
        ChunkStatus enum members / the approved bool (True/False/None).
        """
        with self.get_session() as session:
            status_counts = dict(
                session.query(Chunk.status, func.count()).group_by(Chunk.status).all()
            )
            approval_counts = dict(
                session.query(Chunk.approved, func.count())
                .group_by(Chunk.approved)
                .all()
            )
        return status_counts, approval_counts

    def lock_pending_chunks(
        self, limit: int = 5000, excluded_domains: set[str] | None = None
    ) -> list:
        """
        Atomically selects PENDING chunks and marks them as SUBMITTING.
        Phase 1: Only locks fresh chunks (attempts == 0).
        Phase 2: If no fresh chunks exist, falls back to retry chunks (attempts > 0).
        """
        excluded_domains = excluded_domains or set()
        domain_filter = (
            or_(Chunk.domain.is_(None), ~Chunk.domain.in_(excluded_domains))
            if excluded_domains
            else None
        )
        with self.get_session() as session:
            # PHASE 1: Try to lock only fresh, untouched chunks
            logger.debug(f"Locking pending chunks: Phase 1 (fresh, limit={limit})")
            fresh_conditions = [
                Chunk.status == ChunkStatus.PENDING,
                Chunk.approved == True,
                Chunk.attempts == 0,
            ]
            active_duplicate = aliased(Chunk)
            active_duplicate_exists = (
                select(active_duplicate.id)
                .where(
                    active_duplicate.source_hash == Chunk.source_hash,
                    active_duplicate.id != Chunk.id,
                    active_duplicate.status.in_(
                        [ChunkStatus.SUBMITTING, ChunkStatus.SUBMITTED]
                    ),
                )
                .exists()
            )
            # A duplicate source waits for the in-flight canonical request.
            # NULL hashes are retained for pre-migration rows.
            fresh_conditions.append(
                or_(Chunk.source_hash.is_(None), ~active_duplicate_exists)
            )
            if domain_filter is not None:
                fresh_conditions.append(domain_filter)
            stmt_fresh = (
                select(Chunk.id)
                .where(*fresh_conditions)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )

            chunk_ids = [row[0] for row in session.execute(stmt_fresh)]

            # PHASE 2: If no fresh chunks exist, we are in the "final phase". Process retries.
            if not chunk_ids:
                logger.debug(
                    f"Locking pending chunks: Phase 2 (retries, limit={limit})"
                )
                retry_conditions = [
                    Chunk.status == ChunkStatus.PENDING,
                    Chunk.approved == True,
                    Chunk.attempts > 0,
                    or_(Chunk.source_hash.is_(None), ~active_duplicate_exists),
                ]
                if domain_filter is not None:
                    retry_conditions.append(domain_filter)
                stmt_retry = (
                    select(Chunk.id)
                    .where(*retry_conditions)
                    .limit(limit)
                    .with_for_update(skip_locked=True)
                )
                chunk_ids = [row[0] for row in session.execute(stmt_retry)]

            # If still empty, the queue is completely drained
            if not chunk_ids:
                logger.debug("No pending chunks found (queue drained)")
                return []

            if len(chunk_ids) < limit:
                # Keep accumulating while the approver still has work, but do
                # not strand the final approved tail once approval is drained.
                # `limit` is a maximum Batch API size, not a requirement.
                approval_conditions = [
                    Chunk.status == ChunkStatus.PENDING,
                    Chunk.approved.is_(None),
                ]
                if domain_filter is not None:
                    approval_conditions.append(domain_filter)
                awaiting_approval = session.execute(
                    select(Chunk.id).where(*approval_conditions).limit(1)
                ).first()
                if awaiting_approval:
                    logger.info(
                        "Found %d approved chunks (< batch limit); waiting for "
                        "the approver before submitting a partial batch",
                        len(chunk_ids),
                    )
                    return None
                logger.info(
                    "Approval queue drained; submitting final partial batch of %d chunks",
                    len(chunk_ids),
                )

            # Mark the selected chunks so no other process touches them
            logger.debug(f"Locking {len(chunk_ids)} chunk(s) as SUBMITTING")
            update_stmt = (
                update(Chunk)
                .where(Chunk.id.in_(chunk_ids))
                .values(status=ChunkStatus.SUBMITTING)
            )
            session.execute(update_stmt)
            session.commit()

            # Fetch full objects to return
            locked = session.query(Chunk).filter(Chunk.id.in_(chunk_ids)).all()
            logger.debug(f"Locked {len(locked)} chunk(s) successfully")
            return locked
