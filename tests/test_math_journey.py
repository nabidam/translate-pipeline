import copy
import json
import os
import sys
from datetime import date

import openai
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fakes import (
    FakeOpenAIMessageBatch,
    FakeWireContractError,
    assert_message_batch_line,
    jsonl_file,
    make_provider_error,
)
from db_manager import DBManager
from math_protection import mask
from models import (
    APIBatch,
    Base,
    BatchStatus,
    Chunk,
    ChunkStatus,
    Document,
    TranslationProtectionMode,
    TranslationRequest,
    TranslationRequestStatus,
)
from translate_accounts import Accounts
from translate_batch import (
    RESPONSE_FORMAT,
    build_batch_line,
    build_protected_batch_line,
    build_system_prompt,
    parse_output_line,
)
from worker_extractor import ExtractorWorker, resolve_math_protection_config
from worker_syncer import SyncerWorker


def _protected_line(corpus_id: str = "42", chunk_idx: int = 7) -> dict:
    return build_protected_batch_line(
        corpus_id,
        chunk_idx,
        r"The result is \(x = 1\).",
        "gpt-4o-mini",
        "preserve every placeholder exactly",
    )


def _recorded_protected_line() -> dict:
    return {
        "custom_id": "43:8",
        "method": "POST",
        "url": "/v1/chat/completions",
        "body": {
            "model": "gpt-4o-mini",
            "temperature": 0,
            "response_format": copy.deepcopy(RESPONSE_FORMAT),
            "messages": [
                {
                    "role": "system",
                    "content": "preserve every placeholder exactly",
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "target": (
                                "The value is "
                                "__QP_MATH_0123456789abcdef_0000__."
                            ),
                            "math_contract_version": 1,
                        },
                        separators=(",", ":"),
                    ),
                },
            ],
        },
    }


