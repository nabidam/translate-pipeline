import os
import sys
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateTable

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from math_protection import mask
from db_manager import DBManager
from migrate_translation_requests import (
    POSTGRES_FUNCTION_DDL,
    POSTGRES_HASH_CONSTRAINTS_DDL,
    POSTGRES_TRIGGER_DDL,
    downgrade,
    upgrade,
)
from models import (
    APIBatch,
    Base,
    BatchStatus,
    Chunk,
    ChunkStatus,
    DatasetMetric,
    Document,
    ImmutableTranslationRequestError,
    InvalidTranslationRequestTransitionError,
    TranslationProtectionMode,
    TranslationRequest,
    TranslationRequestStatus,
)


class FailingCommitSession(Session):
    def commit(self):
        raise RuntimeError("injected commit failure")


def _repository(engine, session_class=Session) -> DBManager:
    db = DBManager.__new__(DBManager)
    db.engine = engine
    db.SessionLocal = sessionmaker(
        bind=engine,
        class_=session_class,
        expire_on_commit=False,
    )
    return db


def _legacy_schema(engine) -> None:
    for table in (
        Document.__table__,
        APIBatch.__table__,
        Chunk.__table__,
        DatasetMetric.__table__,
    ):
        table.create(bind=engine, checkfirst=True)


def _add_chunk(session) -> Chunk:
    document = Document(
        rel_path="physics/source.pdf",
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
        status=ChunkStatus.SUBMITTING,
        source_hash="b" * 64,
    )
    session.add(chunk)
    session.flush()
    return chunk


def _protected_request(chunk_id: int, request_no: int = 1) -> TranslationRequest:
    masked = mask(r"The result is \(x = 1\).")
    assert masked.manifest is not None
    return TranslationRequest(
        chunk_id=chunk_id,
        custom_id=f"{chunk_id}:0",
        request_no=request_no,
        contract_version=1,
        protection_mode=TranslationProtectionMode.PROTECTED,
        source_sha256=masked.manifest.source_sha256,
        masked_sha256=masked.manifest.masked_sha256,
        manifest_json=masked.manifest.to_json(),
        status=TranslationRequestStatus.PREPARED,
    )


def _prepared_contract() -> dict[str, object]:
    masked = mask(r"The result is \(x = 1\).")
    assert masked.manifest is not None
    return {
        "contract_version": 1,
        "protection_mode": TranslationProtectionMode.PROTECTED,
        "source_sha256": masked.manifest.source_sha256,
        "masked_sha256": masked.manifest.masked_sha256,
        "manifest_json": masked.manifest.to_json(),
    }


def test_base_metadata_contract_and_lifecycle_shape():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    schema = inspect(engine)
    columns = {
        column["name"]
        for column in schema.get_columns("translation_requests")
    }
    assert columns == {
        "id",
        "chunk_id",
        "batch_id",
        "custom_id",
        "request_no",
        "contract_version",
        "protection_mode",
        "source_sha256",
        "masked_sha256",
        "manifest_json",
        "status",
        "validation_reason",
        "created_at",
        "submitted_at",
        "resolved_at",
    }
    constraint_names = {
        constraint["name"]
        for constraint in schema.get_check_constraints(
            "translation_requests"
        )
    }
    assert {
        "ck_translation_request_number",
        "ck_translation_request_contract_version",
        "ck_translation_request_protection_mode",
        "ck_translation_request_status",
        "ck_translation_request_manifest",
        "ck_translation_request_batch_state",
        "ck_translation_request_resolution",
    } <= constraint_names
    index_names = {
        index["name"] for index in schema.get_indexes("translation_requests")
    }
    assert {
        "uq_translation_request_batch_custom",
        "uq_translation_request_open_prepared",
        "ix_translation_requests_batch_status",
        "ix_translation_requests_chunk_created",
    } <= index_names
    assert [status.value for status in TranslationRequestStatus] == [
        "prepared",
        "submitted",
        "accepted",
        "rejected",
        "provider_error",
        "abandoned",
    ]


