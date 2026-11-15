import enum
from datetime import datetime, timezone
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    Integer,
    String,
    Enum,
    ForeignKey,
    DateTime,
    Boolean,
    Index,
    SmallInteger,
    Text,
    UniqueConstraint,
    event,
    inspect,
    select,
)
from sqlalchemy.orm import declarative_base, relationship

Base = declarative_base()


class ChunkStatus(str, enum.Enum):
    PENDING = "pending"
    SUBMITTING = "submitting"
    SUBMITTED = "submitted"
    DONE = "done"
    FAILED = "failed"


class BatchStatus(str, enum.Enum):
    VALIDATING = "validating"
    IN_PROGRESS = "in_progress"
    FINALIZING = "finalizing"
    COMPLETED = "completed"
    FAILED = "failed"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class DocumentStatus(str, enum.Enum):
    ACTIVE = "active"
    COMPLETED = "completed"
    QUARANTINED = "quarantined"


class TranslationRequestStatus(str, enum.Enum):
    PREPARED = "prepared"
    SUBMITTED = "submitted"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    PROVIDER_ERROR = "provider_error"
    ABANDONED = "abandoned"


class TranslationProtectionMode(str, enum.Enum):
    PLAIN = "plain"
    PROTECTED = "protected"


class ImmutableTranslationRequestError(ValueError):
    """Raised when immutable request-time contract data is changed."""


class InvalidTranslationRequestTransitionError(ValueError):
    """Raised when a request lifecycle transition is not permitted."""


def _enum_values(enum_class):
    return [member.value for member in enum_class]


class Document(Base):
    """One source PDF. Replaces v1's parquet Shard; the integer id is the
    corpus_id used in batch custom_ids and the exported CSV id column."""

    __tablename__ = "documents"
    id = Column(Integer, primary_key=True)
    rel_path = Column(String, unique=True, nullable=False, index=True)
    sha256 = Column(String, nullable=False)
    domain = Column(String, nullable=False, index=True)
    # Optional finer-grained subject label (e.g. a book's subfield from the
    # provider catalog). Nullable: papers and uncataloged documents have none.
    subfield = Column(String, nullable=True)
    status = Column(
        Enum(DocumentStatus), default=DocumentStatus.ACTIVE, nullable=False, index=True
    )
    quarantine_reason = Column(String, nullable=True)
    page_count = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    chunks = relationship("Chunk", back_populates="document")


class APIBatch(Base):
    __tablename__ = "api_batches"
    id = Column(Integer, primary_key=True)
    api_batch_id = Column(String, unique=True, nullable=False, index=True)
    env_key = Column(String, nullable=False)
    status = Column(Enum(BatchStatus), nullable=False)
    input_file_id = Column(String)
    output_file_id = Column(String)
    error_file_id = Column(String)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    chunks = relationship("Chunk", back_populates="batch")
    translation_requests = relationship(
        "TranslationRequest", back_populates="batch"
    )


class Chunk(Base):
    __tablename__ = "chunks"
    id = Column(Integer, primary_key=True)
    document_id = Column(
        Integer, ForeignKey("documents.id"), nullable=False, index=True
    )
    chunk_idx = Column(Integer, nullable=False)
    # Main taxonomy domain copied from the source document.
    domain = Column(String, nullable=False, index=True)
    # Subfield copied from the source document (None when unknown).
    subfield = Column(String, nullable=True)

    status = Column(
        Enum(ChunkStatus), default=ChunkStatus.PENDING, nullable=False, index=True
    )
    approved = Column(Boolean, nullable=True, default=None, index=True)
    attempts = Column(Integer, default=0)
    fa_text = Column(String, nullable=True)
    # Normalized English hash. Chunks with the same value share one API
    # translation; waiting duplicates receive the canonical completed result.
    source_hash = Column(String(64), nullable=True, index=True)
    batch_id = Column(Integer, ForeignKey("api_batches.id"), nullable=True)

    document = relationship("Document", back_populates="chunks")
    batch = relationship("APIBatch", back_populates="chunks")
    translation_requests = relationship(
        "TranslationRequest", back_populates="chunk"
    )

    __table_args__ = (
        UniqueConstraint("document_id", "chunk_idx", name="uix_document_chunk"),
        Index(
            "ix_chunks_reuse_lookup",
            "source_hash",
            "status",
            "approved",
            postgresql_where=source_hash.is_not(None),
            sqlite_where=source_hash.is_not(None),
        ),
    )

    @property
    def corpus_id(self) -> str:
        """String corpus id used in batch custom_ids and CSV exports."""
        return str(self.document_id)


