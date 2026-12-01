"""Database tables, written as Python classes (SQLAlchemy 2 style)."""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """Every model inherits from this, so Base.metadata knows about all tables."""


# --- Allowed status values -------------------------------------------------------------
# Stored as plain text columns. The enums just keep the spelling in one place.


class LeadStatus(StrEnum):
    RECEIVED = "RECEIVED"  # saved, pipeline not finished yet
    AUTO_QUALIFIED = "AUTO_QUALIFIED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    REJECTED = "REJECTED"
    APPROVED = "APPROVED"  # a reviewer approved a NEEDS_REVIEW lead


class BatchStatus(StrEnum):
    PROCESSING = "PROCESSING"
    DONE = "DONE"


class RowStatus(StrEnum):
    PENDING = "PENDING"  # waiting to be processed
    PROCESSING = "PROCESSING"  # claimed by a worker tick (see claimed_at)
    DONE = "DONE"  # became a lead
    DUPLICATE = "DUPLICATE"  # same content as an existing lead
    INVALID = "INVALID"  # bad row (e.g. empty raw_text)
    FAILED = "FAILED"  # gave up after too many attempts


# --- Tables ----------------------------------------------------------------------------


class Lead(Base):
    """One incoming lead. The heart of the app."""

    __tablename__ = "leads"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    source: Mapped[str] = mapped_column(String(20))
    raw_text: Mapped[str] = mapped_column(Text)
    external_id: Mapped[str | None] = mapped_column(String(255), index=True)
    content_hash: Mapped[str] = mapped_column(String(64), unique=True)
    status: Mapped[str] = mapped_column(String(20), default=LeadStatus.RECEIVED, index=True)
    extracted: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    enrichment: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    routing_reason: Mapped[str | None] = mapped_column(Text)
    batch_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("batches.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class LeadEvent(Base):
    """Audit trace: one row per pipeline step for a lead."""

    __tablename__ = "lead_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("leads.id", ondelete="CASCADE"), index=True
    )
    step: Mapped[str] = mapped_column(String(30))  # received, extract, enrich, route, ...
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Batch(Base):
    """One uploaded CSV file."""

    __tablename__ = "batches"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    filename: Mapped[str] = mapped_column(String(255))
    total_rows: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20), default=BatchStatus.PROCESSING)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class BatchRow(Base):
    """One line of a CSV file, saved before processing so batches can resume."""

    __tablename__ = "batch_rows"
    __table_args__ = (
        UniqueConstraint("batch_id", "row_number"),
        Index("ix_batch_rows_batch_id_status", "batch_id", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    batch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("batches.id", ondelete="CASCADE"))
    row_number: Mapped[int] = mapped_column(Integer)
    # Nullable on purpose: malformed rows are still recorded, then marked INVALID.
    source: Mapped[str | None] = mapped_column(String(20))
    raw_text: Mapped[str | None] = mapped_column(Text)
    external_id: Mapped[str | None] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(20), default=RowStatus.PENDING)
    error: Mapped[str | None] = mapped_column(Text)
    # When a worker tick claimed this row (to detect rows stuck in PROCESSING).
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # How many times a tick has tried this row (gives up after a limit).
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    lead_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("leads.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class WebhookDelivery(Base):
    """One attempt to POST a lead to the outbound webhook URL."""

    __tablename__ = "webhook_deliveries"
    __table_args__ = (
        # Safety net: one lead can never have two rows with the same attempt number.
        Index("uq_webhook_deliveries_lead_attempt", "lead_id", "attempt", unique=True),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("leads.id", ondelete="CASCADE"), index=True
    )
    url: Mapped[str] = mapped_column(Text)
    attempt: Mapped[int] = mapped_column(Integer, default=1)  # 1 = automatic, 2+ = retries
    success: Mapped[bool] = mapped_column(default=False)
    status_code: Mapped[int | None] = mapped_column(Integer)
    response_snippet: Mapped[str | None] = mapped_column(Text)  # first ~500 chars
    error: Mapped[str | None] = mapped_column(Text)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Setting(Base):
    """Key/value settings changed from the UI, e.g. outbound_webhook_url."""

    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