def test_protected_manifest_and_relationships_survive_session_reopen(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'requests.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    with Session() as session:
        chunk = _add_chunk(session)
        request = _protected_request(chunk.id)
        expected_manifest = request.manifest_json
        session.add(request)
        session.commit()
        request_id = request.id

    with Session() as session:
        persisted = session.get(TranslationRequest, request_id)
        assert persisted is not None
        assert persisted.manifest_json == expected_manifest
        assert persisted.chunk.document.rel_path == "physics/source.pdf"
        assert persisted.batch is None
        assert persisted.status == TranslationRequestStatus.PREPARED


def test_plain_manifest_constraint_and_pre_batch_abandonment():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as session:
        chunk = _add_chunk(session)
        plain = TranslationRequest(
            chunk_id=chunk.id,
            custom_id=f"{chunk.id}:0",
            request_no=1,
            contract_version=1,
            protection_mode=TranslationProtectionMode.PLAIN,
            source_sha256="a" * 64,
            masked_sha256="a" * 64,
            manifest_json=None,
            status=TranslationRequestStatus.ABANDONED,
        )
        session.add(plain)
        session.commit()
        assert plain.batch_id is None
        assert plain.status == TranslationRequestStatus.ABANDONED

        invalid = TranslationRequest(
            chunk_id=chunk.id,
            custom_id=f"{chunk.id}:1",
            request_no=2,
            contract_version=1,
            protection_mode=TranslationProtectionMode.PLAIN,
            source_sha256="a" * 64,
            masked_sha256="a" * 64,
            manifest_json="{}",
            status=TranslationRequestStatus.PREPARED,
        )
        session.add(invalid)
        with pytest.raises(IntegrityError):
            session.commit()


def test_submitted_requires_batch_and_mutable_transition_fields_can_change():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as session:
        chunk = _add_chunk(session)
        request = _protected_request(chunk.id)
        session.add(request)
        session.commit()
        request.status = TranslationRequestStatus.SUBMITTED
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()

        batch = APIBatch(
            api_batch_id="batch-1",
            env_key="KEY",
            status=BatchStatus.VALIDATING,
        )
        session.add(batch)
        session.flush()
        request.batch = batch
        request.status = TranslationRequestStatus.SUBMITTED
        request.submitted_at = datetime.now(timezone.utc)
        session.commit()
        assert request.batch_id == batch.id


def test_contract_fields_are_immutable_at_portable_orm_boundary():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as session:
        chunk = _add_chunk(session)
        request = _protected_request(chunk.id)
        session.add(request)
        session.commit()
        request.manifest_json = "{}"
        with pytest.raises(
            ImmutableTranslationRequestError,
            match="manifest_json",
        ):
            session.commit()


def test_invalid_lifecycle_transition_is_rejected():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine)
    with SessionFactory() as session:
        chunk = _add_chunk(session)
        request = _protected_request(chunk.id)
        session.add(request)
        session.commit()
        batch = APIBatch(
            api_batch_id="batch-invalid",
            env_key="KEY",
            status=BatchStatus.VALIDATING,
        )
        session.add(batch)
        session.flush()
        request.batch = batch
        request.status = TranslationRequestStatus.ACCEPTED
        request.resolved_at = datetime.now(timezone.utc)
        with pytest.raises(
            InvalidTranslationRequestTransitionError,
            match="prepared -> accepted",
        ):
            session.commit()


def test_translation_request_prepared_is_durable_before_provider_callback():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = _repository(engine)
    with db.get_session() as session:
        chunk = _add_chunk(session)
        session.commit()
        chunk_id = chunk.id

    request_id = db.prepare_translation_request(
        chunk_id=chunk_id,
        custom_id=f"{chunk_id}:0",
        **_prepared_contract(),
    )
    provider_observation = []

    def provider_upload():
        with db.get_session() as session:
            request = session.get(TranslationRequest, request_id)
            provider_observation.append(
                (request.id, request.status, request.request_no)
            )

    provider_upload()
    assert provider_observation == [
        (request_id, TranslationRequestStatus.PREPARED, 1)
    ]


def test_request_numbers_increase_after_local_abandonment_without_attempts():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = _repository(engine)
    with db.get_session() as session:
        chunk = _add_chunk(session)
        session.commit()
        chunk_id = chunk.id

    first_id = db.prepare_translation_request(
        chunk_id=chunk_id,
        custom_id=f"{chunk_id}:0",
        **_prepared_contract(),
    )
    assert db.abandon_translation_requests([first_id]) == 1
    with db.get_session() as session:
        chunk = session.get(Chunk, chunk_id)
        assert chunk.status == ChunkStatus.PENDING
        assert chunk.attempts == 0
        chunk.status = ChunkStatus.SUBMITTING
        session.commit()

    second_id = db.prepare_translation_request(
        chunk_id=chunk_id,
        custom_id=f"{chunk_id}:0",
        **_prepared_contract(),
    )
    with db.get_session() as session:
        requests = (
            session.query(TranslationRequest)
            .filter_by(chunk_id=chunk_id)
            .order_by(TranslationRequest.request_no)
            .all()
        )
        assert [(request.id, request.request_no, request.status) for request in requests] == [
            (first_id, 1, TranslationRequestStatus.ABANDONED),
            (second_id, 2, TranslationRequestStatus.PREPARED),
        ]
        assert session.get(Chunk, chunk_id).attempts == 0


def test_chunk_cannot_have_two_simultaneous_prepared_requests():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = _repository(engine)
    with db.get_session() as session:
        chunk = _add_chunk(session)
        session.commit()
        chunk_id = chunk.id
    db.prepare_translation_request(
        chunk_id=chunk_id,
        custom_id=f"{chunk_id}:0",
        **_prepared_contract(),
    )
    with pytest.raises(ValueError, match="already has a prepared"):
        db.prepare_translation_request(
            chunk_id=chunk_id,
            custom_id=f"{chunk_id}:0",
            **_prepared_contract(),
        )
    with db.get_session() as session:
        assert session.query(TranslationRequest).count() == 1


def test_prepared_commit_failure_prevents_provider_callback():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    setup_db = _repository(engine)
    with setup_db.get_session() as session:
        chunk = _add_chunk(session)
        session.commit()
        chunk_id = chunk.id
    failing_db = _repository(engine, FailingCommitSession)
    provider_calls = []

    def prepare_then_upload():
        request_id = failing_db.prepare_translation_request(
            chunk_id=chunk_id,
            custom_id=f"{chunk_id}:0",
            **_prepared_contract(),
        )
        provider_calls.append(request_id)

    with pytest.raises(RuntimeError, match="injected commit failure"):
        prepare_then_upload()
    assert provider_calls == []
    with setup_db.get_session() as session:
        assert session.query(TranslationRequest).count() == 0
        assert session.get(Chunk, chunk_id).status == ChunkStatus.SUBMITTING


def test_local_submission_failure_abandons_and_recovers_chunk():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = _repository(engine)
    with db.get_session() as session:
        chunk = _add_chunk(session)
        session.commit()
        chunk_id = chunk.id
    request_id = db.prepare_translation_request(
        chunk_id=chunk_id,
        custom_id=f"{chunk_id}:0",
        **_prepared_contract(),
    )

    with pytest.raises(RuntimeError, match="provider unavailable"):
        try:
            raise RuntimeError("provider unavailable")
        except RuntimeError:
            db.abandon_translation_requests([request_id])
            raise

    with db.get_session() as session:
        request = session.get(TranslationRequest, request_id)
        chunk = session.get(Chunk, chunk_id)
        assert request.status == TranslationRequestStatus.ABANDONED
        assert request.batch_id is None
        assert chunk.status == ChunkStatus.PENDING
        assert chunk.batch_id is None
        assert chunk.attempts == 0


def test_startup_recovery_settles_orphaned_prepared_requests():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = _repository(engine)
    with db.get_session() as session:
        chunk = _add_chunk(session)
        session.commit()
        chunk_id = chunk.id
    # A killed extractor leaves the request committed and the chunk locked.
    request_id = db.prepare_translation_request(
        chunk_id=chunk_id,
        custom_id=f"{chunk_id}:0",
        **_prepared_contract(),
    )

    assert db.reset_submitting_chunks() == (1, 1)

    with db.get_session() as session:
        assert (
            session.get(TranslationRequest, request_id).status
            == TranslationRequestStatus.ABANDONED
        )
        chunk = session.get(Chunk, chunk_id)
        assert chunk.status == ChunkStatus.PENDING
        assert chunk.batch_id is None
        assert chunk.attempts == 0
        chunk.status = ChunkStatus.SUBMITTING
        session.commit()

    # The recovered chunk must be preparable again, not poisoned forever.
    retry_id = db.prepare_translation_request(
        chunk_id=chunk_id,
        custom_id=f"{chunk_id}:0",
        **_prepared_contract(),
    )
    with db.get_session() as session:
        assert session.get(TranslationRequest, retry_id).request_no == 2


def test_recovery_settles_prepared_requests_left_on_released_chunks():
    """Incomplete earlier recoveries released the chunk but not the request."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = _repository(engine)
    with db.get_session() as session:
        chunk = _add_chunk(session)
        session.commit()
        chunk_id = chunk.id
    request_id = db.prepare_translation_request(
        chunk_id=chunk_id,
        custom_id=f"{chunk_id}:0",
        **_prepared_contract(),
    )
    with db.get_session() as session:
        session.get(Chunk, chunk_id).status = ChunkStatus.PENDING
        session.commit()

    assert db.reset_submitting_chunks() == (0, 1)

    with db.get_session() as session:
        assert (
            session.get(TranslationRequest, request_id).status
            == TranslationRequestStatus.ABANDONED
        )


def test_recovery_never_touches_submitted_requests():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = _repository(engine)
    with db.get_session() as session:
        chunk = _add_chunk(session)
        session.commit()
        chunk_id = chunk.id
    request_id = db.prepare_translation_request(
        chunk_id=chunk_id,
        custom_id=f"{chunk_id}:0",
        **_prepared_contract(),
    )
    db.link_translation_requests(
        [request_id],
        api_batch_id="batch_live",
        env_key="TEST_KEY",
        status=BatchStatus.IN_PROGRESS,
        input_file_id="file_live",
    )

    assert db.reset_submitting_chunks() == (0, 0)

    with db.get_session() as session:
        request = session.get(TranslationRequest, request_id)
        assert request.status == TranslationRequestStatus.SUBMITTED
        assert request.batch_id is not None
        assert session.get(Chunk, chunk_id).status == ChunkStatus.SUBMITTED


def test_open_prepared_index_rejects_a_second_prepared_row():
    """The invariant holds even when the ORM guard is bypassed."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = _repository(engine)
    with db.get_session() as session:
        chunk = _add_chunk(session)
        session.commit()
        chunk_id = chunk.id
    db.prepare_translation_request(
        chunk_id=chunk_id,
        custom_id=f"{chunk_id}:0",
        **_prepared_contract(),
    )
    with db.get_session() as session:
        session.add(_protected_request(chunk_id, request_no=2))
        with pytest.raises(IntegrityError):
            session.commit()


def test_translation_request_submitted_links_only_canonical_chunk_atomically():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = _repository(engine)
    with db.get_session() as session:
        canonical = _add_chunk(session)
        waiting = Chunk(
            document_id=canonical.document_id,
            chunk_idx=1,
            domain="Physics",
            approved=True,
            status=ChunkStatus.PENDING,
            attempts=0,
            source_hash=canonical.source_hash,
        )
        session.add(waiting)
        session.commit()
        canonical_id = canonical.id
        waiting_id = waiting.id
    request_id = db.prepare_translation_request(
        chunk_id=canonical_id,
        custom_id=f"{canonical_id}:0",
        **_prepared_contract(),
    )
    batch_id = db.link_translation_requests(
        [request_id],
        api_batch_id="provider-batch-1",
        env_key="KEY",
        status=BatchStatus.VALIDATING,
        input_file_id="file-1",
    )

    with db.get_session() as session:
        request = session.get(TranslationRequest, request_id)
        canonical = session.get(Chunk, canonical_id)
        waiting = session.get(Chunk, waiting_id)
        assert request.status == TranslationRequestStatus.SUBMITTED
        assert request.batch_id == batch_id
        assert request.submitted_at is not None
        assert canonical.status == ChunkStatus.SUBMITTED
        assert canonical.batch_id == batch_id
        assert waiting.status == ChunkStatus.PENDING
        assert waiting.batch_id is None