class TranslationRequest(Base):
    __tablename__ = "translation_requests"

    id = Column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True
    )
    chunk_id = Column(
        Integer,
        ForeignKey("chunks.id", ondelete="RESTRICT"),
        nullable=False,
    )
    batch_id = Column(
        Integer,
        ForeignKey("api_batches.id", ondelete="RESTRICT"),
        nullable=True,
    )
    custom_id = Column(String(128), nullable=False)
    request_no = Column(Integer, nullable=False)
    contract_version = Column(SmallInteger, nullable=False)
    protection_mode = Column(
        Enum(
            TranslationProtectionMode,
            values_callable=_enum_values,
            native_enum=False,
            create_constraint=False,
        ),
        nullable=False,
    )
    source_sha256 = Column(String(64), nullable=False)
    masked_sha256 = Column(String(64), nullable=False)
    manifest_json = Column(Text, nullable=True)
    status = Column(
        Enum(
            TranslationRequestStatus,
            values_callable=_enum_values,
            native_enum=False,
            create_constraint=False,
        ),
        default=TranslationRequestStatus.PREPARED,
        nullable=False,
    )
    validation_reason = Column(String(64), nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    submitted_at = Column(DateTime(timezone=True), nullable=True)
    resolved_at = Column(DateTime(timezone=True), nullable=True)

    chunk = relationship("Chunk", back_populates="translation_requests")
    batch = relationship("APIBatch", back_populates="translation_requests")

    __table_args__ = (
        UniqueConstraint(
            "chunk_id",
            "request_no",
            name="uq_translation_request_sequence",
        ),
        CheckConstraint(
            "request_no >= 1",
            name="ck_translation_request_number",
        ),
        CheckConstraint(
            "contract_version = 1",
            name="ck_translation_request_contract_version",
        ),
        CheckConstraint(
            "protection_mode IN ('plain', 'protected')",
            name="ck_translation_request_protection_mode",
        ),
        CheckConstraint(
            "length(source_sha256) = 64 AND source_sha256 = lower(source_sha256)",
            name="ck_translation_request_source_sha256_shape",
        ),
        CheckConstraint(
            "length(masked_sha256) = 64 AND masked_sha256 = lower(masked_sha256)",
            name="ck_translation_request_masked_sha256_shape",
        ),
        CheckConstraint(
            "status IN ('prepared', 'submitted', 'accepted', 'rejected', "
            "'provider_error', 'abandoned')",
            name="ck_translation_request_status",
        ),
        CheckConstraint(
            "(protection_mode = 'protected' AND manifest_json IS NOT NULL) "
            "OR (protection_mode = 'plain' AND manifest_json IS NULL)",
            name="ck_translation_request_manifest",
        ),
        CheckConstraint(
            "status IN ('prepared', 'abandoned') OR batch_id IS NOT NULL",
            name="ck_translation_request_batch_state",
        ),
        CheckConstraint(
            "(status IN ('accepted', 'rejected', 'provider_error') "
            "AND resolved_at IS NOT NULL) "
            "OR status NOT IN ('accepted', 'rejected', 'provider_error')",
            name="ck_translation_request_resolution",
        ),
        Index(
            "uq_translation_request_batch_custom",
            "batch_id",
            "custom_id",
            unique=True,
            postgresql_where=batch_id.is_not(None),
            sqlite_where=batch_id.is_not(None),
        ),
        # A chunk may accumulate many requests over retries but only one may be
        # open at a time. prepare_translation_request already checks this, and
        # the check is racy across extractor threads; the index makes the
        # invariant the database's job so a leftover PREPARED row can never
        # silently coexist with a new one.
        Index(
            "uq_translation_request_open_prepared",
            "chunk_id",
            unique=True,
            postgresql_where=status == TranslationRequestStatus.PREPARED.value,
            sqlite_where=status == TranslationRequestStatus.PREPARED.value,
        ),
        Index(
            "ix_translation_requests_batch_status",
            "batch_id",
            "status",
        ),
        Index(
            "ix_translation_requests_chunk_created",
            "chunk_id",
            created_at.desc(),
        ),
    )


_IMMUTABLE_TRANSLATION_REQUEST_FIELDS = (
    "chunk_id",
    "custom_id",
    "request_no",
    "contract_version",
    "protection_mode",
    "source_sha256",
    "masked_sha256",
    "manifest_json",
)


@event.listens_for(TranslationRequest, "before_update")
def _validate_translation_request_update(_mapper, _connection, target):
    state = inspect(target)
    changed = [
        field
        for field in _IMMUTABLE_TRANSLATION_REQUEST_FIELDS
        if state.attrs[field].history.has_changes()
    ]
    if changed:
        raise ImmutableTranslationRequestError(
            "translation request contract fields are immutable: "
            + ", ".join(changed)
        )
    status_history = state.attrs.status.history
    if not status_history.has_changes():
        return
    previous = (
        status_history.deleted[0]
        if status_history.deleted
        else _connection.execute(
            select(TranslationRequest.status).where(
                TranslationRequest.id == target.id
            )
        ).scalar_one()
    )
    current = status_history.added[0] if status_history.added else target.status
    allowed = {
        TranslationRequestStatus.PREPARED: {
            TranslationRequestStatus.SUBMITTED,
            TranslationRequestStatus.ABANDONED,
        },
        TranslationRequestStatus.SUBMITTED: {
            TranslationRequestStatus.ACCEPTED,
            TranslationRequestStatus.REJECTED,
            TranslationRequestStatus.PROVIDER_ERROR,
        },
    }
    if current not in allowed.get(previous, set()):
        previous_value = getattr(previous, "value", previous)
        current_value = getattr(current, "value", current)
        raise InvalidTranslationRequestTransitionError(
            f"invalid translation request transition: "
            f"{previous_value} -> {current_value}"
        )


class DatasetMetric(Base):
    """Durable aggregate counts for the exported and cleaned training CSVs."""

    __tablename__ = "dataset_metrics"

    dataset = Column(String, primary_key=True)
    domain = Column(String, primary_key=True)
    count = Column(Integer, nullable=False, default=0)
    updated_at = Column(
        DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )
