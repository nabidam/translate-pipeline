from datetime import datetime, timezone

from sqlalchemy import and_, create_engine, select, update, func, or_
from sqlalchemy.orm import aliased, sessionmaker
from models import (
    APIBatch,
    Base,
    BatchStatus,
    Chunk,
    ChunkStatus,
    TranslationProtectionMode,
    TranslationRequest,
    TranslationRequestStatus,
)
import logging

logger = logging.getLogger("db_manager")


class DBManager:
    def __init__(self, db_url: str):
        logger.info("Creating database engine (pool_size=20, max_overflow=10)")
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

    def prepare_translation_request(
        self,
        *,
        chunk_id: int,
        custom_id: str,
        contract_version: int,
        protection_mode: TranslationProtectionMode,
        source_sha256: str,
        masked_sha256: str,
        manifest_json: str | None,
    ) -> int:
        """Commit one immutable prepared request while its chunk is locked."""
        with self.get_session() as session:
            chunk = session.execute(
                select(Chunk)
                .where(Chunk.id == chunk_id)
                .with_for_update()
            ).scalar_one()
            if chunk.status != ChunkStatus.SUBMITTING:
                raise ValueError(
                    "translation request requires a SUBMITTING chunk"
                )
            latest_request = session.execute(
                select(TranslationRequest)
                .where(
                    TranslationRequest.chunk_id == chunk_id
                )
                .order_by(TranslationRequest.request_no.desc())
                .limit(1)
            ).scalar_one_or_none()
            if (
                latest_request is not None
                and latest_request.status == TranslationRequestStatus.PREPARED
            ):
                raise ValueError(
                    "chunk already has a prepared translation request"
                )
            request = TranslationRequest(
                chunk_id=chunk_id,
                custom_id=custom_id,
                request_no=(
                    latest_request.request_no + 1
                    if latest_request is not None
                    else 1
                ),
                contract_version=contract_version,
                protection_mode=protection_mode,
                source_sha256=source_sha256,
                masked_sha256=masked_sha256,
                manifest_json=manifest_json,
                status=TranslationRequestStatus.PREPARED,
            )
            session.add(request)
            session.commit()
            return request.id

    def link_translation_requests(
        self,
        request_ids: list[int],
        *,
        api_batch_id: str,
        env_key: str,
        status: BatchStatus,
        input_file_id: str,
    ) -> int:
        """Atomically link prepared requests and their canonical chunks."""
        if not request_ids:
            raise ValueError("request_ids must not be empty")
        unique_ids = set(request_ids)
        if len(unique_ids) != len(request_ids):
            raise ValueError("request_ids must be unique")
        with self.get_session() as session:
            requests = list(
                session.scalars(
                    select(TranslationRequest)
                    .where(TranslationRequest.id.in_(unique_ids))
                    .with_for_update()
                )
            )
            if len(requests) != len(unique_ids) or any(
                request.status != TranslationRequestStatus.PREPARED
                or request.batch_id is not None
                for request in requests
            ):
                raise ValueError("all requests must be unlinked and prepared")
            chunk_ids = {request.chunk_id for request in requests}
            chunks = list(
                session.scalars(
                    select(Chunk)
                    .where(Chunk.id.in_(chunk_ids))
                    .with_for_update()
                )
            )
            if len(chunks) != len(chunk_ids) or any(
                chunk.status != ChunkStatus.SUBMITTING for chunk in chunks
            ):
                raise ValueError(
                    "all canonical chunks must be SUBMITTING"
                )

            batch = APIBatch(
                api_batch_id=api_batch_id,
                env_key=env_key,
                status=status,
                input_file_id=input_file_id,
            )
            session.add(batch)
            session.flush()
            submitted_at = datetime.now(timezone.utc)
            for request in requests:
                request.batch = batch
                request.status = TranslationRequestStatus.SUBMITTED
                request.submitted_at = submitted_at
            for chunk in chunks:
                chunk.batch = batch
                chunk.status = ChunkStatus.SUBMITTED
            session.commit()
            return batch.id

    def abandon_translation_requests(self, request_ids: list[int]) -> int:
        """Abandon local failures and return chunks without using attempts."""
        if not request_ids:
            return 0
        unique_ids = set(request_ids)
        if len(unique_ids) != len(request_ids):
            raise ValueError("request_ids must be unique")
        with self.get_session() as session:
            requests = list(
                session.scalars(
                    select(TranslationRequest)
                    .where(TranslationRequest.id.in_(unique_ids))
                    .with_for_update()
                )
            )
            if len(requests) != len(unique_ids) or any(
                request.status != TranslationRequestStatus.PREPARED
                or request.batch_id is not None
                for request in requests
            ):
                raise ValueError("all requests must be unlinked and prepared")
            chunk_ids = {request.chunk_id for request in requests}
            chunks = list(
                session.scalars(
                    select(Chunk)
                    .where(Chunk.id.in_(chunk_ids))
                    .with_for_update()
                )
            )
            if len(chunks) != len(chunk_ids):
                raise ValueError("canonical chunk is missing")
            if any(
                chunk.status != ChunkStatus.SUBMITTING for chunk in chunks
            ):
                raise ValueError(
                    "all canonical chunks must be SUBMITTING"
                )
            for request in requests:
                request.status = TranslationRequestStatus.ABANDONED
            for chunk in chunks:
                chunk.status = ChunkStatus.PENDING
                chunk.batch_id = None
            session.commit()
            return len(requests)

    def apply_accepted_translation_result(
        self,
        session,
        *,
        request_id: int,
        restored_fa: str,
    ) -> Chunk:
        """Stage accepted request and chunk state in the caller's transaction."""
        request = session.execute(
            select(TranslationRequest)
            .where(TranslationRequest.id == request_id)
            .with_for_update()
        ).scalar_one()
        if request.status != TranslationRequestStatus.SUBMITTED:
            raise ValueError("translation request must be submitted")
        chunk = session.execute(
            select(Chunk)
            .where(Chunk.id == request.chunk_id)
            .with_for_update()
        ).scalar_one()
        if (
            chunk.status != ChunkStatus.SUBMITTED
            or chunk.batch_id != request.batch_id
        ):
            raise ValueError(
                "accepted translation requires its submitted canonical chunk"
            )
        request.status = TranslationRequestStatus.ACCEPTED
        request.validation_reason = None
        request.resolved_at = datetime.now(timezone.utc)
        chunk.status = ChunkStatus.DONE
        chunk.fa_text = restored_fa
        return chunk

    def apply_failed_translation_result(
        self,
        session,
        *,
        request_id: int,
        request_status: TranslationRequestStatus,
        reason: str,
        max_retries: int,
        fail_key: str,
    ) -> tuple[Chunk, str]:
        """Stage one rejected/provider-error result and bounded disposition."""
        if request_status not in {
            TranslationRequestStatus.REJECTED,
            TranslationRequestStatus.PROVIDER_ERROR,
        }:
            raise ValueError("request failure status is invalid")
        request = session.execute(
            select(TranslationRequest)
            .where(TranslationRequest.id == request_id)
            .with_for_update()
        ).scalar_one()
        if request.status != TranslationRequestStatus.SUBMITTED:
            raise ValueError("translation request must be submitted")
        chunk = session.execute(
            select(Chunk)
            .where(Chunk.id == request.chunk_id)
            .with_for_update()
        ).scalar_one()
        if (
            chunk.status != ChunkStatus.SUBMITTED
            or chunk.batch_id != request.batch_id
        ):
            raise ValueError(
                "failed translation requires its submitted canonical chunk"
            )
        request.status = request_status
        request.validation_reason = reason
        request.resolved_at = datetime.now(timezone.utc)
        chunk.attempts += 1
        chunk.batch_id = None
        if chunk.attempts > max_retries:
            chunk.status = ChunkStatus.FAILED
            chunk.fa_text = fail_key
            disposition = "terminal_failed"
        else:
            chunk.status = ChunkStatus.PENDING
            chunk.fa_text = None
            disposition = "retry_pending"
        return chunk, disposition

    def conditionally_apply_reused_translation(
        self,
        session,
        *,
        chunk_id: int,
        restored_fa: str,
    ) -> bool:
        """Complete an approved pending duplicate without overwriting a race."""
        result = session.execute(
            update(Chunk)
            .where(
                Chunk.id == chunk_id,
                Chunk.status == ChunkStatus.PENDING,
                Chunk.approved.is_(True),
            )
            .values(status=ChunkStatus.DONE, fa_text=restored_fa)
        )
        return result.rowcount == 1

    def reset_submitting_chunks(self) -> tuple[int, int]:
        """Recover chunks orphaned in SUBMITTING by a crash mid-submission.

        SUBMITTING is a transient lock held by the extractor only while it is
        building/uploading a batch. Nothing is mid-flight at process startup, so
        any chunk still in SUBMITTING was abandoned by a killed process and would
        otherwise be stuck forever (lock_pending_chunks only picks PENDING).
        Call this once on startup, before workers run.

        PREPARED requests are committed one per chunk while the batch file is
        still being built, so a kill leaves durable request rows behind a batch
        that was never uploaded. Releasing the chunk alone is not enough:
        prepare_translation_request refuses a chunk whose latest request is
        PREPARED, so the chunk would come back PENDING and then fail forever,
        stalling every later cycle. An unlinked PREPARED request can only be
        such a leftover at startup, so abandon it in the same transaction --
        including ones whose chunk was already released by an earlier
        incomplete recovery.

        Returns (chunks released, requests abandoned).
        """
        with self.get_session() as session:
            abandoned = (
                session.query(TranslationRequest)
                .filter(
                    TranslationRequest.status == TranslationRequestStatus.PREPARED,
                    TranslationRequest.batch_id.is_(None),
                )
                .update(
                    {TranslationRequest.status: TranslationRequestStatus.ABANDONED},
                    synchronize_session=False,
                )
            )
            released = (
                session.query(Chunk)
                .filter(Chunk.status == ChunkStatus.SUBMITTING)
                .update(
                    {Chunk.status: ChunkStatus.PENDING, Chunk.batch_id: None},
                    synchronize_session=False,
                )
            )
            session.commit()
            return released, abandoned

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
                Chunk.approved.is_(True),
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
            earlier_fresh_duplicate = aliased(Chunk)
            earlier_fresh_duplicate_exists = (
                select(earlier_fresh_duplicate.id)
                .where(
                    earlier_fresh_duplicate.source_hash == Chunk.source_hash,
                    earlier_fresh_duplicate.id < Chunk.id,
                    earlier_fresh_duplicate.status == ChunkStatus.PENDING,
                    earlier_fresh_duplicate.approved.is_(True),
                    earlier_fresh_duplicate.attempts == 0,
                )
                .exists()
            )
            if excluded_domains:
                earlier_fresh_duplicate_exists = (
                    select(earlier_fresh_duplicate.id)
                    .where(
                        earlier_fresh_duplicate.source_hash == Chunk.source_hash,
                        earlier_fresh_duplicate.id < Chunk.id,
                        earlier_fresh_duplicate.status == ChunkStatus.PENDING,
                        earlier_fresh_duplicate.approved.is_(True),
                        earlier_fresh_duplicate.attempts == 0,
                        or_(
                            earlier_fresh_duplicate.domain.is_(None),
                            ~earlier_fresh_duplicate.domain.in_(excluded_domains),
                        ),
                    )
                    .exists()
                )
            # A duplicate source waits for the in-flight canonical request.
            # Select only one canonical hash per input file.  Otherwise the
            # extractor would lock 5,000 rows and silently omit same-source
            # followers while producing the JSONL.
            fresh_conditions.append(
                and_(
                    or_(Chunk.source_hash.is_(None), ~active_duplicate_exists),
                    or_(
                        Chunk.source_hash.is_(None),
                        ~earlier_fresh_duplicate_exists,
                    ),
                )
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
                earlier_retry_duplicate = aliased(Chunk)
                earlier_retry_duplicate_exists = (
                    select(earlier_retry_duplicate.id)
                    .where(
                        earlier_retry_duplicate.source_hash == Chunk.source_hash,
                        earlier_retry_duplicate.id < Chunk.id,
                        earlier_retry_duplicate.status == ChunkStatus.PENDING,
                        earlier_retry_duplicate.approved.is_(True),
                        earlier_retry_duplicate.attempts > 0,
                    )
                    .exists()
                )
                if excluded_domains:
                    earlier_retry_duplicate_exists = (
                        select(earlier_retry_duplicate.id)
                        .where(
                            earlier_retry_duplicate.source_hash == Chunk.source_hash,
                            earlier_retry_duplicate.id < Chunk.id,
                            earlier_retry_duplicate.status == ChunkStatus.PENDING,
                            earlier_retry_duplicate.approved.is_(True),
                            earlier_retry_duplicate.attempts > 0,
                            or_(
                                earlier_retry_duplicate.domain.is_(None),
                                ~earlier_retry_duplicate.domain.in_(excluded_domains),
                            ),
                        )
                        .exists()
                    )
                retry_conditions = [
                    Chunk.status == ChunkStatus.PENDING,
                    Chunk.approved.is_(True),
                    Chunk.attempts > 0,
                    and_(
                        or_(Chunk.source_hash.is_(None), ~active_duplicate_exists),
                        or_(
                            Chunk.source_hash.is_(None),
                            ~earlier_retry_duplicate_exists,
                        ),
                    ),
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
                    return []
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