def test_link_commit_failure_rolls_back_batch_request_and_chunk():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = _repository(engine)
    with db.get_session() as session:
        chunk = _add_chunk(session)
        session.commit()
        chunk_id = chunk.id
    request_id = db.prepare_translation_request(
        chunk_id=chunk_id,
        custom_id=f"{chunk_id}:0",
        **_prepared_contract(),
    )
    failing_db = _repository(engine, FailingCommitSession)
    with pytest.raises(RuntimeError, match="injected commit failure"):
        failing_db.link_translation_requests(
            [request_id],
            api_batch_id="provider-batch-failed",
            env_key="KEY",
            status=BatchStatus.VALIDATING,
            input_file_id="file-failed",
        )

    with db.get_session() as session:
        request = session.get(TranslationRequest, request_id)
        chunk = session.get(Chunk, chunk_id)
        assert request.status == TranslationRequestStatus.PREPARED
        assert request.batch_id is None
        assert chunk.status == ChunkStatus.SUBMITTING
        assert chunk.batch_id is None
        assert session.query(APIBatch).count() == 0


def test_migration_is_idempotent_and_up_down_up_preserves_preexisting_data(
    tmp_path,
):
    engine = create_engine(f"sqlite:///{tmp_path / 'roundtrip.db'}")
    _legacy_schema(engine)
    Session = sessionmaker(bind=engine)
    with Session() as session:
        chunk = _add_chunk(session)
        session.commit()
        fixture_document_id = chunk.document_id
        fixture_chunk_id = chunk.id

    upgrade(engine)
    upgrade(engine)
    assert inspect(engine).has_table("translation_requests")
    with Session() as session:
        request = _protected_request(fixture_chunk_id)
        session.add(request)
        session.commit()
        assert session.query(TranslationRequest).count() == 1
    upgrade(engine)
    with Session() as session:
        assert session.query(TranslationRequest).count() == 1

    downgrade(engine)
    assert not inspect(engine).has_table("translation_requests")
    with Session() as session:
        assert session.get(Document, fixture_document_id) is not None
        assert session.get(Chunk, fixture_chunk_id) is not None

    upgrade(engine)
    assert inspect(engine).has_table("translation_requests")
    with Session() as session:
        assert session.get(Document, fixture_document_id) is not None
        assert session.get(Chunk, fixture_chunk_id) is not None


def test_postgresql_ddl_has_strict_hashes_and_immutable_trigger():
    table_ddl = str(
        CreateTable(TranslationRequest.__table__).compile(
            dialect=postgresql.dialect()
        )
    )
    assert "ck_translation_request_batch_state" in table_ddl
    assert "status IN ('prepared', 'abandoned') OR batch_id IS NOT NULL" in (
        " ".join(table_ddl.split())
    )
    assert "source_sha256 ~ '^[0-9a-f]{64}$'" in POSTGRES_HASH_CONSTRAINTS_DDL
    assert "masked_sha256 ~ '^[0-9a-f]{64}$'" in POSTGRES_HASH_CONSTRAINTS_DDL
    assert "CREATE OR REPLACE FUNCTION" in POSTGRES_FUNCTION_DDL
    assert "NEW.manifest_json IS DISTINCT FROM OLD.manifest_json" in (
        POSTGRES_FUNCTION_DDL
    )
    assert "BEFORE UPDATE ON translation_requests" in POSTGRES_TRIGGER_DDL
