import json
import logging
import openai
from sqlalchemy import text
from db_manager import DBManager
from math_protection import (
    ManifestV1,
    MathProtectionError,
    ParseStatus,
    SpanConfidence,
    SpanRecord,
    restore,
    validate_protected,
    validate_restored_candidate,
)
from models import (
    APIBatch,
    BatchStatus,
    Chunk,
    ChunkStatus,
    Document,
    DocumentStatus,
    TranslationProtectionMode,
    TranslationRequest,
    TranslationRequestStatus,
)
from translate_accounts import Accounts
from translate_batch import parse_output_line, parse_custom_id
from translation_postprocess import TranslationPostprocessor
import concurrent.futures
from translate_batch import with_api_retry
from chunk_cache import cache_path, load_chunk_texts
from operator_output import EventKey, OutcomeLabel, format_record
from worker_extractor import resolve_math_protection_config

logger = logging.getLogger("worker_syncer")


def _load_manifest_v1(manifest_json):
    """Parse the persisted closed v1 shape without repairing any field."""
    if not isinstance(manifest_json, str):
        raise ValueError("manifest_missing")
    try:
        data = json.loads(manifest_json)
        if not isinstance(data, dict) or set(data) != {
            "version",
            "strategy",
            "source_sha256",
            "masked_sha256",
            "namespace",
            "parse_status",
            "spans",
        }:
            raise ValueError("manifest_corrupt")
        if not isinstance(data["spans"], list):
            raise ValueError("manifest_corrupt")
        spans = []
        for item in data["spans"]:
            if not isinstance(item, dict) or set(item) != {
                "ordinal",
                "placeholder",
                "raw",
                "start",
                "end",
                "confidence",
            }:
                raise ValueError("manifest_corrupt")
            spans.append(
                SpanRecord(
                    ordinal=item["ordinal"],
                    placeholder=item["placeholder"],
                    raw=item["raw"],
                    start=item["start"],
                    end=item["end"],
                    confidence=SpanConfidence(item["confidence"]),
                )
            )
        manifest = ManifestV1(
            version=data["version"],
            strategy=data["strategy"],
            source_sha256=data["source_sha256"],
            masked_sha256=data["masked_sha256"],
            namespace=data["namespace"],
            parse_status=ParseStatus(data["parse_status"]),
            spans=tuple(spans),
        )
    except (
        json.JSONDecodeError,
        KeyError,
        TypeError,
        ValueError,
    ) as exc:
        raise ValueError("manifest_corrupt") from exc
    if manifest.to_json() != manifest_json:
        raise ValueError("manifest_corrupt")
    return manifest