def _submission_journey(tmp_path, raw_source, math_protection):
    engine = create_engine(f"sqlite:///{tmp_path / 'journey.db'}")
    Base.metadata.create_all(engine)
    db = DBManager.__new__(DBManager)
    db.engine = engine
    db.SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)
    with db.get_session() as session:
        document = Document(
            rel_path="physics/journey.pdf",
            sha256="a" * 64,
            domain="Physics",
        )
        session.add(document)
        session.flush()
        chunk = Chunk(
            document_id=document.id,
            chunk_idx=0,
            domain="Physics",
            approved=True,
            status=ChunkStatus.PENDING,
            attempts=0,
        )
        session.add(chunk)
        session.commit()
        document_id = document.id
        chunk_id = chunk.id

    chunks_dir = tmp_path / "chunks"
    batches_dir = tmp_path / "batches"
    chunks_dir.mkdir()
    batches_dir.mkdir()
    (chunks_dir / f"doc_{document_id}.chunks.jsonl").write_text(
        json.dumps(
            {"corpus_id": str(document_id), "chunks": [raw_source]},
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    cfg = {
        "chunks_per_batch_file": 10,
        "batches_dir": str(batches_dir),
        "chunks_dir": str(chunks_dir),
        "llm": {"model": "gpt-4o-mini"},
        "fail_key": "__TRANSLATION_FAILED__",
        "postprocess": {"enabled": False},
    }
    if math_protection is not None:
        cfg["math_protection"] = math_protection
    fake = FakeOpenAIMessageBatch()
    worker = ExtractorWorker(
        db,
        cfg,
        Accounts.single(fake, env="TEST_KEY"),
        "preserve every placeholder exactly",
    )
    return worker, db, fake, chunk_id


@pytest.mark.parametrize(
    "line_factory",
    [_protected_line, _recorded_protected_line],
    ids=["real_adapter", "recorded_fixture"],
)
def test_shared_request_contract_accepts_real_adapter_and_recorded_fixture(
    line_factory,
):
    payload = assert_message_batch_line(line_factory())
    assert set(payload) == {"target", "math_contract_version"}
    assert payload["math_contract_version"] == 1


def test_protected_line_masks_raw_tex_and_never_sends_manifest():
    raw = r"The result is \(x = 1\)."
    line = _protected_line()
    payload = json.loads(line["body"]["messages"][1]["content"])
    assert raw not in payload["target"]
    assert r"\(x = 1\)" not in payload["target"]
    assert "__QP_MATH_" in payload["target"]
    assert payload["math_contract_version"] == 1
    assert "manifest" not in payload
    assert "protected_math" not in payload


def test_plain_enabled_and_disabled_lines_keep_their_contracts():
    enabled_plain = build_protected_batch_line(
        "5", 0, "Ordinary prose.", "gpt-4o-mini", "prompt"
    )
    enabled_payload = json.loads(
        enabled_plain["body"]["messages"][1]["content"]
    )
    assert enabled_payload == {"target": "Ordinary prose."}

    disabled = build_batch_line(
        "5",
        1,
        r"The result is \(x = 1\).",
        "gpt-4o-mini",
        "prompt",
    )
    disabled_payload = json.loads(
        disabled["body"]["messages"][1]["content"]
    )
    assert disabled_payload == {
        "target": r"The result is \(x = 1\).",
        "protected_math": [r"\(x = 1\)"],
    }


def test_upload_create_poll_and_download_boundaries_match_v1_shapes():
    fake = FakeOpenAIMessageBatch()
    lines = [_protected_line("42", 7), _recorded_protected_line()]
    uploaded = fake.files.create(file=jsonl_file(lines), purpose="batch")
    assert uploaded.object == "file"
    assert uploaded.id.startswith("file_")
    assert uploaded.bytes > 0
    assert uploaded.filename == "batch.jsonl"
    assert uploaded.purpose == "batch"

    batch = fake.batches.create(
        input_file_id=uploaded.id,
        endpoint="/v1/chat/completions",
        completion_window="24h",
    )
    assert vars(batch) == {
        "id": batch.id,
        "object": "batch",
        "endpoint": "/v1/chat/completions",
        "input_file_id": uploaded.id,
        "completion_window": "24h",
        "status": "validating",
        "output_file_id": None,
        "error_file_id": None,
    }
    assert fake.batches.retrieve(batch.id).status == "validating"

    first_placeholder = json.loads(
        lines[0]["body"]["messages"][1]["content"]
    )["target"].split("is ", 1)[1].rstrip(".")
    fake.complete(
        batch.id,
        {"42:7": f"نتیجه {first_placeholder} است."},
        error_ids={"43:8"},
        reverse=True,
    )
    completed = fake.batches.retrieve(batch.id)
    assert completed.status == "completed"
    assert completed.output_file_id is not None
    assert completed.error_file_id is not None

    output = fake.files.content(completed.output_file_id).text
    output_obj = json.loads(output)
    assert set(output_obj) == {
        "id",
        "custom_id",
        "response",
        "error",
    }
    corpus_id, chunk_idx, candidate = parse_output_line(
        output, "__TRANSLATION_FAILED__"
    )
    assert (corpus_id, chunk_idx) == ("42", 7)
    assert candidate == f"نتیجه {first_placeholder} است."

    error_obj = json.loads(fake.files.content(completed.error_file_id).text)
    assert error_obj["custom_id"] == "43:8"
    assert error_obj["response"] is None
    assert error_obj["error"] == {
        "code": "provider_error_code",
        "message": "provider error message",
    }


def _wrong_method(line):
    line["method"] = "GET"


def _wrong_endpoint(line):
    line["url"] = "/v1/responses"


def _wrong_body(line):
    line["body"]["unexpected"] = True


def _raw_tex_in_protected_target(line):
    payload = json.loads(line["body"]["messages"][1]["content"])
    payload["target"] = payload["target"] + r" and \(x = 1\)"
    line["body"]["messages"][1]["content"] = json.dumps(payload)


@pytest.mark.parametrize(
    "mutation, reason",
    [
        (_wrong_method, "method or endpoint"),
        (_wrong_endpoint, "method or endpoint"),
        (_wrong_body, "body fields"),
        (_raw_tex_in_protected_target, "contains raw TeX"),
    ],
)
def test_fake_rejects_invalid_request_lines(mutation, reason):
    line = _protected_line()
    mutation(line)
    fake = FakeOpenAIMessageBatch()
    with pytest.raises(FakeWireContractError, match=reason):
        fake.files.create(file=jsonl_file([line]), purpose="batch")


def test_fake_rejects_duplicate_custom_ids():
    line = _protected_line()
    fake = FakeOpenAIMessageBatch()
    with pytest.raises(FakeWireContractError, match="duplicate custom_id"):
        fake.files.create(file=jsonl_file([line, line]), purpose="batch")


def test_fake_rejects_invalid_upload_purpose():
    fake = FakeOpenAIMessageBatch()
    with pytest.raises(FakeWireContractError, match="purpose"):
        fake.files.create(file=jsonl_file([_protected_line()]), purpose="fine-tune")


@pytest.mark.parametrize(
    "endpoint, window, reason",
    [
        ("/v1/responses", "24h", "endpoint"),
        ("/v1/chat/completions", "48h", "completion window"),
    ],
)
def test_fake_rejects_invalid_batch_creation(endpoint, window, reason):
    fake = FakeOpenAIMessageBatch()
    uploaded = fake.files.create(
        file=jsonl_file([_protected_line()]), purpose="batch"
    )
    with pytest.raises(FakeWireContractError, match=reason):
        fake.batches.create(
            input_file_id=uploaded.id,
            endpoint=endpoint,
            completion_window=window,
        )


def test_fake_emits_every_documented_batch_status():
    fake = FakeOpenAIMessageBatch()
    uploaded = fake.files.create(
        file=jsonl_file([_protected_line()]), purpose="batch"
    )
    batch = fake.batches.create(
        input_file_id=uploaded.id,
        endpoint="/v1/chat/completions",
        completion_window="24h",
    )
    for status in (
        "validating",
        "in_progress",
        "finalizing",
        "completed",
        "failed",
        "expired",
        "cancelled",
    ):
        fake.set_status(batch.id, status)
        assert fake.batches.retrieve(batch.id).status == status


def test_fake_emits_reverse_missing_duplicate_malformed_and_unknown_lines():
    fake = FakeOpenAIMessageBatch()
    lines = [
        _protected_line("40", 0),
        _protected_line("41", 1),
        _protected_line("42", 2),
    ]
    uploaded = fake.files.create(file=jsonl_file(lines), purpose="batch")
    batch = fake.batches.create(
        input_file_id=uploaded.id,
        endpoint="/v1/chat/completions",
        completion_window="24h",
    )
    fake.complete(
        batch.id,
        {},
        missing_ids={"40:0"},
        duplicate_ids={"41:1"},
        reverse=True,
        include_malformed=True,
        include_unknown=True,
    )
    content = fake.files.content(
        fake.batches.retrieve(batch.id).output_file_id
    ).text
    output_lines = content.splitlines()
    parsed = [json.loads(line) for line in output_lines[:-1]]
    custom_ids = [line["custom_id"] for line in parsed]
    assert "40:0" not in custom_ids
    assert custom_ids.count("41:1") == 2
    assert "42:2" in custom_ids
    assert "999999:999999" in custom_ids
    assert output_lines[-1] == "{"


@pytest.mark.parametrize(
    "operation, status_code, error_type",
    [
        ("files.create", 500, openai.InternalServerError),
        ("batches.create", 429, openai.RateLimitError),
        ("batches.retrieve", 401, openai.AuthenticationError),
        ("files.content", 404, openai.NotFoundError),
    ],
)
def test_fake_emits_provider_errors_at_every_boundary(
    operation, status_code, error_type
):
    fake = FakeOpenAIMessageBatch()
    error = make_provider_error(
        status_code, "provider_code", "provider message"
    )
    fake.fail_next(operation, error)
    if operation == "files.create":
        call = lambda: fake.files.create(
            file=jsonl_file([_protected_line()]), purpose="batch"
        )
    else:
        uploaded = fake.files.create(
            file=jsonl_file([_protected_line()]), purpose="batch"
        )
        if operation == "batches.create":
            call = lambda: fake.batches.create(
                input_file_id=uploaded.id,
                endpoint="/v1/chat/completions",
                completion_window="24h",
            )
        else:
            batch = fake.batches.create(
                input_file_id=uploaded.id,
                endpoint="/v1/chat/completions",
                completion_window="24h",
            )
            if operation == "batches.retrieve":
                call = lambda: fake.batches.retrieve(batch.id)
            else:
                fake.complete(batch.id, {})
                output_id = fake.batches.retrieve(batch.id).output_file_id
                call = lambda: fake.files.content(output_id)
    with pytest.raises(error_type) as caught:
        call()
    assert caught.value.status_code == status_code


def test_production_extractor_commits_exact_envelope_before_protected_upload(
    tmp_path,
):
    raw_source = r"The measured result is \(x = 1\) in this experiment."
    worker, db, fake, chunk_id = _submission_journey(
        tmp_path,
        raw_source,
        {"enabled": True, "contract_version": 1},
    )
    upload_observation = []
    real_create = fake.files.create

    def observe_prepared(*, file, purpose):
        with db.get_session() as session:
            request = session.query(TranslationRequest).one()
            upload_observation.append(
                (
                    request.status,
                    request.manifest_json,
                    session.get(Chunk, chunk_id).status,
                )
            )
        return real_create(file=file, purpose=purpose)

    fake.files.create = observe_prepared
    assert worker.run_submission_cycle(date(2026, 7, 18)) == 1

    expected = mask(raw_source)
    assert expected.manifest is not None
    assert upload_observation == [
        (
            TranslationRequestStatus.PREPARED,
            expected.manifest.to_json(),
            ChunkStatus.SUBMITTING,
        )
    ]
    input_file = next(
        record for record in fake._files.values() if record["kind"] == "input"
    )
    line = input_file["lines"][0]
    payload = assert_message_batch_line(line)
    assert r"\(x = 1\)" not in payload["target"]
    assert payload == {
        "target": expected.masked_text,
        "math_contract_version": 1,
    }
    with db.get_session() as session:
        request = session.query(TranslationRequest).one()
        chunk = session.get(Chunk, chunk_id)
        batch = session.query(APIBatch).one()
        assert request.custom_id == line["custom_id"]
        assert request.protection_mode == TranslationProtectionMode.PROTECTED
        assert request.source_sha256 == expected.manifest.source_sha256
        assert request.masked_sha256 == expected.manifest.masked_sha256
        assert request.status == TranslationRequestStatus.SUBMITTED
        assert request.batch_id == batch.id
        assert chunk.status == ChunkStatus.SUBMITTED
        assert chunk.batch_id == batch.id
        assert batch.api_batch_id.startswith("batch_")


def test_enabled_non_math_submission_is_plain_and_durable(tmp_path):
    raw_source = "Ordinary scientific prose without a formula."
    worker, db, fake, chunk_id = _submission_journey(
        tmp_path,
        raw_source,
        {"enabled": True, "contract_version": 1},
    )
    assert worker.run_submission_cycle(date(2026, 7, 18)) == 1
    input_file = next(
        record for record in fake._files.values() if record["kind"] == "input"
    )
    payload = assert_message_batch_line(input_file["lines"][0])
    assert payload == {"target": raw_source}
    with db.get_session() as session:
        request = session.query(TranslationRequest).one()
        assert request.protection_mode == TranslationProtectionMode.PLAIN
        assert request.manifest_json is None
        assert request.source_sha256 == request.masked_sha256
        assert request.status == TranslationRequestStatus.SUBMITTED
        assert session.get(Chunk, chunk_id).status == ChunkStatus.SUBMITTED


@pytest.mark.parametrize("math_protection", [None, {"enabled": False}])
def test_absent_or_disabled_protection_preserves_legacy_submission(
    tmp_path, math_protection
):
    raw_source = r"The measured result is \(x = 1\) in this experiment."
    worker, db, fake, chunk_id = _submission_journey(
        tmp_path, raw_source, math_protection
    )
    assert worker.math_protection["enabled"] is False
    assert worker.run_submission_cycle(date(2026, 7, 18)) == 1
    input_file = next(
        record for record in fake._files.values() if record["kind"] == "input"
    )
    payload = assert_message_batch_line(input_file["lines"][0])
    assert payload == {
        "target": raw_source,
        "protected_math": [r"\(x = 1\)"],
    }
    with db.get_session() as session:
        assert session.query(TranslationRequest).count() == 0
        assert session.query(APIBatch).count() == 1
        assert session.get(Chunk, chunk_id).status == ChunkStatus.SUBMITTED


def test_effective_config_defaults_safe_and_rejects_unknown_enabled_version():
    assert resolve_math_protection_config({}) == {
        "enabled": False,
        "contract_version": 1,
        "dryrun_failure_sample_limit": 20,
    }
    with pytest.raises(
        ValueError,
        match="unsupported enabled math protection contract version: 2",
    ):
        resolve_math_protection_config(
            {
                "math_protection": {
                    "enabled": True,
                    "contract_version": 2,
                }
            }
        )
    assert "__QP_MATH_*__" not in build_system_prompt("FAIL")
    assert "__QP_MATH_*__" in build_system_prompt(
        "FAIL", math_contract_version=1
    )


def test_protected_upload_failure_abandons_envelope_without_result_attempt(
    tmp_path,
):
    worker, db, fake, chunk_id = _submission_journey(
        tmp_path,
        r"The measured result is \(x = 1\) in this experiment.",
        {"enabled": True, "contract_version": 1},
    )
    fake.fail_next(
        "files.create",
        make_provider_error(401, "invalid_api_key", "authentication failed"),
    )
    assert worker.run_submission_cycle(date(2026, 7, 18)) == 0
    with db.get_session() as session:
        request = session.query(TranslationRequest).one()
        chunk = session.get(Chunk, chunk_id)
        assert request.status == TranslationRequestStatus.ABANDONED
        assert request.batch_id is None
        assert chunk.status == ChunkStatus.PENDING
        assert chunk.batch_id is None
        assert chunk.attempts == 0
        assert session.query(APIBatch).count() == 0


def _complete_persisted_protected_request(db, fake, candidate):
    with db.get_session() as session:
        request = session.query(TranslationRequest).one()
        batch = session.query(APIBatch).one()
        custom_id = request.custom_id
        db_batch_id = batch.id
        api_batch_id = batch.api_batch_id
        env_key = batch.env_key
    fake.complete(api_batch_id, {custom_id: candidate})
    return db_batch_id, api_batch_id, env_key


def test_fresh_syncer_restores_exact_persisted_manifest_and_accepts_atomically(
    tmp_path,
):
    raw_source = (
        r"The first result is \(\alpha + 1\), while the second is $y^2$."
    )
    extractor, db, fake, chunk_id = _submission_journey(
        tmp_path,
        raw_source,
        {"enabled": True, "contract_version": 1},
    )
    assert extractor.run_submission_cycle(date(2026, 7, 18)) == 1
    cfg = extractor.cfg
    with db.get_session() as session:
        request = session.query(TranslationRequest).one()
        persisted_manifest = request.manifest_json
        manifest_data = json.loads(persisted_manifest)
        placeholders = [
            span["placeholder"] for span in manifest_data["spans"]
        ]
    candidate = f"ترجمه {placeholders[0]} سپس {placeholders[1]}."
    expected_fa = r"ترجمه \(\alpha + 1\) سپس $y^2$."
    db_batch_id, api_batch_id, env_key = (
        _complete_persisted_protected_request(db, fake, candidate)
    )

    # A restart cannot rely on the request-time source cache.
    for cache_file in (tmp_path / "chunks").iterdir():
        cache_file.unlink()
    del extractor
    fresh_syncer = SyncerWorker(
        db, cfg, Accounts.single(fake, env="TEST_KEY")
    )
    assert (
        fresh_syncer._poll_single_batch_thread(
            db_batch_id, api_batch_id, env_key
        )
        == BatchStatus.COMPLETED
    )

    with db.get_session() as session:
        request = session.query(TranslationRequest).one()
        chunk = session.get(Chunk, chunk_id)
        assert request.manifest_json == persisted_manifest
        assert request.status == TranslationRequestStatus.ACCEPTED
        assert request.resolved_at is not None
        assert chunk.status == ChunkStatus.DONE
        assert chunk.fa_text == expected_fa
        assert chunk.fa_text.encode("utf-8").find(
            r"\(\alpha + 1\)".encode("utf-8")
        ) >= 0
        assert b"$y^2$" in chunk.fa_text.encode("utf-8")
        assert "__QP_MATH_" not in chunk.fa_text


class _FailingCommitSession(Session):
    def commit(self):
        raise RuntimeError("injected acceptance commit failure")


def test_acceptance_commit_failure_leaves_request_and_chunk_retryable(
    tmp_path,
):
    extractor, db, fake, chunk_id = _submission_journey(
        tmp_path,
        r"The result is \(x = 1\) in this experiment.",
        {"enabled": True, "contract_version": 1},
    )
    assert extractor.run_submission_cycle(date(2026, 7, 18)) == 1
    cfg = extractor.cfg
    with db.get_session() as session:
        request = session.query(TranslationRequest).one()
        placeholder = json.loads(request.manifest_json)["spans"][0][
            "placeholder"
        ]
    db_batch_id, api_batch_id, env_key = (
        _complete_persisted_protected_request(
            db, fake, f"ترجمه {placeholder}."
        )
    )
    failing_db = DBManager.__new__(DBManager)
    failing_db.engine = db.engine
    failing_db.SessionLocal = sessionmaker(
        bind=db.engine,
        class_=_FailingCommitSession,
        expire_on_commit=False,
    )
    fresh_syncer = SyncerWorker(
        failing_db, cfg, Accounts.single(fake, env="TEST_KEY")
    )

    with pytest.raises(
        RuntimeError, match="injected acceptance commit failure"
    ):
        fresh_syncer._poll_single_batch_thread(
            db_batch_id, api_batch_id, env_key
        )
    with db.get_session() as session:
        request = session.query(TranslationRequest).one()
        chunk = session.get(Chunk, chunk_id)
        assert request.status == TranslationRequestStatus.SUBMITTED
        assert request.resolved_at is None
        assert chunk.status == ChunkStatus.SUBMITTED
        assert chunk.fa_text is None

    healthy_syncer = SyncerWorker(
        db, cfg, Accounts.single(fake, env="TEST_KEY")
    )
    assert (
        healthy_syncer._poll_single_batch_thread(
            db_batch_id, api_batch_id, env_key
        )
        == BatchStatus.COMPLETED
    )
    with db.get_session() as session:
        assert (
            session.query(TranslationRequest).one().status
            == TranslationRequestStatus.ACCEPTED
        )
        assert session.get(Chunk, chunk_id).status == ChunkStatus.DONE
