import enum
from datetime import datetime, timezone
from sqlalchemy import (
    Column,
    Integer,
    String,
    Enum,
    ForeignKey,
    DateTime,
    Boolean,
    UniqueConstraint,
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


class Document(Base):
    """One source PDF. Replaces v1's parquet Shard; the integer id is the
    corpus_id used in batch custom_ids and the exported CSV id column."""

    __tablename__ = "documents"
    id = Column(Integer, primary_key=True)
    rel_path = Column(String, unique=True, nullable=False, index=True)
    sha256 = Column(String, nullable=False)
    domain = Column(String, nullable=False, index=True)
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


class Chunk(Base):
    __tablename__ = "chunks"
    id = Column(Integer, primary_key=True)
    document_id = Column(
        Integer, ForeignKey("documents.id"), nullable=False, index=True
    )
    chunk_idx = Column(Integer, nullable=False)
    # Main taxonomy domain copied from the source document.
    domain = Column(String, nullable=False, index=True)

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

    __table_args__ = (
        UniqueConstraint("document_id", "chunk_idx", name="uix_document_chunk"),
    )

    @property
    def corpus_id(self) -> str:
        """String corpus id used in batch custom_ids and CSV exports."""
        return str(self.document_id)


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
