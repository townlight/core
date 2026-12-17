"""Shared ORM models for Townlight Core document ingestion."""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import Boolean, DateTime, Enum, ForeignKey, Index, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from townlight_core.db import Base


class SourceType(str, enum.Enum):
    """Shared source categories used by the ingestion pipeline."""

    MANUAL_DROP = "manual_drop"
    FILE_SYSTEM = "file_system"
    REST_API = "rest_api"
    ODBC = "odbc"
    # Added by the Records Microsoft 365 connectors; Records migration 031 adds
    # these values to the database enum.
    SHAREPOINT = "sharepoint"
    M365_MAIL = "m365_mail"


class IngestionStatus(str, enum.Enum):
    """Lifecycle states for document ingestion."""

    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"


class DataSource(Base):
    """Source system or corpus that owns ingested documents."""

    __tablename__ = "data_sources"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(255), unique=True)
    source_type: Mapped[SourceType] = mapped_column(
        Enum(SourceType, name="source_type", create_type=False, values_callable=lambda e: [m.value for m in e])
    )
    connection_config: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # The baseline migration owns the DB-level FK to users(id). TownlightCore has no
    # User ORM model in this metadata registry, so an ORM ForeignKey would break
    # standalone ingestion sessions with NoReferencedTableError.
    created_by: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_ingestion_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    discovered_source_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    connector_template_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sync_schedule: Mapped[str | None] = mapped_column(String(50), nullable=True)
    schedule_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_sync_cursor: Mapped[str | None] = mapped_column(String, nullable=True)
    last_sync_status: Mapped[str | None] = mapped_column(String(20), nullable=True)

    consecutive_failure_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_error_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    last_error_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sync_paused: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    sync_paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sync_paused_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    retry_batch_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    retry_time_limit_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    health_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    schema_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)


class Document(Base):
    """One ingested file or structured record."""

    __tablename__ = "documents"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    source_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("data_sources.id"), index=True)
    source_path: Mapped[str] = mapped_column(Text)
    filename: Mapped[str] = mapped_column(String(500))
    file_type: Mapped[str] = mapped_column(String(50))
    file_hash: Mapped[str] = mapped_column(String(64), index=True)
    file_size: Mapped[int] = mapped_column(Integer, default=0)
    ingestion_status: Mapped[IngestionStatus] = mapped_column(
        Enum(
            IngestionStatus,
            name="ingestion_status",
            create_type=False,
            values_callable=lambda e: [m.value for m in e],
        ),
        default=IngestionStatus.PENDING,
    )
    ingestion_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    chunk_count: Mapped[int] = mapped_column(Integer, default=0)
    ingested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    metadata_: Mapped[dict[str, Any] | None] = mapped_column("metadata", JSONB, nullable=True)

    connector_type: Mapped[str | None] = mapped_column(String(20), nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    display_name: Mapped[str | None] = mapped_column(String(500), nullable=True)
    department_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    redaction_status: Mapped[str] = mapped_column(String(20), server_default="none")
    derivative_path: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    original_locked: Mapped[bool] = mapped_column(Boolean, server_default="false")

    __table_args__ = (Index("ix_documents_source_hash", "source_id", "file_hash"),)


class DocumentChunk(Base):
    """Sentence-aware chunk text and vector embedding for one document."""

    __tablename__ = "document_chunks"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), index=True
    )
    chunk_index: Mapped[int] = mapped_column(Integer)
    content_text: Mapped[str] = mapped_column(Text)
    embedding: Mapped[list[float] | None] = mapped_column(Vector(768), nullable=True)
    token_count: Mapped[int] = mapped_column(Integer, default=0)
    page_number: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (Index("ix_chunks_doc_index", "document_id", "chunk_index"),)


__all__ = [
    "DataSource",
    "Document",
    "DocumentChunk",
    "IngestionStatus",
    "SourceType",
]
