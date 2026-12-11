import json
import logging
import threading
import concurrent.futures
from sqlalchemy import or_
from db_manager import DBManager
from models import Chunk, ChunkStatus
from domain_limits import DomainLimitPolicy
from translate_accounts import _make_client_for_env
from translate_batch import with_api_retry
import preprocess_translations as pp
from source_gate import load_gate_chunks, source_gate_reason

logger = logging.getLogger("worker_approver")

APPROVAL_RESPONSE_FORMAT = {
    "type": "json_schema",
    "json_schema": {
        "name": "chunk_approval",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "approve": {"type": "boolean"},
            },
            "required": ["approve"],
            "additionalProperties": False,
        },
    },
}

_SOURCE_LANGUAGE_NAMES = {
    "ru": "Russian",
    "russian": "Russian",
    "en": "English",
    "english": "English",
    "zh": "Chinese",
    "zho": "Chinese",
    "cmn": "Chinese",
    "chinese": "Chinese",
    "中文": "Chinese",
    "fr": "French",
    "fra": "French",
    "french": "French",
    "français": "French",
    "francais": "French",
}


def build_approval_prompt(source_language="English", target_language="Persian"):
    src = _SOURCE_LANGUAGE_NAMES.get(
        str(source_language).strip().lower(), str(source_language)
    )
    return (
        f"You are a quality filter for academic text chunks that will be translated "
        f"from {src} to {target_language}. Evaluate the given text chunk and determine if it "
        f"is worth translating.\n\n"
        f"A chunk is NOT worth translating if:\n"
        f"- It is garbled, nonsensical, or machine-generated gibberish\n"
        f"- It contains only formatting artifacts, XML/HTML tags, or markup noise\n"
        f"- It is a raw URL, DOI, or identifier string with no surrounding prose\n"
        f"- It is purely mathematical notation or code without any explanatory text\n\n"
        f"Formula-only chunks are rejected by a deterministic gate before this "
        f"review. Do not reject a chunk merely because it contains equations when "
        f"meaningful explanatory prose remains.\n\n"
        f"A chunk IS worth translating if:\n"
        f"- It contains any meaningful {src} prose, even a single word or short phrase\n"
        f"- It has explanatory text, arguments, descriptions, or analysis\n"
        f"- It conveys knowledge that would be valuable to a {target_language}-speaking reader\n"
        f"- It is a meaningful sentence, title, or heading (even if short)\n\n"
        f"When in doubt, approve the chunk.\n\n"
        f'Respond only with a JSON object: {{"approve": true}} or {{"approve": false}}.'
    )


APPROVAL_SYSTEM_PROMPT = build_approval_prompt()


class ApproverWorker:
    def __init__(self, db: DBManager, cfg: dict, load_dotenv_fn=None):
        self.db = db
        self.cfg = cfg
        self.chunks_dir = cfg.get("chunks_dir", "translate_chunks")
        self.domain_limits = DomainLimitPolicy(db, cfg)

        approval_cfg = cfg.get("approval", {})
        self.batch_size = approval_cfg.get("batch_size", 50)
        self.workers = approval_cfg.get("workers", 4)
        math_protection_cfg = cfg.get("math_protection", {})
        self.math_protection_enabled = bool(
            math_protection_cfg.get("enabled", False)
            if isinstance(math_protection_cfg, dict)
            else False
        )

        self.source_language = cfg.get("source_language", "English")
        self.approval_system_prompt = build_approval_prompt(
            self.source_language,
            cfg.get("target_language", "Persian"),
        )
        # Deterministic source gate. Runs before the approval LLM call:
        # chunks whose English source is clearly junk (DOI/URL/reference/table/
        # affiliation/markup/etc.) are rejected without spending an LLM call OR a
        # downstream translation call. Thresholds come from the preprocess config
        # so the gate and the post-translation pass agree.
        gate_cfg = approval_cfg.get("source_gate", {})
        self.gate_enabled = gate_cfg.get("enabled", True)
        self.gate_config = {}
        gate_config_missing = False
        if self.gate_enabled:
            gate_config_path = gate_cfg.get("config", "preprocess_translations.yaml")
            try:
                self.gate_config = pp.load_config(gate_config_path)
                if self.source_language:
                    self.gate_config["source_language"] = self.source_language
            except FileNotFoundError:
                logger.warning(
                    f"Source-gate config '{gate_config_path}' not found; "
                    f"gate disabled"
                )
                self.gate_enabled = False
                gate_config_missing = True
        # Max chunks to evaluate before yielding back to the main loop (so
        # polling/submission still get a turn).
        self.max_per_cycle = approval_cfg.get("max_per_cycle", 5000)

        # LLM approval is optional and independent from the deterministic source
        # gate. Accept the old `llm: llm_b` spelling as well as the mapping form.
        llm_setting = approval_cfg.get("llm", {"enabled": False})
        if isinstance(llm_setting, dict):
            self.llm_enabled = llm_setting.get("enabled", True)
            llm_section_name = llm_setting.get("config", "llm_a")
        else:
            self.llm_enabled = approval_cfg.get("llm_enabled", True)
            llm_section_name = llm_setting

        if gate_config_missing and not self.llm_enabled:
            raise ValueError(
                "Source-gate config is missing while LLM approval is disabled; "
                "refusing to run with neither approval mechanism"
            )

        self.client = None
        self.model = None
        if self.llm_enabled:
            if load_dotenv_fn:
                load_dotenv_fn()
            import yaml

            with open("config.yaml", "r", encoding="utf-8") as f:
                full_cfg = yaml.safe_load(f)
            llm_cfg = full_cfg.get(llm_section_name, {})
            if not llm_cfg:
                raise ValueError(
                    f"LLM section '{llm_section_name}' not found in config.yaml"
                )

            env = llm_cfg.get("api_key_env", "OPENAI_API_KEY")
            self.client = _make_client_for_env(llm_cfg, env)
            self.model = llm_cfg.get("model", "gpt-4o-mini")
        logger.info(
            f"Approver initialized: source_gate={self.gate_enabled}, "
            f"llm={self.llm_enabled}"
            f"{f' ({llm_section_name}, {self.model})' if self.llm_enabled else ''}, "
            f"batch_size={self.batch_size}, workers={self.workers}"
        )

    def run_forever(self, stop_event: threading.Event, idle_sleep: float = 5.0):
        """Continuously approve chunks in a background thread."""
        logger.info("Approver thread started")
        while not stop_event.is_set():
            try:
                did = self.approve_pending_chunks(stop_event)
            except Exception as e:
                logger.error(f"Approver cycle crashed, continuing: {e}")
                did = 0
            if not did:
                stop_event.wait(idle_sleep)
        logger.info("Approver thread stopped")

    def approve_pending_chunks(self, stop_event=None):
        """Drains unevaluated chunks: gate/LLM, sets approved=True/False.

        Loops over batches of `batch_size` until either the queue is empty or
        `max_per_cycle` chunks have been evaluated, then yields to the main loop.
        Chunks that error (LLM unreachable / bad response) stay approved=NULL and
        are excluded for the rest of *this* cycle so they can't block the queue
        head; they get retried on the next cycle.
        """
        total_approved = 0
        total_rejected = 0
        total_gated = 0
        total_errors = 0
        errored_ids = set()
        processed = 0
        logged_blocked_domains = None

        while processed < self.max_per_cycle:
            blocked_domains = self.domain_limits.blocked_domains()
            if blocked_domains and blocked_domains != logged_blocked_domains:
                logger.info(
                    "Approval skipping capped domains: %s", sorted(blocked_domains)
                )
                logged_blocked_domains = blocked_domains
            with self.db.get_session() as session:
                q = session.query(
                    Chunk.id, Chunk.document_id, Chunk.chunk_idx
                ).filter(
                    Chunk.status == ChunkStatus.PENDING, Chunk.approved.is_(None)
                )
                if blocked_domains:
                    q = q.filter(
                        or_(
                            Chunk.domain.is_(None),
                            ~Chunk.domain.in_(blocked_domains),
                        )
                    )
                if errored_ids:
                    q = q.filter(~Chunk.id.in_(errored_ids))
                rows = q.order_by(Chunk.id).limit(self.batch_size).all()

            if not rows:
                break

            # Load each document's text cache ONCE for all its chunks.
            doc_ids = {r.document_id for r in rows}
            gate_cfg = self.gate_config if self.gate_enabled else None
            text_cache = {
                doc_id: load_gate_chunks(self.chunks_dir, doc_id, gate_cfg)
                for doc_id in doc_ids
            }

            results = {}  # chunk_id -> bool
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=self.workers
            ) as pool:
                futures = {
                    pool.submit(
                        self._evaluate_chunk, r, *text_cache[r.document_id]
                    ): r
                    for r in rows
                }
                for future in concurrent.futures.as_completed(futures):
                    r = futures[future]
                    try:
                        res, gated = future.result()
                    except Exception as e:
                        res, gated = None, False
                        logger.error(
                            f"Thread failed for {r.document_id}:{r.chunk_idx}: {e}"
                        )
                    if res is None:
                        errored_ids.add(r.id)
                        total_errors += 1
                    else:
                        results[r.id] = res
                        if res:
                            total_approved += 1
                        else:
                            total_rejected += 1
                            if gated:
                                total_gated += 1

            self._bulk_update_approvals(results)
            processed += len(rows)

            logger.info(
                f"Approval progress: {processed} evaluated "
                f"({total_approved} approved, {total_rejected} rejected "
                f"[{total_gated} by source-gate, no LLM], "
                f"{total_errors} errors)"
            )

            if stop_event is not None and stop_event.is_set():
                break

            # Only errored (still-NULL) rows remain -> nothing more to make
            # progress on this cycle, stop instead of spinning.
            if not results and len(rows) < self.batch_size:
                break

        if processed:
            logger.info(
                f"Approval cycle done: {total_approved} approved, "
                f"{total_rejected} rejected ({total_gated} by source-gate, "
                f"{total_gated} LLM calls saved), {total_errors} errors "
                f"({processed} evaluated)"
            )
        else:
            logger.debug("No unevaluated chunks found")
        return total_approved + total_rejected

    def _evaluate_chunk(self, row, chunks, section_rejections=None):
        """Evaluates a single chunk. Returns (approved, gated).

        `approved` is True/False, or None on LLM error. `gated` is True when the
        deterministic source gate made the decision (no LLM call was spent).

        `row` is a lightweight (id, document_id, chunk_idx) tuple. The chunk
        texts and section verdicts are preloaded for its document.
        The DB write is deferred to a bulk update by the caller.
        """
        en_text = None
        if 0 <= row.chunk_idx < len(chunks):
            en_text = chunks[row.chunk_idx]

        if not en_text:
            logger.warning(
                f"Missing chunk text for {row.document_id}:{row.chunk_idx}, rejecting"
            )
            return False, False

        # Deterministic source gate first: reject obvious junk without an LLM
        # call (and without a wasted downstream translation).
        if self.gate_enabled:
            reason = source_gate_reason(
                en_text,
                self.gate_config,
                math_protection_enabled=self.math_protection_enabled,
                section_reason=(section_rejections or {}).get(row.chunk_idx),
            )
            if reason:
                logger.debug(
                    f"Source-gate rejected {row.document_id}:{row.chunk_idx} ({reason})"
                )
                return False, True

        # With both approval mechanisms disabled, valid source text proceeds
        # directly to translation. Missing source text was handled above.
        if not self.llm_enabled:
            return True, False

        try:
            result = with_api_retry(
                lambda: self.client.chat.completions.create(
                    model=self.model,
                    temperature=0,
                    response_format=APPROVAL_RESPONSE_FORMAT,
                    messages=[
                        {"role": "system", "content": self.approval_system_prompt},
                        {"role": "user", "content": en_text},
                    ],
                ),
                f"approve {row.document_id}:{row.chunk_idx}",
            )

            content = result.choices[0].message.content
            data = json.loads(content)
            return bool(data.get("approve", False)), False

        except Exception as e:
            logger.error(
                f"LLM approval failed for {row.document_id}:{row.chunk_idx}: {e}"
            )
            return None, False

    def _bulk_update_approvals(self, results):
        """Writes all approval decisions for one batch in a single transaction."""
        if not results:
            return
        approved_ids = [cid for cid, v in results.items() if v]
        rejected_ids = [cid for cid, v in results.items() if not v]
        with self.db.get_session() as session:
            if approved_ids:
                session.query(Chunk).filter(Chunk.id.in_(approved_ids)).update(
                    {Chunk.approved: True}, synchronize_session=False
                )
            if rejected_ids:
                session.query(Chunk).filter(Chunk.id.in_(rejected_ids)).update(
                    {Chunk.approved: False}, synchronize_session=False
                )
            session.commit()