class SyncerWorker:
    """Polls in-flight OpenAI batches and commits their results.

    Unlike v1 there is no parquet write-back: PostgreSQL is the durable store.
    Translated chunks stay in the chunks table forever (fa_text), the
    postprocessor appends them to the raw/clean CSVs incrementally, and
    `mark_completed_documents` flips a document to COMPLETED once every one of
    its chunks is terminal.
    """

    def __init__(self, db: DBManager, cfg: dict, accounts: Accounts):
        self.db = db
        self.cfg = cfg
        self.allow_reorder = resolve_math_protection_config(cfg)[
            "allow_inline_reorder"
        ]
        self.accounts = accounts
        self.postprocessor = TranslationPostprocessor(cfg, db)

    def _apply_request_failure(
        self,
        session,
        batch,
        request,
        *,
        request_status,
        reason,
    ):
        chunk, disposition = self.db.apply_failed_translation_result(
            session,
            request_id=request.id,
            request_status=request_status,
            reason=reason,
            max_retries=self.cfg.get("max_chunk_retries", 3),
            fail_key=self.cfg.get(
                "fail_key", "__TRANSLATION_FAILED__"
            ),
        )
        logger.warning(
            "%s",
            format_record(
                EventKey.TRANSLATION_RESULT_REJECTED,
                (
                    OutcomeLabel.TERMINAL
                    if disposition == "terminal_failed"
                    else OutcomeLabel.RETRY
                ),
                batch_id=batch.api_batch_id,
                chunk_id=chunk.id,
                custom_id=request.custom_id,
                attempt=chunk.attempts,
                reason=reason,
                disposition=disposition,
            ),
        )
        return chunk

    def _raw_source_for_chunk(self, chunk, cache_by_document):
        texts = cache_by_document.get(chunk.document_id)
        if texts is None:
            texts = load_chunk_texts(
                cache_path(
                    self.cfg.get("chunks_dir", "translate_chunks"),
                    chunk.document_id,
                )
            )
            cache_by_document[chunk.document_id] = texts
        chunks = texts.get(str(chunk.document_id))
        if not chunks or not 0 <= chunk.chunk_idx < len(chunks):
            return None
        return chunks[chunk.chunk_idx]

    def poll_active_batches(self):
        """Finds in-flight batches in DB and polls OpenAI using concurrent threads."""
        with self.db.get_session() as session:
            active_batches = (
                session.query(APIBatch)
                .filter(
                    APIBatch.status.in_(
                        [
                            BatchStatus.IN_PROGRESS,
                            BatchStatus.VALIDATING,
                            BatchStatus.FINALIZING,
                        ]
                    )
                )
                .all()
            )
            batch_data = [(b.id, b.api_batch_id, b.env_key) for b in active_batches]

        if not batch_data:
            return

        logger.debug(f"Found {len(batch_data)} active batch(es) to poll")

        workers = self.cfg.get("poll_workers", 5)
        completed_count = 0

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(
                    self._poll_single_batch_thread, db_id, api_id, env_key
                ): api_id
                for db_id, api_id, env_key in batch_data
            }

            for future in concurrent.futures.as_completed(futures):
                api_id = futures[future]
                try:
                    future.result()
                    completed_count += 1
                except Exception as e:
                    logger.error(f"Thread critically failed for {api_id}: {e}")

        if completed_count > 0:
            logger.info(
                f"Finished polling cycle: {completed_count}/{len(batch_data)} active batches processed."
            )

    def _poll_single_batch_thread(self, db_batch_id, api_batch_id, env_key):
        """Isolated thread: handles its own DB session and API retries safely."""
        with self.db.get_session() as session:
            try:
                batch = session.get(APIBatch, db_batch_id)
                logger.debug(
                    f"Polling batch {batch.api_batch_id} (env={batch.env_key}, current_status={batch.status})"
                )

                if env_key in self.accounts.clients:
                    client = self.accounts.clients[env_key]
                else:
                    logger.warning(f"Key {env_key} missing! Using fallback key.")
                    client = self.accounts.client_for(env_key)

                job = with_api_retry(
                    lambda: client.batches.retrieve(api_batch_id),
                    f"retrieve batch {api_batch_id}",
                )

                old_status = batch.status
                try:
                    batch.status = BatchStatus(job.status)
                except ValueError:
                    logger.warning(
                        f"Unknown status '{job.status}'. Defaulting to IN_PROGRESS."
                    )
                    batch.status = BatchStatus.IN_PROGRESS

                batch.output_file_id = job.output_file_id
                batch.error_file_id = job.error_file_id

                if old_status != batch.status:
                    logger.info(
                        f"Batch {batch.api_batch_id} status changed: {old_status} -> {batch.status}"
                    )

                export_records = []
                if batch.status == BatchStatus.COMPLETED:
                    export_records = self._download_and_apply_results(
                        session, client, batch
                    )
                    session.flush()
                    self._revert_orphaned_chunks(session, batch)
                elif batch.status in [
                    BatchStatus.FAILED,
                    BatchStatus.EXPIRED,
                    BatchStatus.CANCELLED,
                ]:
                    logger.error(f"Batch {api_batch_id} terminally failed on OpenAI.")
                    self._mark_batch_failed(session, batch)

                session.commit()
                if batch.status == BatchStatus.COMPLETED:
                    try:
                        self.postprocessor.process(export_records)
                    except Exception:
                        # The translation result is already durable. Keep polling
                        # even when a local dataset handoff needs attention.
                        logger.exception(
                            "Postprocess failed after saving batch %s; translations remain in DB",
                            batch.api_batch_id,
                        )
                return batch.status

            except openai.APIStatusError as e:
                # Fatal API errors: dead key, mismatched org, out of quota.
                is_fatal = (
                    e.status_code in [401, 403, 404]
                    or "insufficient_quota" in str(e).lower()
                )

                if is_fatal:
                    session.rollback()
                    logger.error(
                        f"Fatal API error {e.status_code} for batch {api_batch_id}. Failing locally to unblock queue."
                    )
                    batch = session.get(APIBatch, db_batch_id)
                    batch.status = BatchStatus.FAILED
                    self._mark_batch_failed(session, batch)
                    session.commit()
                    return BatchStatus.FAILED
                else:
                    session.rollback()
                    logger.error(
                        f"OpenAI API status error for batch {api_batch_id}: {e}"
                    )
                    raise e

            except Exception as e:
                session.rollback()  # Prevents DB poisoning on crash
                logger.error(f"Thread failed to poll batch {api_batch_id}: {e}")
                raise e

    def _download_and_apply_results(self, session, client, batch):
        """Downloads translations and updates DB chunks to DONE or PENDING (retry)."""

        # Fetch all chunks for this batch in exactly ONE query.
        batch_chunks = session.query(Chunk).filter_by(batch_id=batch.id).all()
        chunk_map = {(str(c.document_id), int(c.chunk_idx)): c for c in batch_chunks}
        chunk_by_id = {chunk.id: chunk for chunk in batch_chunks}
        batch_requests = (
            session.query(TranslationRequest)
            .filter(TranslationRequest.batch_id == batch.id)
            .all()
        )
        request_map = {
            request.custom_id: request for request in batch_requests
        }

        max_retries = self.cfg.get("max_chunk_retries", 3)
        resolved_count = 0
        source_cache_by_document = {}

        # 1. Process successful outputs
        if batch.output_file_id:
            logger.info(
                f"Downloading results for batch {batch.api_batch_id} (output_file_id={batch.output_file_id})"
            )
            content = with_api_retry(
                lambda: client.files.content(batch.output_file_id).text,
                f"download results {batch.api_batch_id}",
            )
            for line in content.splitlines():
                if not line.strip():
                    continue

                try:  # one bad line must not roll back the batch
                    output = json.loads(line)
                    custom_id = output.get("custom_id")
                    if not isinstance(custom_id, str):
                        continue
                    request = request_map.get(custom_id)
                    if batch_requests and (
                        request is None
                        or request.status
                        != TranslationRequestStatus.SUBMITTED
                    ):
                        continue
                    corpus_id, idx, fa = parse_output_line(
                        line, self.cfg.get("fail_key", "__TRANSLATION_FAILED__")
                    )

                    chunk = (
                        chunk_by_id.get(request.chunk_id)
                        if request is not None
                        else chunk_map.get((str(corpus_id), int(idx)))
                    )
                    if not chunk:
                        continue

                    response = output.get("response")
                    if request is not None and (
                        output.get("error") is not None
                        or not isinstance(response, dict)
                        or response.get("status_code") != 200
                    ):
                        self._apply_request_failure(
                            session,
                            batch,
                            request,
                            request_status=(
                                TranslationRequestStatus.PROVIDER_ERROR
                            ),
                            reason="provider_error",
                        )
                        continue
                    if fa is None or fa == self.cfg.get("fail_key"):
                        if request is not None:
                            self._apply_request_failure(
                                session,
                                batch,
                                request,
                                request_status=(
                                    TranslationRequestStatus.PROVIDER_ERROR
                                ),
                                reason="provider_output_invalid",
                            )
                        else:
                            chunk.attempts += 1
                            if chunk.attempts > max_retries:
                                chunk.status = ChunkStatus.FAILED
                                chunk.fa_text = fa
                            else:
                                chunk.status = ChunkStatus.PENDING
                                chunk.batch_id = None
                    else:
                        if (
                            request is not None
                            and request.protection_mode
                            == TranslationProtectionMode.PROTECTED
                        ):
                            try:
                                manifest = _load_manifest_v1(
                                    request.manifest_json
                                )
                            except ValueError as exc:
                                reason = (
                                    str(exc)
                                    if str(exc)
                                    in {"manifest_missing", "manifest_corrupt"}
                                    else "manifest_corrupt"
                                )
                                self._apply_request_failure(
                                    session,
                                    batch,
                                    request,
                                    request_status=(
                                        TranslationRequestStatus.REJECTED
                                    ),
                                    reason=reason,
                                )
                                continue
                            validation = validate_protected(
                                fa, manifest, allow_reorder=self.allow_reorder
                            )
                            if not validation.accepted:
                                self._apply_request_failure(
                                    session,
                                    batch,
                                    request,
                                    request_status=(
                                        TranslationRequestStatus.REJECTED
                                    ),
                                    reason=validation.reason
                                    or "restoration_mismatch",
                                )
                                continue
                            try:
                                canonical_fa = restore(
                                    fa, manifest, allow_reorder=self.allow_reorder
                                )
                            except MathProtectionError:
                                self._apply_request_failure(
                                    session,
                                    batch,
                                    request,
                                    request_status=(
                                        TranslationRequestStatus.REJECTED
                                    ),
                                    reason="restoration_mismatch",
                                )
                                continue
                        else:
                            raw_source = self._raw_source_for_chunk(
                                chunk, source_cache_by_document
                            )
                            legacy_validation = (
                                validate_restored_candidate(raw_source, fa)
                                if raw_source is not None
                                else None
                            )
                            if (
                                legacy_validation is None
                                or not legacy_validation.accepted
                            ):
                                if request is not None:
                                    self._apply_request_failure(
                                        session,
                                        batch,
                                        request,
                                        request_status=(
                                            TranslationRequestStatus.REJECTED
                                        ),
                                        reason="legacy_raw_math_mismatch",
                                    )
                                else:
                                    chunk.attempts += 1
                                    chunk.batch_id = None
                                    chunk.fa_text = None
                                    if chunk.attempts > max_retries:
                                        chunk.status = ChunkStatus.FAILED
                                        chunk.fa_text = self.cfg.get(
                                            "fail_key",
                                            "__TRANSLATION_FAILED__",
                                        )
                                        disposition = "terminal_failed"
                                    else:
                                        chunk.status = ChunkStatus.PENDING
                                        disposition = "retry_pending"
                                    logger.warning(
                                        "%s",
                                        format_record(
                                            EventKey.TRANSLATION_RESULT_REJECTED,
                                            (
                                                OutcomeLabel.TERMINAL
                                                if disposition == "terminal_failed"
                                                else OutcomeLabel.RETRY
                                            ),
                                            batch_id=batch.api_batch_id,
                                            chunk_id=chunk.id,
                                            custom_id=custom_id,
                                            attempt=chunk.attempts,
                                            reason="legacy_raw_math_mismatch",
                                            disposition=disposition,
                                        ),
                                    )
                                continue
                            canonical_fa = fa

                        # PostgreSQL text/varchar cannot store NUL bytes returned by a provider.
                        canonical_fa = canonical_fa.replace("\x00", "")
                        
                        if request is not None:
                            chunk = self.db.apply_accepted_translation_result(
                                session,
                                request_id=request.id,
                                restored_fa=canonical_fa,
                            )
                        else:
                            chunk.status = ChunkStatus.DONE
                            chunk.fa_text = canonical_fa
                        logger.info(
                            "%s",
                            format_record(
                                EventKey.TRANSLATION_RESULT_ACCEPTED,
                                OutcomeLabel.ACCEPTED,
                                batch_id=batch.api_batch_id,
                                chunk_id=chunk.id,
                                custom_id=custom_id,
                                protection_mode=(
                                    request.protection_mode.value
                                    if request is not None
                                    else "legacy"
                                ),
                            ),
                        )

                        if chunk.source_hash:
                            waiting = (
                                session.query(Chunk)
                                .filter(
                                    Chunk.id != chunk.id,
                                    Chunk.source_hash == chunk.source_hash,
                                    Chunk.status == ChunkStatus.PENDING,
                                    Chunk.approved == True,
                                )
                                .all()
                            )
                            for duplicate in waiting:
                                duplicate_source = (
                                    self._raw_source_for_chunk(
                                        duplicate,
                                        source_cache_by_document,
                                    )
                                )
                                reuse_validation = (
                                    validate_restored_candidate(
                                        duplicate_source, canonical_fa
                                    )
                                    if duplicate_source is not None
                                    else None
                                )
                                if (
                                    reuse_validation is None
                                    or not reuse_validation.accepted
                                ):
                                    logger.warning(
                                        "%s",
                                        format_record(
                                            EventKey.TRANSLATION_REUSE_REJECTED,
                                            OutcomeLabel.REJECTED,
                                            chunk_id=duplicate.id,
                                            reason="reuse_raw_math_mismatch",
                                        ),
                                    )
                                    continue
                                if DBManager.conditionally_apply_reused_translation(
                                    self.db,
                                    session,
                                    chunk_id=duplicate.id,
                                    restored_fa=canonical_fa,
                                ):
                                    session.refresh(duplicate)
                                    batch_chunks.append(duplicate)
                                    logger.info(
                                        "%s",
                                        format_record(
                                            EventKey.TRANSLATION_REUSE_ACCEPTED,
                                            OutcomeLabel.ACCEPTED,
                                            chunk_id=duplicate.id,
                                        ),
                                    )
                        resolved_count += 1

                except Exception as e:
                    logger.error(
                        f"Failed to parse output line for {batch.api_batch_id}: {e}"
                    )

        # 2. Process error file
        if batch.error_file_id:
            logger.warning(f"Batch {batch.api_batch_id} has error file, downloading...")
            error_content = with_api_retry(
                lambda: client.files.content(batch.error_file_id).text,
                f"download error file {batch.api_batch_id}",
            )

            for line in error_content.splitlines():
                if not line.strip():
                    continue

                try:
                    err_data = json.loads(line)
                    custom_id = err_data.get("custom_id")
                    if not isinstance(custom_id, str):
                        continue

                    request = request_map.get(custom_id)
                    if batch_requests and (
                        request is None
                        or request.status
                        != TranslationRequestStatus.SUBMITTED
                    ):
                        continue
                    corpus_id, idx = parse_custom_id(custom_id)
                    chunk = (
                        chunk_by_id.get(request.chunk_id)
                        if request is not None
                        else chunk_map.get((str(corpus_id), int(idx)))
                    )
                    if not chunk:
                        continue

                    if request is not None:
                        self._apply_request_failure(
                            session,
                            batch,
                            request,
                            request_status=(
                                TranslationRequestStatus.PROVIDER_ERROR
                            ),
                            reason="provider_error",
                        )
                    else:
                        chunk.attempts += 1
                        if chunk.attempts > max_retries:
                            chunk.status = ChunkStatus.FAILED
                            chunk.fa_text = self.cfg.get(
                                "fail_key", "__TRANSLATION_FAILED__"
                            )
                        else:
                            chunk.status = ChunkStatus.PENDING
                            chunk.batch_id = None

                except Exception as e:
                    logger.error(
                        f"Failed to parse error line for {batch.api_batch_id}: {e}"
                    )

        logger.info(
            f"Applied {resolved_count} successful translations for batch {batch.api_batch_id}"
        )
        try:
            return self._export_records_for_done_chunks(session, batch_chunks)
        except Exception:
            # CSV handoff metadata must never make a successfully downloaded
            # translation batch fail its database transaction.
            logger.exception(
                "Could not prepare postprocess records for batch %s",
                batch.api_batch_id,
            )
            return []

    def _export_records_for_done_chunks(self, session, chunks):
        """Build exporter-schema rows for newly DONE chunks in this batch."""
        done_chunks = [chunk for chunk in chunks if chunk.status == ChunkStatus.DONE]
        if not done_chunks:
            return []

        chunks_dir = self.cfg.get("chunks_dir", "translate_chunks")
        chunks_by_doc = {}
        for chunk in done_chunks:
            chunks_by_doc.setdefault(chunk.document_id, []).append(chunk)

        doc_map = {
            d.id: d
            for d in session.query(Document)
            .filter(Document.id.in_(chunks_by_doc))
            .all()
        }

        records = []
        for doc_id, doc_chunks in chunks_by_doc.items():
            texts = load_chunk_texts(cache_path(chunks_dir, doc_id))
            chunk_texts = texts.get(str(doc_id))
            doc = doc_map.get(doc_id)
            domain = doc.domain if doc else "unknown"

            for chunk in doc_chunks:
                en_text = (
                    chunk_texts[chunk.chunk_idx]
                    if chunk_texts and chunk.chunk_idx < len(chunk_texts)
                    else None
                )
                if not en_text or not chunk.fa_text:
                    logger.warning(
                        "Skipping postprocess export for %s:%s: missing source or translation",
                        doc_id,
                        chunk.chunk_idx,
                    )
                    continue
                records.append(
                    {
                        "id": f"{doc_id}:{chunk.chunk_idx}",
                        "en": en_text,
                        "fa": chunk.fa_text,
                        "domain": domain,
                    }
                )
        return records

    def _mark_batch_failed(self, session, batch):
        """Reverts chunks to PENDING if a batch fails entirely on OpenAI's end."""
        chunks = session.query(Chunk).filter_by(batch_id=batch.id).all()
        requests_by_chunk_id = {
            request.chunk_id: request
            for request in session.query(TranslationRequest)
            .filter(
                TranslationRequest.batch_id == batch.id,
                TranslationRequest.status
                == TranslationRequestStatus.SUBMITTED,
            )
            .all()
        }
        logger.info(
            f"Marking batch {batch.api_batch_id} as failed, reverting {len(chunks)} chunk(s)"
        )
        for chunk in chunks:
            request = requests_by_chunk_id.get(chunk.id)
            if request is not None:
                self._apply_request_failure(
                    session,
                    batch,
                    request,
                    request_status=TranslationRequestStatus.PROVIDER_ERROR,
                    reason="provider_batch_failed",
                )
            else:
                chunk.attempts += 1
                if chunk.attempts > self.cfg.get(
                    "max_chunk_retries", 3
                ):
                    chunk.status = ChunkStatus.FAILED
                    chunk.fa_text = self.cfg["fail_key"]
                else:
                    chunk.status = ChunkStatus.PENDING
                    chunk.batch_id = None

    def mark_completed_documents(self):
        """Flip ACTIVE documents whose chunks are all terminal to COMPLETED.

        Terminal means: translated (done), permanently failed, or rejected by
        approval (approved IS FALSE). Chunks and their fa_text stay in the DB —
        PostgreSQL is the durable output store.
        """
        with self.db.get_session() as session:
            sql = text(
                """
                UPDATE documents SET status = 'COMPLETED'
                WHERE status = 'ACTIVE'
                  AND NOT EXISTS (
                    SELECT 1 FROM chunks
                    WHERE chunks.document_id = documents.id
                      AND chunks.status::text IN ('PENDING', 'SUBMITTING', 'SUBMITTED')
                      AND chunks.approved IS NOT FALSE
                  )
                  AND EXISTS (
                    SELECT 1 FROM chunks WHERE chunks.document_id = documents.id
                  )
                """
            )
            n = session.execute(sql).rowcount
            session.commit()
        if n:
            logger.info(f"Marked {n} document(s) as completed")

    def _revert_orphaned_chunks(self, session, batch):
        """Safety net: reverts chunks that OpenAI silently dropped back to PENDING."""
        orphans = (
            session.query(Chunk)
            .filter_by(batch_id=batch.id, status=ChunkStatus.SUBMITTED)
            .all()
        )
        if not orphans:
            return

        logger.warning(
            f"Reverting {len(orphans)} orphaned chunks from batch {batch.api_batch_id}"
        )
        requests_by_chunk_id = {
            request.chunk_id: request
            for request in session.query(TranslationRequest)
            .filter(
                TranslationRequest.batch_id == batch.id,
                TranslationRequest.status
                == TranslationRequestStatus.SUBMITTED,
                TranslationRequest.chunk_id.in_(
                    [chunk.id for chunk in orphans]
                ),
            )
            .all()
        }
        for chunk in orphans:
            request = requests_by_chunk_id.get(chunk.id)
            if request is not None:
                self._apply_request_failure(
                    session,
                    batch,
                    request,
                    request_status=TranslationRequestStatus.PROVIDER_ERROR,
                    reason="provider_output_missing",
                )
            else:
                chunk.attempts += 1
                chunk.status = ChunkStatus.PENDING
                chunk.batch_id = None
