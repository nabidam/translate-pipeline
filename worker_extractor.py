import os
import json
import threading
import logging
from datetime import datetime
import openai
from sqlalchemy.orm import aliased
from db_manager import DBManager
from math_protection import validate_restored_candidate
from models import (
    APIBatch,
    BatchStatus,
    Chunk,
    ChunkStatus,
    TranslationProtectionMode,
)
from domain_limits import DomainLimitPolicy
from translate_batch import build_batch_line, build_domain_context, prepare_protected_batch_line
from translate_accounts import Accounts
from translate_batch import with_api_retry, is_daily_limit_error
from chunk_cache import load_chunk_texts, cache_path
from source_gate import en_dedup_hash
from normal_translator import NormalConfig, NormalTranslator, build_normal_request
from translation_postprocess import TranslationPostprocessor
from operator_output import EventKey, OutcomeLabel, format_record

logger = logging.getLogger("worker_extractor")


def resolve_math_protection_config(cfg: dict) -> dict:
    """Return the validated effective feature state for new submissions."""
    configured = cfg.get("math_protection")
    if configured is None:
        configured = {}
    if not isinstance(configured, dict):
        raise ValueError("translate.math_protection must be a mapping")
    enabled = configured.get("enabled", False)
    contract_version = configured.get("contract_version", 1)
    sample_limit = configured.get("dryrun_failure_sample_limit", 20)
    allow_inline_reorder = configured.get("allow_inline_reorder", False)
    if not isinstance(enabled, bool):
        raise ValueError("translate.math_protection.enabled must be a boolean")
    if (
        isinstance(contract_version, bool)
        or not isinstance(contract_version, int)
    ):
        raise ValueError(
            "translate.math_protection.contract_version must be an integer"
        )
    if not isinstance(allow_inline_reorder, bool):
        raise ValueError(
            "translate.math_protection.allow_inline_reorder must be a boolean"
        )
    if enabled and contract_version != 1:
        raise ValueError(
            "unsupported enabled math protection contract version: "
            f"{contract_version}"
        )
    if (
        isinstance(sample_limit, bool)
        or not isinstance(sample_limit, int)
        or not 1 <= sample_limit <= 100
    ):
        raise ValueError(
            "translate.math_protection.dryrun_failure_sample_limit "
            "must be from 1 through 100"
        )
    return {
        "enabled": enabled,
        "contract_version": contract_version,
        "dryrun_failure_sample_limit": sample_limit,
        "allow_inline_reorder": allow_inline_reorder,
    }


