from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


class Base(DeclarativeBase):
    """Declarative base for AI Ticket Classifier v3.2 persistence models."""


class TicketRecord(Base):
    """Persisted incoming support ticket scoped to a tenant."""

    __tablename__ = "tickets"
    __table_args__ = (
        UniqueConstraint("tenant_id", "ticket_id", name="uq_tickets_tenant_ticket_id"),
        Index("ix_tickets_tenant_customer", "tenant_id", "customer_id"),
        Index("ix_tickets_tenant_created_at", "tenant_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: _new_id("tkt"))
    tenant_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    ticket_id: Mapped[str] = mapped_column(String(128), nullable=False)
    customer_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    subject: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    body: Mapped[str] = mapped_column(Text, nullable=False)
    preprocessed_text: Mapped[str] = mapped_column(Text, nullable=False)
    order_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    language: Mapped[str] = mapped_column(String(16), nullable=False, default="en")
    had_pii: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    classifications: Mapped[list[ClassificationRecord]] = relationship(
        back_populates="ticket",
        cascade="all, delete-orphan",
    )


class ClassificationRecord(Base):
    """Persisted classification result and version provenance for a ticket."""

    __tablename__ = "classifications"
    __table_args__ = (
        Index("ix_classifications_tenant_ticket", "tenant_id", "ticket_record_id"),
        Index("ix_classifications_tenant_review", "tenant_id", "needs_human_review"),
        Index("ix_classifications_tenant_created", "tenant_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: _new_id("cls"))
    tenant_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    ticket_record_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("tickets.id", ondelete="CASCADE"),
        nullable=False,
    )
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    priority: Mapped[str] = mapped_column(String(32), nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    order_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    language: Mapped[str] = mapped_column(String(16), nullable=False)
    needs_order_lookup: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    needs_human_review: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    assumptions: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    fallback_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False)
    model_version: Mapped[str] = mapped_column(String(128), nullable=False)
    schema_version: Mapped[str] = mapped_column(String(32), nullable=False)
    policy_version: Mapped[str] = mapped_column(String(128), nullable=False)
    latency_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    ticket: Mapped[TicketRecord] = relationship(back_populates="classifications")
    corrections: Mapped[list[CorrectionRecord]] = relationship(
        back_populates="classification",
        cascade="all, delete-orphan",
    )


class CorrectionRecord(Base):
    """Human-in-the-loop label/priority correction tied to a classification and tenant."""

    __tablename__ = "corrections"
    __table_args__ = (
        Index("ix_corrections_tenant_status", "tenant_id", "status"),
        Index("ix_corrections_tenant_classification", "tenant_id", "classification_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: _new_id("cor"))
    tenant_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    classification_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("classifications.id", ondelete="CASCADE"),
        nullable=False,
    )
    corrected_category: Mapped[str] = mapped_column(String(32), nullable=False)
    corrected_priority: Mapped[str] = mapped_column(String(32), nullable=False)
    reviewer_id: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    approved_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )

    classification: Mapped[ClassificationRecord] = relationship(back_populates="corrections")


class AuditLogRecord(Base):
    """Tenant-scoped audit trail for classifications, corrections, and administrative events."""

    __tablename__ = "audit_logs"
    __table_args__ = (
        Index("ix_audit_logs_tenant_event_type", "tenant_id", "event_type"),
        Index("ix_audit_logs_tenant_created", "tenant_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: _new_id("aud"))
    tenant_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    actor_id: Mapped[str] = mapped_column(String(128), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(128), nullable=False)
    sequence_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    details: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )


POSTGRES_RLS_STATEMENTS: tuple[str, ...] = (
    "ALTER TABLE tickets ENABLE ROW LEVEL SECURITY;",
    "ALTER TABLE classifications ENABLE ROW LEVEL SECURITY;",
    "ALTER TABLE corrections ENABLE ROW LEVEL SECURITY;",
    "ALTER TABLE audit_logs ENABLE ROW LEVEL SECURITY;",
    """
    CREATE POLICY tenant_isolation_tickets ON tickets
      USING (tenant_id = current_setting('app.current_tenant_id', true))
      WITH CHECK (tenant_id = current_setting('app.current_tenant_id', true));
    """,
    """
    CREATE POLICY tenant_isolation_classifications ON classifications
      USING (tenant_id = current_setting('app.current_tenant_id', true))
      WITH CHECK (tenant_id = current_setting('app.current_tenant_id', true));
    """,
    """
    CREATE POLICY tenant_isolation_corrections ON corrections
      USING (tenant_id = current_setting('app.current_tenant_id', true))
      WITH CHECK (tenant_id = current_setting('app.current_tenant_id', true));
    """,
    """
    CREATE POLICY tenant_isolation_audit_logs ON audit_logs
      USING (tenant_id = current_setting('app.current_tenant_id', true))
      WITH CHECK (tenant_id = current_setting('app.current_tenant_id', true));
    """,
)
