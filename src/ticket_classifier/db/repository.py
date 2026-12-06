from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ticket_classifier.db.models import (
    AuditLogRecord,
    ClassificationRecord,
    CorrectionRecord,
    TicketRecord,
)
from ticket_classifier.preprocess.pipeline import PreprocessResult
from ticket_classifier.schemas import Classification, TicketCategory, TicketIn, TicketPriority


class TenantAccessError(PermissionError):
    """Raised when an operation attempts to cross tenant boundaries."""


class PersistenceRepository:
    """
    Tenant-isolated repository for tickets, classifications, corrections, and audit logs.
    Every query and write explicitly filters and stamps tenant_id.
    """

    def __init__(self, session: Session) -> None:
        self._session = session

    def record_classification(
        self,
        *,
        tenant_id: str,
        ticket: TicketIn,
        preprocessed: PreprocessResult,
        classification: Classification,
        actor_id: str = "system:classifier",
        latency_ms: float | None = None,
    ) -> tuple[TicketRecord, ClassificationRecord]:
        clean_tenant = self._require_tenant(tenant_id)

        ticket_rec = self._session.scalar(
            select(TicketRecord).where(
                TicketRecord.tenant_id == clean_tenant,
                TicketRecord.ticket_id == ticket.ticket_id,
            )
        )
        if ticket_rec is None:
            ticket_rec = TicketRecord(
                tenant_id=clean_tenant,
                ticket_id=ticket.ticket_id,
                customer_id=ticket.customer_id,
                subject=ticket.subject,
                body=ticket.body,
                preprocessed_text=preprocessed.preprocessed_text,
                order_id=preprocessed.order_id,
                language=preprocessed.language,
                had_pii=preprocessed.had_pii,
            )
            self._session.add(ticket_rec)
            self._session.flush()

        cls_rec = ClassificationRecord(
            tenant_id=clean_tenant,
            ticket_record_id=ticket_rec.id,
            category=classification.category.value,
            priority=classification.priority.value,
            confidence=classification.confidence,
            order_id=classification.order_id,
            language=classification.language,
            needs_order_lookup=classification.needs_order_lookup,
            needs_human_review=classification.needs_human_review,
            assumptions=list(classification.assumptions),
            source=classification.source.value,
            fallback_reason=(
                classification.fallback_reason.value if classification.fallback_reason else None
            ),
            prompt_version=classification.prompt_version,
            model_version=classification.model_version,
            schema_version=classification.schema_version,
            policy_version=classification.policy_version,
            latency_ms=latency_ms,
        )
        self._session.add(cls_rec)
        self._session.flush()

        self.append_audit_log(
            tenant_id=clean_tenant,
            actor_id=actor_id,
            event_type="classification.recorded",
            entity_type="classification",
            entity_id=cls_rec.id,
            details={
                "ticket_id": ticket.ticket_id,
                "category": classification.category.value,
                "source": classification.source.value,
                "needs_human_review": classification.needs_human_review,
            },
        )
        self._session.flush()
        return ticket_rec, cls_rec

    def get_ticket_with_latest_classification(
        self,
        *,
        tenant_id: str,
        ticket_id: str,
    ) -> tuple[TicketRecord, ClassificationRecord | None] | None:
        clean_tenant = self._require_tenant(tenant_id)
        ticket_rec = self._session.scalar(
            select(TicketRecord).where(
                TicketRecord.tenant_id == clean_tenant,
                TicketRecord.ticket_id == ticket_id,
            )
        )
        if ticket_rec is None:
            return None

        latest_cls = self._session.scalar(
            select(ClassificationRecord)
            .where(
                ClassificationRecord.tenant_id == clean_tenant,
                ClassificationRecord.ticket_record_id == ticket_rec.id,
            )
            .order_by(ClassificationRecord.created_at.desc(), ClassificationRecord.id.desc())
        )
        return ticket_rec, latest_cls

    def list_tickets_for_tenant(
        self,
        *,
        tenant_id: str,
        customer_id: str | None = None,
        limit: int = 50,
    ) -> list[TicketRecord]:
        clean_tenant = self._require_tenant(tenant_id)
        stmt = select(TicketRecord).where(TicketRecord.tenant_id == clean_tenant)
        if customer_id is not None:
            stmt = stmt.where(TicketRecord.customer_id == customer_id)
        stmt = stmt.order_by(TicketRecord.created_at.desc(), TicketRecord.id.desc()).limit(limit)
        return list(self._session.scalars(stmt).all())

    def submit_correction(
        self,
        *,
        tenant_id: str,
        classification_id: str,
        corrected_category: TicketCategory,
        corrected_priority: TicketPriority,
        reviewer_id: str,
        notes: str | None = None,
    ) -> CorrectionRecord:
        clean_tenant = self._require_tenant(tenant_id)
        cls_rec = self._session.scalar(
            select(ClassificationRecord).where(
                ClassificationRecord.tenant_id == clean_tenant,
                ClassificationRecord.id == classification_id,
            )
        )
        if cls_rec is None:
            raise TenantAccessError(
                f"Classification '{classification_id}' not found in tenant '{clean_tenant}'."
            )

        correction = CorrectionRecord(
            tenant_id=clean_tenant,
            classification_id=cls_rec.id,
            corrected_category=corrected_category.value,
            corrected_priority=corrected_priority.value,
            reviewer_id=reviewer_id,
            status="pending",
            notes=notes,
        )
        self._session.add(correction)
        self._session.flush()

        self.append_audit_log(
            tenant_id=clean_tenant,
            actor_id=reviewer_id,
            event_type="correction.submitted",
            entity_type="correction",
            entity_id=correction.id,
            details={
                "classification_id": cls_rec.id,
                "corrected_category": corrected_category.value,
                "corrected_priority": corrected_priority.value,
                "status": "pending",
            },
        )
        self._session.flush()
        return correction

    def approve_correction(
        self,
        *,
        tenant_id: str,
        correction_id: str,
        approver_id: str,
    ) -> CorrectionRecord:
        clean_tenant = self._require_tenant(tenant_id)
        correction = self._session.scalar(
            select(CorrectionRecord).where(
                CorrectionRecord.tenant_id == clean_tenant,
                CorrectionRecord.id == correction_id,
            )
        )
        if correction is None:
            raise TenantAccessError(
                f"Correction '{correction_id}' not found in tenant '{clean_tenant}'."
            )

        correction.status = "approved"
        correction.approved_by = approver_id
        correction.updated_at = datetime.now(UTC)
        self._session.flush()

        self.append_audit_log(
            tenant_id=clean_tenant,
            actor_id=approver_id,
            event_type="correction.approved",
            entity_type="correction",
            entity_id=correction.id,
            details={
                "classification_id": correction.classification_id,
                "corrected_category": correction.corrected_category,
                "status": "approved",
            },
        )
        self._session.flush()
        return correction

    def append_audit_log(
        self,
        *,
        tenant_id: str,
        actor_id: str,
        event_type: str,
        entity_type: str,
        entity_id: str,
        details: dict[str, Any] | None = None,
    ) -> AuditLogRecord:
        clean_tenant = self._require_tenant(tenant_id)
        current_max = self._session.scalar(
            select(func.max(AuditLogRecord.sequence_no)).where(
                AuditLogRecord.tenant_id == clean_tenant
            )
        )
        next_seq = int(current_max or 0) + 1
        entry = AuditLogRecord(
            tenant_id=clean_tenant,
            actor_id=actor_id,
            event_type=event_type,
            entity_type=entity_type,
            entity_id=entity_id,
            sequence_no=next_seq,
            details=dict(details or {}),
        )
        self._session.add(entry)
        self._session.flush()
        return entry

    def list_audit_logs(
        self,
        *,
        tenant_id: str,
        entity_id: str | None = None,
        limit: int = 100,
    ) -> list[AuditLogRecord]:
        clean_tenant = self._require_tenant(tenant_id)
        stmt = select(AuditLogRecord).where(AuditLogRecord.tenant_id == clean_tenant)
        if entity_id is not None:
            stmt = stmt.where(AuditLogRecord.entity_id == entity_id)
        stmt = stmt.order_by(AuditLogRecord.sequence_no.asc()).limit(limit)
        return list(self._session.scalars(stmt).all())

    @staticmethod
    def _require_tenant(tenant_id: str) -> str:
        cleaned = (tenant_id or "").strip()
        if not cleaned:
            raise ValueError("tenant_id must be a non-empty string.")
        return cleaned