class ExtractorWorker:
    def __init__(
        self, db: DBManager, cfg: dict, accounts: Accounts, system_prompt: str
    ):
        self.db = db
        self.cfg = cfg
        self.accounts = accounts
        self.system_prompt = system_prompt
        self.math_protection = resolve_math_protection_config(cfg)
        self.domain_limits = DomainLimitPolicy(db, cfg)
        self.postprocessor = TranslationPostprocessor(cfg, db)
        self.lock = threading.Lock()
        self.backend = (cfg.get("backend") or cfg.get("method") or "batch").lower().strip()
        # Optional per-request "context" field naming the document's domain
        # and subfield so the model can choose fitting terminology (see
        # build_domain_context). Off by default; in-flight batch files are
        # never affected because the field is added per request line.
        self.include_domain_context = bool(cfg.get("include_domain_context", False))
        self.codex_config = None
        self.codex_translator = None
        self.normal_config = None
        if self.backend == "codex":
            from codex_translator import CodexConfig, CodexTranslator
            self.codex_config = CodexConfig.from_dict(cfg.get("codex") or {})
            self.codex_translator = CodexTranslator(
                config=self.codex_config,
                system_prompt=self.system_prompt,
                math_protection=self.math_protection["enabled"],
                contract_version=self.math_protection["contract_version"],
                fail_key=self.cfg.get("fail_key", "__TRANSLATION_FAILED__"),
            )
        elif self.backend == "normal":
            self.normal_config = NormalConfig.from_dict(cfg.get("normal") or {})

    def run_submission_cycle(self, today):
        """Pulls pending chunks and submits them through the configured backend."""
        if self.backend == "codex":
            return self._run_synchronous_cycle(self._run_codex_cycle, "Codex", today)
        if self.backend == "normal":
            return self._run_synchronous_cycle(self._run_normal_cycle, "Normal", today)
        logger.debug(f"Starting submission cycle for {today}")

        # Check active batches limit before doing anything else.
        with self.db.get_session() as session:
            active_count = (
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

            max_concurrent = self.cfg.get("max_concurrent_batches", 50)
            logger.debug(f"Active batches: {active_count}/{max_concurrent}")
            if active_count >= max_concurrent:
                logger.info(
                    f"Max concurrent batches reached ({active_count}/{max_concurrent}). Yielding."
                )
                return 0

        # 1. Atomically lock pending chunks
        blocked_domains = self.domain_limits.blocked_domains()
        if blocked_domains:
            logger.info(
                "Submission skipping capped domains: %s", sorted(blocked_domains)
            )
        reused_count = self._apply_completed_reuses(
            limit=self.cfg["chunks_per_batch_file"],
            excluded_domains=blocked_domains,
        )
        limit = self.cfg["chunks_per_batch_file"]
        chunks_dir = self.cfg.get("chunks_dir", "translate_chunks")

        # Locked rows are dropped again before the upload when their source text
        # is missing, when a completed identical source is found, or when they
        # duplicate a canonical request already in this file. A single lock of
        # `limit` rows therefore produced a short request file. Keep locking
        # until the file is full or the database has nothing left to offer.
        chunks = []
        text_cache = {}
        source_by_chunk_id = {}
        completed_by_hash = {}
        cached_records = []
        cached_ids = []
        waiting_chunks = []
        missing_text_chunks = []
        canonical_hashes = set()
        locked_ids = set()
        while len(chunks) < limit:
            round_chunks = [
                chunk
                for chunk in self.db.lock_pending_chunks(
                    limit=limit - len(chunks),
                    excluded_domains=blocked_domains,
                )
                if chunk.id not in locked_ids
            ]
            if not round_chunks:
                break
            locked_ids.update(chunk.id for chunk in round_chunks)
            logger.info(f"Locked {len(round_chunks)} chunks for submission.")

            # Load each document's chunk-text cache ONCE (not once per chunk).
            for doc_id in {c.document_id for c in round_chunks}:
                if doc_id not in text_cache:
                    text_cache[doc_id] = load_chunk_texts(
                        cache_path(chunks_dir, doc_id)
                    )

            # Resolve source text once so we can use a completed identical
            # source immediately and submit only one canonical request per hash.
            for chunk in round_chunks:
                chunk_list = text_cache.get(chunk.document_id, {}).get(
                    chunk.corpus_id
                )
                if chunk_list and 0 <= chunk.chunk_idx < len(chunk_list):
                    source_by_chunk_id[chunk.id] = chunk_list[chunk.chunk_idx]

            round_hashes = {
                en_dedup_hash(source_by_chunk_id[chunk.id])
                for chunk in round_chunks
                if source_by_chunk_id.get(chunk.id)
            } - set(completed_by_hash)
            if round_hashes:
                with self.db.get_session() as session:
                    for source_hash, fa_text in session.query(
                        Chunk.source_hash, Chunk.fa_text
                    ).filter(
                        Chunk.status == ChunkStatus.DONE,
                        Chunk.source_hash.in_(round_hashes),
                        Chunk.fa_text.is_not(None),
                        Chunk.fa_text != self.cfg["fail_key"],
                    ):
                        completed_by_hash.setdefault(source_hash, fa_text)

            for chunk in round_chunks:
                en_text = source_by_chunk_id.get(chunk.id)
                if not en_text:
                    logger.warning(
                        f"Missing EN text for {chunk.corpus_id}:{chunk.chunk_idx}. "
                        f"Marking failed."
                    )
                    missing_text_chunks.append(chunk)
                    continue
                source_hash = en_dedup_hash(en_text)
                cached_translation = completed_by_hash.get(source_hash)
                if cached_translation:
                    validation = validate_restored_candidate(
                        en_text, cached_translation
                    )
                    if validation.accepted:
                        cached_ids.append(chunk.id)
                        cached_records.append(
                            {
                                "id": f"{chunk.document_id}:{chunk.chunk_idx}",
                                "en": en_text,
                                "fa": cached_translation,
                                "domain": chunk.domain,
                            }
                        )
                        logger.info(
                            "%s",
                            format_record(
                                EventKey.TRANSLATION_REUSE_ACCEPTED,
                                OutcomeLabel.ACCEPTED,
                                chunk_id=chunk.id,
                            ),
                        )
                        continue
                    logger.warning(
                        "%s",
                        format_record(
                            EventKey.TRANSLATION_REUSE_REJECTED,
                            OutcomeLabel.REJECTED,
                            chunk_id=chunk.id,
                            reason="reuse_raw_math_mismatch",
                        ),
                    )
                if source_hash in canonical_hashes:
                    waiting_chunks.append(chunk)
                else:
                    canonical_hashes.add(source_hash)
                    chunks.append(chunk)

        waiting_ids = [chunk.id for chunk in waiting_chunks]

        if cached_ids:
            with self.db.get_session() as session:
                for chunk in session.query(Chunk).filter(Chunk.id.in_(cached_ids)):
                    chunk.status = ChunkStatus.DONE
                    chunk.fa_text = completed_by_hash[en_dedup_hash(source_by_chunk_id[chunk.id])]
                    chunk.source_hash = en_dedup_hash(source_by_chunk_id[chunk.id])
                session.commit()
            self.postprocessor.process(cached_records)

        if not chunks:
            # Nothing to upload, but locked leftovers must not stay SUBMITTING.
            self._release_deferred_chunks(waiting_chunks, missing_text_chunks)
            return reused_count + len(cached_records)

        if len(chunks) < limit:
            logger.info(
                "Submitting %d requests (below the %d slot target: "
                "no more eligible chunks)",
                len(chunks),
                limit,
            )

        batch_filename = f"db_batch_{datetime.now().strftime('%Y%m%d%H%M%S')}.jsonl"
        batch_path = os.path.join(self.cfg["batches_dir"], batch_filename)
        logger.debug(f"Building batch file: {batch_path}")

        valid_chunks = []
        prepared_request_ids = []
        prepared_chunk_ids = set()
        unpreparable_chunks = []
        failed_chunk_ids = [chunk.id for chunk in missing_text_chunks]
        failed_count = len(failed_chunk_ids)
        env = None
        batch_job = None
        build_complete = False
        submission_linked = False
        protection_counts = {"protected": 0, "plain": 0}

        try:
            with open(batch_path, "w", encoding="utf-8") as f:
                for chunk in chunks:
                    en_text = source_by_chunk_id[chunk.id]
                    domain_context = (
                        build_domain_context(chunk.domain, chunk.subfield)
                        if self.include_domain_context
                        else None
                    )

                    # One unpreparable row must not cost the other 4,999 their
                    # cycle: a per-chunk failure here (stale request envelope, a
                    # lock timeout, a row that moved under us) is local and
                    # recoverable, so skip that chunk, release it below, and keep
                    # filling the file.
                    try:
                        if self.math_protection["enabled"]:
                            prepared = prepare_protected_batch_line(
                                chunk.corpus_id,
                                chunk.chunk_idx,
                                en_text,
                                self.cfg["llm"]["model"],
                                self.system_prompt,
                                contract_version=self.math_protection[
                                    "contract_version"
                                ],
                                domain_context=domain_context,
                            )
                            request_id = self.db.prepare_translation_request(
                                chunk_id=chunk.id,
                                custom_id=prepared.line["custom_id"],
                                contract_version=self.math_protection[
                                    "contract_version"
                                ],
                                protection_mode=TranslationProtectionMode(
                                    prepared.protection_mode.value
                                ),
                                source_sha256=prepared.source_sha256,
                                masked_sha256=prepared.masked_sha256,
                                manifest_json=prepared.manifest_json,
                            )
                            line_data = prepared.line
                        else:
                            line_data = build_batch_line(
                                chunk.corpus_id,
                                chunk.chunk_idx,
                                en_text,
                                self.cfg["llm"]["model"],
                                self.system_prompt,
                                domain_context=domain_context,
                            )
                    except Exception as prepare_error:
                        logger.error(
                            "Skipping chunk %s (%s:%s), cannot prepare request: %s",
                            chunk.id,
                            chunk.corpus_id,
                            chunk.chunk_idx,
                            prepare_error,
                        )
                        unpreparable_chunks.append(chunk)
                        continue

                    if self.math_protection["enabled"]:
                        prepared_request_ids.append(request_id)
                        prepared_chunk_ids.add(chunk.id)
                        protection_counts[
                            prepared.protection_mode.value
                        ] += 1

                    if isinstance(line_data, dict):
                        line_str = json.dumps(line_data, ensure_ascii=False)
                    else:
                        line_str = line_data
                    f.write(line_str + "\n")

                    valid_chunks.append(chunk)

            if unpreparable_chunks:
                self._rollback_chunks(unpreparable_chunks)
                logger.warning(
                    "Released %d chunk(s) that could not be prepared this cycle",
                    len(unpreparable_chunks),
                )

            build_complete = True

            if not valid_chunks:
                logger.warning("No valid chunks to submit after cache resolution.")
                os.remove(batch_path)
                self._release_deferred_chunks(waiting_chunks, missing_text_chunks)
                return 0

            logger.debug(
                f"Batch file ready: {len(valid_chunks)} valid chunks, {failed_count} failed"
            )
            if self.math_protection["enabled"]:
                logger.info(
                    "translation_submission_prepared protected=%d plain=%d",
                    protection_counts["protected"],
                    protection_counts["plain"],
                )

            # 3. Submit to OpenAI
            env = self._get_available_account(today)
            if not env:
                raise Exception("All OpenAI accounts exhausted.")

            logger.info(f"Uploading batch file to OpenAI via account '{env}'...")
            client = self.accounts.clients[env]
            with open(batch_path, "rb") as f:
                input_file = with_api_retry(
                    lambda fh=f: client.files.create(file=fh, purpose="batch"),
                    "files.create payload upload",
                )
            logger.debug(f"File uploaded, input_file_id={input_file.id}")

            batch_job = with_api_retry(
                lambda: client.batches.create(
                    input_file_id=input_file.id,
                    endpoint="/v1/chat/completions",
                    completion_window="24h",
                ),
                "batches.create submission",
            )
            logger.info(
                f"Batch job created: id={batch_job.id}, status={batch_job.status}"
            )

            # 4. Commit successful submission to DB
            if self.math_protection["enabled"]:
                self.db.link_translation_requests(
                    prepared_request_ids,
                    api_batch_id=batch_job.id,
                    env_key=env,
                    status=BatchStatus(batch_job.status),
                    input_file_id=input_file.id,
                )
                # Requests and chunks are SUBMITTED from here on: the rollback
                # path must not touch them, only report the bookkeeping gap.
                submission_linked = True
                with self.db.get_session() as session:
                    if waiting_ids:
                        session.query(Chunk).filter(
                            Chunk.id.in_(waiting_ids)
                        ).update(
                            {Chunk.status: ChunkStatus.PENDING},
                            synchronize_session=False,
                        )
                    for chunk in valid_chunks:
                        session.query(Chunk).filter(
                            Chunk.id == chunk.id
                        ).update(
                            {
                                Chunk.source_hash: en_dedup_hash(
                                    source_by_chunk_id[chunk.id]
                                )
                            },
                            synchronize_session=False,
                        )
                    for chunk_id in waiting_ids:
                        session.query(Chunk).filter(
                            Chunk.id == chunk_id
                        ).update(
                            {
                                Chunk.source_hash: en_dedup_hash(
                                    source_by_chunk_id[chunk_id]
                                )
                            },
                            synchronize_session=False,
                        )
                    if failed_chunk_ids:
                        session.query(Chunk).filter(
                            Chunk.id.in_(failed_chunk_ids)
                        ).update(
                            {
                                Chunk.status: ChunkStatus.FAILED,
                                Chunk.fa_text: self.cfg["fail_key"],
                            },
                            synchronize_session=False,
                        )
                    session.commit()
            else:
                with self.db.get_session() as session:
                    new_batch = APIBatch(
                        api_batch_id=batch_job.id,
                        env_key=env,
                        status=BatchStatus(batch_job.status),
                        input_file_id=input_file.id,
                    )
                    session.add(new_batch)
                    session.flush()

                    chunk_ids = [c.id for c in valid_chunks]
                    session.query(Chunk).filter(
                        Chunk.id.in_(chunk_ids)
                    ).update(
                        {
                            Chunk.status: ChunkStatus.SUBMITTED,
                            Chunk.batch_id: new_batch.id,
                        },
                        synchronize_session=False,
                    )
                    if waiting_ids:
                        session.query(Chunk).filter(
                            Chunk.id.in_(waiting_ids)
                        ).update(
                            {Chunk.status: ChunkStatus.PENDING},
                            synchronize_session=False,
                        )
                    for chunk in valid_chunks:
                        session.query(Chunk).filter(
                            Chunk.id == chunk.id
                        ).update(
                            {
                                Chunk.source_hash: en_dedup_hash(
                                    source_by_chunk_id[chunk.id]
                                )
                            },
                            synchronize_session=False,
                        )
                    for chunk_id in waiting_ids:
                        session.query(Chunk).filter(
                            Chunk.id == chunk_id
                        ).update(
                            {
                                Chunk.source_hash: en_dedup_hash(
                                    source_by_chunk_id[chunk_id]
                                )
                            },
                            synchronize_session=False,
                        )

                    if failed_chunk_ids:
                        session.query(Chunk).filter(
                            Chunk.id.in_(failed_chunk_ids)
                        ).update(
                            {
                                Chunk.status: ChunkStatus.FAILED,
                                Chunk.fa_text: self.cfg["fail_key"],
                            },
                            synchronize_session=False,
                        )

                    session.commit()
                submission_linked = True

            logger.info(f"Successfully submitted batch {batch_job.id} via {env}")
            return len(valid_chunks)

        except Exception as e:
            # Account-exhausting errors (429 rate limit, batch queue/token
            # limit, billing hard limit) burn the whole key for the day, not
            # just this request: mark it exhausted so the next cycle rotates to
            # the next key instead of hammering this one, and so the daemon's
            # all_exhausted midnight sleep can trigger once every key is out.
            if (
                env
                and isinstance(e, (openai.RateLimitError, openai.BadRequestError))
                and is_daily_limit_error(e)
            ):
                self.accounts.pool.mark_exhausted(env, today)
                logger.error(
                    f"Account '{env}' exhausted for {today} "
                    f"(rate/queue/billing limit): {e}"
                )
            # Report what actually gets undone, not how far the write loop got:
            # `valid_chunks` only counts lines already written, so a failure while
            # building request N of a 5,000-row file logged "rolling back N" while
            # the rollback really covered every locked row.
            stage = (
                f"while building request {len(valid_chunks) + 1}/{len(chunks)}"
                if not build_complete
                else f"during submission of {len(valid_chunks)} request(s)"
            )
            if submission_linked:
                # Provider batch and DB linkage both landed; only the trailing
                # source_hash / deferred bookkeeping is missing. Nothing may be
                # released here or the syncer would lose its in-flight rows.
                logger.error(
                    "Submission of batch %s succeeded but post-commit "
                    "bookkeeping failed for %d chunk(s); source_hash reuse data "
                    "may be incomplete: %s",
                    batch_job.id,
                    len(valid_chunks),
                    e,
                )
            else:
                logger.error(
                    "Submission failed %s, releasing %d locked chunk(s) to PENDING "
                    "(%d prepared request(s) abandoned, %d duplicate deferred) and "
                    "failing %d chunk(s) without source text: %s",
                    stage,
                    len(chunks) + len(waiting_chunks),
                    len(prepared_request_ids),
                    len(waiting_chunks),
                    len(missing_text_chunks),
                    e,
                )
                if batch_job is not None:
                    # The provider accepted a batch we never recorded. Without an
                    # api_batches row the syncer will never poll it, so its results
                    # are lost and the chunks must go back to PENDING for a fresh
                    # submission. Log the identifiers so the spend is traceable.
                    logger.critical(
                        "Orphaned provider batch %s (input_file=%s, account=%s): "
                        "created upstream but not recorded locally, its results "
                        "will be ignored and the chunks resubmitted",
                        batch_job.id,
                        getattr(input_file, "id", None),
                        env,
                    )
                if self.math_protection["enabled"]:
                    # Abandoning is best-effort: it enforces its own preconditions
                    # and must never mask the submission error or skip the release
                    # of the chunks that were never prepared.
                    if prepared_request_ids:
                        try:
                            self.db.abandon_translation_requests(
                                prepared_request_ids
                            )
                        except Exception as abandon_error:
                            logger.error(
                                "Could not abandon %d prepared request(s); "
                                "startup recovery will release them: %s",
                                len(prepared_request_ids),
                                abandon_error,
                            )
                    self._rollback_chunks(
                        [
                            chunk
                            for chunk in chunks
                            if chunk.id not in prepared_chunk_ids
                        ]
                    )
                else:
                    self._rollback_chunks(valid_chunks)
            # Refill rounds lock more rows than the request file carries: the
            # deferred ones must never be left in SUBMITTING.
            self._release_deferred_chunks(waiting_chunks, missing_text_chunks)
            if batch_job is None and os.path.exists(batch_path):
                os.remove(batch_path)
                logger.debug(f"Cleaned up batch file: {batch_path}")
            return 0

    def _collect_translation_chunks(self, *, limit, excluded_domains, label):
        """Lock candidates and resolve completed-cache/reuse state.

        Shared by the per-chunk backends (Codex CLI and normal chat
        completions), which both translate one canonical chunk per hash and
        fan the accepted translation out to waiting duplicates.
        """
        reused_count = self._apply_completed_reuses(
            limit=limit,
            excluded_domains=excluded_domains,
        )

        chunks_dir = self.cfg.get("chunks_dir", "translate_chunks")
        chunks = []
        text_cache = {}
        source_by_chunk_id = {}
        completed_by_hash = {}
        cached_records = []
        cached_ids = []
        waiting_chunks = []
        missing_text_chunks = []
        canonical_hashes = set()
        locked_ids = set()

        while len(chunks) < limit:
            round_chunks = [
                chunk
                for chunk in self.db.lock_pending_chunks(
                    limit=limit - len(chunks),
                    excluded_domains=excluded_domains,
                )
                if chunk.id not in locked_ids
            ]
            if not round_chunks:
                break
            locked_ids.update(chunk.id for chunk in round_chunks)
            logger.info(f"Locked {len(round_chunks)} chunks for {label} translation.")

            for doc_id in {c.document_id for c in round_chunks}:
                if doc_id not in text_cache:
                    text_cache[doc_id] = load_chunk_texts(
                        cache_path(chunks_dir, doc_id)
                    )

            for chunk in round_chunks:
                chunk_list = text_cache.get(chunk.document_id, {}).get(
                    chunk.corpus_id
                )
                if chunk_list and 0 <= chunk.chunk_idx < len(chunk_list):
                    source_by_chunk_id[chunk.id] = chunk_list[chunk.chunk_idx]

            round_hashes = {
                en_dedup_hash(source_by_chunk_id[chunk.id])
                for chunk in round_chunks
                if source_by_chunk_id.get(chunk.id)
            } - set(completed_by_hash)
            if round_hashes:
                with self.db.get_session() as session:
                    for source_hash, fa_text in session.query(
                        Chunk.source_hash, Chunk.fa_text
                    ).filter(
                        Chunk.status == ChunkStatus.DONE,
                        Chunk.source_hash.in_(round_hashes),
                        Chunk.fa_text.is_not(None),
                        Chunk.fa_text != self.cfg.get("fail_key", "__TRANSLATION_FAILED__"),
                    ):
                        completed_by_hash.setdefault(source_hash, fa_text)

            for chunk in round_chunks:
                en_text = source_by_chunk_id.get(chunk.id)
                if not en_text:
                    logger.warning(
                        f"Missing text for {chunk.corpus_id}:{chunk.chunk_idx}. Marking failed."
                    )
                    missing_text_chunks.append(chunk)
                    continue
                source_hash = en_dedup_hash(en_text)
                cached_translation = completed_by_hash.get(source_hash)
                if cached_translation:
                    validation = validate_restored_candidate(
                        en_text, cached_translation
                    )
                    if validation.accepted:
                        cached_ids.append(chunk.id)
                        cached_records.append(
                            {
                                "id": f"{chunk.document_id}:{chunk.chunk_idx}",
                                "en": en_text,
                                "fa": cached_translation,
                                "domain": chunk.domain,
                            }
                        )
                        logger.info(
                            "%s",
                            format_record(
                                EventKey.TRANSLATION_REUSE_ACCEPTED,
                                OutcomeLabel.ACCEPTED,
                                chunk_id=chunk.id,
                            ),
                        )
                        continue
                    logger.warning(
                        "%s",
                        format_record(
                            EventKey.TRANSLATION_REUSE_REJECTED,
                            OutcomeLabel.REJECTED,
                            chunk_id=chunk.id,
                            reason="reuse_raw_math_mismatch",
                        ),
                    )
                if source_hash in canonical_hashes:
                    waiting_chunks.append(chunk)
                else:
                    canonical_hashes.add(source_hash)
                    chunks.append(chunk)

        if cached_ids:
            with self.db.get_session() as session:
                for chunk in session.query(Chunk).filter(Chunk.id.in_(cached_ids)):
                    chunk.status = ChunkStatus.DONE
                    chunk.fa_text = completed_by_hash[en_dedup_hash(source_by_chunk_id[chunk.id])]
                    chunk.source_hash = en_dedup_hash(source_by_chunk_id[chunk.id])
                session.commit()
            self.postprocessor.process(cached_records)

        return {
            "chunks": chunks,
            "source_by_chunk_id": source_by_chunk_id,
            "waiting_chunks": waiting_chunks,
            "missing_text_chunks": missing_text_chunks,
            "completed_count": reused_count + len(cached_records),
        }

    def _build_waiting_index(self, source_by_chunk_id, waiting_chunks):
        """Map source hash -> waiting duplicates that this cycle could satisfy."""
        waiting_by_hash = {}
        for w in waiting_chunks:
            h = en_dedup_hash(source_by_chunk_id[w.id])
            waiting_by_hash.setdefault(h, []).append(w)
        return waiting_by_hash

    def _commit_chunk_results(
        self,
        *,
        chunks,
        source_by_chunk_id,
        waiting_by_hash,
        results_by_id,
        label,
        export_records=None,
    ):
        """Commit these chunks' outcomes, and their waiting duplicates, at once.

        Split out of ``_apply_translation_results`` so the ``normal`` backend can
        commit each request as it completes. Before this the whole batch waited
        for the slowest request: on 2026-12-22 (``fr_papers_pipeline``) a cycle
        had 16 of 500 chunks in the DB after an hour while 15 workers sat idle,
        because the only write happened after ``translate_many`` returned.

        Duplicates already satisfied by an earlier flush are skipped, so
        committing one result at a time is equivalent to committing the batch
        and a replayed cycle emits no row twice.
        """
        if export_records is None:
            export_records = []
        if not chunks:
            return export_records

        max_retries = self.cfg.get("max_chunk_retries", 3)
        fail_key = self.cfg.get("fail_key", "__TRANSLATION_FAILED__")

        # Only the duplicates whose hash one of *these* chunks can satisfy, so a
        # per-result call does not scan every waiting chunk in the cycle.
        wanted_wait_ids = set()
        for chunk in chunks:
            en_text = source_by_chunk_id.get(chunk.id)
            if not en_text:
                continue
            for wait_chunk in waiting_by_hash.get(en_dedup_hash(en_text), []):
                wanted_wait_ids.add(wait_chunk.id)

        with self.db.get_session() as session:
            all_target_ids = [c.id for c in chunks] + sorted(wanted_wait_ids)
            db_chunks = {
                c.id: c
                for c in session.query(Chunk).filter(Chunk.id.in_(all_target_ids)).all()
            }

            for chunk in chunks:
                db_chunk = db_chunks.get(chunk.id)
                if not db_chunk:
                    continue
                en_text = source_by_chunk_id[chunk.id]
                source_hash = en_dedup_hash(en_text)
                res = results_by_id.get(chunk.id)

                if res and res.success and res.fa_text:
                    db_chunk.status = ChunkStatus.DONE
                    db_chunk.fa_text = res.fa_text
                    db_chunk.source_hash = source_hash
                    export_records.append({
                        "id": f"{chunk.document_id}:{chunk.chunk_idx}",
                        "en": en_text,
                        "fa": res.fa_text,
                        "domain": chunk.domain,
                    })

                    # Satisfy waiting duplicates in the same cycle
                    for wait_chunk in waiting_by_hash.get(source_hash, []):
                        db_wait = db_chunks.get(wait_chunk.id)
                        if not db_wait:
                            continue
                        if db_wait.status == ChunkStatus.DONE and db_wait.fa_text:
                            # An earlier flush in this cycle already satisfied it.
                            continue
                        wait_en = source_by_chunk_id.get(wait_chunk.id)
                        wait_val = (
                            validate_restored_candidate(wait_en, res.fa_text)
                            if wait_en
                            else None
                        )
                        if wait_val and wait_val.accepted:
                            db_wait.status = ChunkStatus.DONE
                            db_wait.fa_text = res.fa_text
                            db_wait.source_hash = source_hash
                            export_records.append({
                                "id": f"{wait_chunk.document_id}:{wait_chunk.chunk_idx}",
                                "en": wait_en,
                                "fa": res.fa_text,
                                "domain": wait_chunk.domain,
                            })
                            logger.info(
                                "%s",
                                format_record(
                                    EventKey.TRANSLATION_REUSE_ACCEPTED,
                                    OutcomeLabel.ACCEPTED,
                                    chunk_id=wait_chunk.id,
                                ),
                            )
                        else:
                            db_wait.status = ChunkStatus.PENDING
                            logger.warning(
                                "%s",
                                format_record(
                                    EventKey.TRANSLATION_REUSE_REJECTED,
                                    OutcomeLabel.REJECTED,
                                    chunk_id=wait_chunk.id,
                                    reason="reuse_raw_math_mismatch",
                                ),
                            )
                else:
                    db_chunk.attempts += 1
                    err_reason = res.error_reason if res else "translation_missing"
                    if db_chunk.attempts > max_retries:
                        db_chunk.status = ChunkStatus.FAILED
                        db_chunk.fa_text = fail_key
                        disposition = "terminal_failed"
                    else:
                        db_chunk.status = ChunkStatus.PENDING
                        disposition = "retry_pending"

                    logger.warning(
                        "%s translation rejected/failed for chunk %s "
                        "(attempt=%d, reason=%s, disposition=%s)",
                        label,
                        chunk.id,
                        db_chunk.attempts,
                        err_reason,
                        disposition,
                    )
                    for wait_chunk in waiting_by_hash.get(source_hash, []):
                        db_wait = db_chunks.get(wait_chunk.id)
                        if not db_wait:
                            continue
                        if db_wait.status == ChunkStatus.DONE and db_wait.fa_text:
                            # Do not undo a duplicate an earlier flush satisfied.
                            continue
                        db_wait.status = ChunkStatus.PENDING

            session.commit()

        return export_records

    def _publish_translations(self, export_records, missing_text_chunks, label):
        """Append committed rows to the served dataset, then release deferrals.

        One call per cycle, whatever the number of commits behind it: the
        postprocess step rewrites the served CSVs, so it stays at the cycle
        boundary even when the DB writes happen per result.
        """
        if export_records:
            try:
                self.postprocessor.process(export_records)
            except Exception:
                logger.exception(
                    "Postprocess failed after saving %s translations; "
                    "translations remain in DB",
                    label,
                )

        self._release_deferred_chunks([], missing_text_chunks)

    def _apply_translation_results(
        self,
        *,
        chunks,
        source_by_chunk_id,
        waiting_chunks,
        missing_text_chunks,
        results_by_id,
        label,
    ):
        """Commit per-chunk results and fan accepted text out to duplicates."""
        export_records = self._commit_chunk_results(
            chunks=chunks,
            source_by_chunk_id=source_by_chunk_id,
            waiting_by_hash=self._build_waiting_index(
                source_by_chunk_id, waiting_chunks
            ),
            results_by_id=results_by_id,
            label=label,
        )
        self._publish_translations(export_records, missing_text_chunks, label)
        return len(export_records)

    def _run_synchronous_cycle(self, cycle, label: str, today):
        """Run a translate-and-commit cycle, keeping the SUBMITTING invariant.

        ``SUBMITTING`` is a transient lock and ``lock_pending_chunks`` only ever
        selects ``PENDING``, so a row left behind is stranded by construction:
        never translated, never failed, and its document never reaches
        ``COMPLETED``. Startup recovery covers a killed process but not a leak
        inside a long-lived daemon.

        The per-chunk backends translate and commit inside the cycle call, so at
        its boundaries nothing of theirs is in flight and every ``SUBMITTING``
        row is abandoned by definition. Sweeping both before and after (the
        latter also on failure) means a cycle can never strand a row and the
        next cycle never starts on top of a stale lock. The batch backend keeps
        its lock across provider polls and is deliberately not wrapped here.

        Measured on zh_books_pipeline (2026-12-14): a ``normal`` cycle logged
        "finished" while 500 approved rows stayed ``SUBMITTING``, and every
        later cycle settled only its own set, so those chunks were never
        translated.
        """
        self._release_abandoned_locks(label)
        try:
            return cycle(today)
        finally:
            self._release_abandoned_locks(label)

    def _release_abandoned_locks(self, label: str) -> None:
        """Return rows left locked in SUBMITTING to PENDING."""
        with self.db.get_session() as session:
            released = (
                session.query(Chunk)
                .filter(Chunk.status == ChunkStatus.SUBMITTING)
                .update(
                    {Chunk.status: ChunkStatus.PENDING, Chunk.batch_id: None},
                    synchronize_session=False,
                )
            )
            session.commit()
        if released:
            logger.warning(
                "%s cycle: released %d chunk(s) stranded in SUBMITTING -> PENDING",
                label,
                released,
            )

    def _run_codex_cycle(self, today):
        """Pulls pending chunks, translates each chunk via OpenAI Codex CLI, and commits results."""
        logger.debug(f"Starting Codex translation cycle for {today}")

        blocked_domains = self.domain_limits.blocked_domains()
        if blocked_domains:
            logger.info(
                "Codex translation skipping capped domains: %s", sorted(blocked_domains)
            )

        collected = self._collect_translation_chunks(
            limit=self.codex_config.batch_size,
            excluded_domains=blocked_domains,
            label="Codex",
        )
        chunks = collected["chunks"]
        source_by_chunk_id = collected["source_by_chunk_id"]
        waiting_chunks = collected["waiting_chunks"]
        missing_text_chunks = collected["missing_text_chunks"]

        if not chunks:
            self._release_deferred_chunks(waiting_chunks, missing_text_chunks)
            return collected["completed_count"]

        items_to_translate = [
            (
                c.id,
                source_by_chunk_id[c.id],
                build_domain_context(c.domain, c.subfield)
                if self.include_domain_context
                else None,
            )
            for c in chunks
        ]
        logger.info(
            f"Translating {len(items_to_translate)} chunk(s) via Codex CLI "
            f"(model={self.codex_config.model}, effort={self.codex_config.reasoning_effort}, "
            f"workers={self.codex_config.workers})..."
        )

        results = self.codex_translator.translate_many(items_to_translate)
        results_by_id = {r.chunk_id: r for r in results}

        export_count = self._apply_translation_results(
            chunks=chunks,
            source_by_chunk_id=source_by_chunk_id,
            waiting_chunks=waiting_chunks,
            missing_text_chunks=missing_text_chunks,
            results_by_id=results_by_id,
            label="Codex",
        )

        completed_count = export_count + collected["completed_count"]
        logger.info(f"Codex translation cycle finished: {completed_count} chunks completed/reused.")
        return completed_count

    def _run_normal_cycle(self, today):
        """Translate locked chunks with one chat completion per batch-line body."""
        logger.debug(f"Starting normal translation cycle for {today}")

        blocked_domains = self.domain_limits.blocked_domains()
        if blocked_domains:
            logger.info(
                "Normal translation skipping capped domains: %s",
                sorted(blocked_domains),
            )

        env = self._get_available_account(today)
        if not env:
            logger.warning("No available LLM account for the normal backend")
            return 0
        client = self.accounts.clients[env]

        collected = self._collect_translation_chunks(
            limit=self.normal_config.batch_size,
            excluded_domains=blocked_domains,
            label="normal",
        )
        chunks = collected["chunks"]
        source_by_chunk_id = collected["source_by_chunk_id"]
        waiting_chunks = collected["waiting_chunks"]
        missing_text_chunks = collected["missing_text_chunks"]

        if not chunks:
            self._release_deferred_chunks(waiting_chunks, missing_text_chunks)
            return collected["completed_count"]

        requests = []
        unpreparable = []
        for chunk in chunks:
            try:
                requests.append(
                    build_normal_request(
                        chunk.id,
                        chunk.corpus_id,
                        chunk.chunk_idx,
                        source_by_chunk_id[chunk.id],
                        self.cfg["llm"]["model"],
                        self.system_prompt,
                        math_protection=self.math_protection["enabled"],
                        contract_version=self.math_protection["contract_version"],
                        allow_reorder=self.math_protection["allow_inline_reorder"],
                        domain_context=(
                            build_domain_context(chunk.domain, chunk.subfield)
                            if self.include_domain_context
                            else None
                        ),
                    )
                )
            except Exception as prepare_error:
                logger.error(
                    "Skipping chunk %s (%s:%s), cannot prepare request: %s",
                    chunk.id,
                    chunk.corpus_id,
                    chunk.chunk_idx,
                    prepare_error,
                )
                unpreparable.append(chunk)

        unpreparable_ids = {c.id for c in unpreparable}
        if unpreparable:
            failed_hashes = {
                en_dedup_hash(source_by_chunk_id[c.id])
                for c in unpreparable
                if source_by_chunk_id.get(c.id)
            }
            waiting_for_failed = [
                w
                for w in waiting_chunks
                if en_dedup_hash(source_by_chunk_id[w.id]) in failed_hashes
            ]
            waiting_chunks = [
                w for w in waiting_chunks if w not in waiting_for_failed
            ]
            self._rollback_chunks(unpreparable + waiting_for_failed)
            logger.warning(
                "Released %d chunk(s) that could not be prepared this cycle",
                len(unpreparable) + len(waiting_for_failed),
            )

        if not requests:
            self._release_deferred_chunks(waiting_chunks, missing_text_chunks)
            return collected["completed_count"]

        batches_dir = self.cfg.get("batches_dir", "translate_batches")
        os.makedirs(batches_dir, exist_ok=True)
        batch_path = os.path.join(
            batches_dir,
            f"normal_{datetime.now().strftime('%Y%m%d%H%M%S')}.jsonl",
        )
        try:
            with open(batch_path, "w", encoding="utf-8") as f:
                f.writelines(
                    json.dumps(request.line, ensure_ascii=False) + "\n"
                    for request in requests
                )
        except OSError as write_error:
            logger.warning(
                "Could not write normal request audit file %s: %s",
                batch_path,
                write_error,
            )

        logger.info(
            "Translating %d chunk(s) via normal chat completions "
            "(model=%s, workers=%d, account=%s)...",
            len(requests),
            self.cfg["llm"]["model"],
            self.normal_config.workers,
            env,
        )

        translator = NormalTranslator(
            client,
            self.normal_config,
            fail_key=self.cfg.get("fail_key", "__TRANSLATION_FAILED__"),
        )

        # Commit each request as it lands instead of when the slowest one
        # returns. `on_result` runs on this thread as futures complete, so the
        # workers keep translating while the row is written; at most `workers`
        # results are ever uncommitted. The served CSVs are still written once,
        # after the batch, in `_publish_translations`.
        committable = [c for c in chunks if c.id not in unpreparable_ids]
        chunks_by_id = {c.id: c for c in committable}
        waiting_by_hash = self._build_waiting_index(source_by_chunk_id, waiting_chunks)
        export_records = []
        committed_ids = set()

        def commit_one(result):
            chunk = chunks_by_id.get(result.chunk_id)
            if chunk is None:
                return
            try:
                self._commit_chunk_results(
                    chunks=[chunk],
                    source_by_chunk_id=source_by_chunk_id,
                    waiting_by_hash=waiting_by_hash,
                    results_by_id={result.chunk_id: result},
                    label="Normal",
                    export_records=export_records,
                )
            except Exception:
                # Leave it uncommitted: the leftover pass below retries it and
                # surfaces a real DB failure with the batch's context.
                logger.exception(
                    "Normal cycle: per-result commit failed for chunk %s; "
                    "it will be settled after the batch",
                    result.chunk_id,
                )
                return
            committed_ids.add(chunk.id)

        results = translator.translate_many(requests, on_result=commit_one)
        results_by_id = {r.chunk_id: r for r in results}

        leftover = [c for c in committable if c.id not in committed_ids]
        if leftover:
            logger.warning(
                "Normal cycle: %d chunk(s) had no per-result commit, settling "
                "them now",
                len(leftover),
            )
            self._commit_chunk_results(
                chunks=leftover,
                source_by_chunk_id=source_by_chunk_id,
                waiting_by_hash=waiting_by_hash,
                results_by_id=results_by_id,
                label="Normal",
                export_records=export_records,
            )

        if any(r.account_exhausted for r in results):
            self.accounts.pool.mark_exhausted(env, today)
            logger.error(
                "Account '%s' exhausted for %s during normal translation",
                env,
                today,
            )

        self._publish_translations(export_records, missing_text_chunks, "Normal")
        export_count = len(export_records)

        completed_count = export_count + collected["completed_count"]
        logger.info(
            f"Normal translation cycle finished: {completed_count} chunks completed/reused."
        )
        return completed_count

    def _apply_completed_reuses(self, *, limit, excluded_domains):
        """Complete approved cache hits before reserving API request slots."""
        canonical = aliased(Chunk)
        with self.db.get_session() as session:
            query = session.query(Chunk, canonical.fa_text).join(
                canonical,
                canonical.source_hash == Chunk.source_hash,
            ).filter(
                Chunk.status == ChunkStatus.PENDING,
                Chunk.approved.is_(True),
                Chunk.source_hash.is_not(None),
                canonical.id != Chunk.id,
                canonical.status == ChunkStatus.DONE,
                canonical.fa_text.is_not(None),
                canonical.fa_text != self.cfg["fail_key"],
            )
            if excluded_domains:
                query = query.filter(
                    (Chunk.domain.is_(None)) | (~Chunk.domain.in_(excluded_domains))
                )
            candidates = query.order_by(Chunk.id, canonical.id).limit(limit).all()

            cache_by_document = {}
            records = []
            resolved_ids = set()
            for chunk, canonical_fa in candidates:
                if chunk.id in resolved_ids:
                    continue
                texts = cache_by_document.get(chunk.document_id)
                if texts is None:
                    texts = load_chunk_texts(
                        cache_path(self.cfg.get("chunks_dir", "translate_chunks"), chunk.document_id)
                    )
                    cache_by_document[chunk.document_id] = texts
                source = texts.get(chunk.corpus_id, [])
                en_text = source[chunk.chunk_idx] if chunk.chunk_idx < len(source) else None
                validation = (
                    validate_restored_candidate(en_text, canonical_fa)
                    if en_text is not None
                    else None
                )
                if validation is None or not validation.accepted:
                    continue
                chunk.status = ChunkStatus.DONE
                chunk.fa_text = canonical_fa
                resolved_ids.add(chunk.id)
                records.append(
                    {"id": f"{chunk.document_id}:{chunk.chunk_idx}", "en": en_text,
                     "fa": canonical_fa, "domain": chunk.domain}
                )
            session.commit()

        if records:
            self.postprocessor.process(records)
            logger.info("Applied %d completed translation cache hit(s) before submission", len(records))
        return len(records)

    def _safely_fail_chunks_in_db(self, failed_chunk_ids):
        if not failed_chunk_ids:
            return
        with self.db.get_session() as session:
            session.query(Chunk).filter(Chunk.id.in_(failed_chunk_ids)).update(
                {Chunk.status: ChunkStatus.FAILED, Chunk.fa_text: self.cfg["fail_key"]},
                synchronize_session=False,
            )
            session.commit()

    def _release_deferred_chunks(self, waiting_chunks, missing_text_chunks):
        """Settles rows locked by a refill round that never reached the file.

        Duplicates go back to PENDING to wait for their canonical translation;
        rows without source text are terminal failures.
        """
        self._rollback_chunks(waiting_chunks)
        self._safely_fail_chunks_in_db(
            [chunk.id for chunk in missing_text_chunks]
        )

    def _rollback_chunks(self, chunks):
        """Frees chunks back to PENDING if API submission fails."""
        if not chunks:
            return

        logger.debug(f"Rolling back {len(chunks)} chunks to PENDING status")
        with self.db.get_session() as session:
            chunk_ids = [c.id for c in chunks]
            session.query(Chunk).filter(Chunk.id.in_(chunk_ids)).update(
                {Chunk.status: ChunkStatus.PENDING}, synchronize_session=False
            )
            session.commit()

    def _get_available_account(self, today):
        """Thread-safe request for the next available API account."""
        with self.lock:
            available = list(self.accounts.pool.available(today))
            disabled_keys = self.cfg.get("llm", {}).get("disabled_keys", []) or []
            valid_accounts = [env for env in available if env not in disabled_keys]

            if not valid_accounts:
                logger.warning("No available API accounts for today")

            return valid_accounts[0] if valid_accounts else None
