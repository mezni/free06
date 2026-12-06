from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from ticket_classifier.apps.admin_review_app import (
    approve_pending_correction,
    create_and_approve_correction,
    get_corrections_audit_trail,
    list_pending_review_classifications,
)
from ticket_classifier.db.models import Base
from ticket_classifier.db.repository import PersistenceRepository, TenantAccessError
from ticket_classifier.preprocess.pipeline import preprocess_ticket
from ticket_classifier.schemas import (
    Classification,
    ClassificationSource,
    TicketCategory,
    TicketIn,
    TicketPriority,
)


def _session() -> Session:
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    return factory()


class TestAdminReviewAndCorrectionsWorkflow:
    def test_correction_moves_from_pending_to_approved_and_records_audit_trail(self) -> None:
        with _session() as session:
            repo = PersistenceRepository(session)
            ticket = TicketIn(
                ticket_id="t-rev-1",
                subject="Ambiguous charge",
                body="Not sure why balance changed",
            )
            prep = preprocess_ticket(ticket)
            cls = Classification(
                category=TicketCategory.OTHER,
                priority=TicketPriority.NORMAL,
                confidence=0.42,
                order_id=None,
                language="en",
                needs_order_lookup=False,
                needs_human_review=True,
                assumptions=[],
                source=ClassificationSource.LLM,
                fallback_reason=None,
                prompt_version="v1.0.0",
                model_version="claude-sonnet-4-5",
                schema_version="3.2.0",
                policy_version="pol-v1:1234",
            )
            _, cls_rec = repo.record_classification(
                tenant_id="tenant-alpha",
                ticket=ticket,
                preprocessed=prep,
                classification=cls,
            )

            flagged = list_pending_review_classifications(repo, tenant_id="tenant-alpha")
            assert [f.id for f in flagged] == [cls_rec.id]

            pending = repo.submit_correction(
                tenant_id="tenant-alpha",
                classification_id=cls_rec.id,
                corrected_category=TicketCategory.BILLING,
                corrected_priority=TicketPriority.HIGH,
                reviewer_id="rev-1",
                notes="Confirmed billing discrepancy",
            )
            assert pending.status == "pending"

            approved = approve_pending_correction(
                repo=repo,
                tenant_id="tenant-alpha",
                correction_id=pending.id,
                approver_id="lead-1",
            )
            assert approved.status == "approved"
            assert approved.approved_by == "lead-1"

            logs = get_corrections_audit_trail(repo, tenant_id="tenant-alpha")
            assert [log.event_type for log in logs] == [
                "classification.recorded",
                "correction.submitted",
                "correction.approved",
            ]

    def test_create_and_approve_helper_and_tenant_isolation(self) -> None:
        with _session() as session:
            repo = PersistenceRepository(session)
            ticket = TicketIn(ticket_id="t-rev-2", body="Refund status")
            prep = preprocess_ticket(ticket)
            cls = Classification(
                category=TicketCategory.OTHER,
                priority=TicketPriority.LOW,
                confidence=0.35,
                order_id=None,
                language="en",
                needs_order_lookup=False,
                needs_human_review=True,
                assumptions=[],
                source=ClassificationSource.LLM,
                fallback_reason=None,
                prompt_version="v1.0.0",
                model_version="claude-sonnet-4-5",
                schema_version="3.2.0",
                policy_version="pol-v1:1234",
            )
            _, cls_rec = repo.record_classification(
                tenant_id="tenant-alpha",
                ticket=ticket,
                preprocessed=prep,
                classification=cls,
            )

            approved = create_and_approve_correction(
                repo=repo,
                tenant_id="tenant-alpha",
                classification_id=cls_rec.id,
                corrected_category=TicketCategory.REFUND,
                corrected_priority=TicketPriority.NORMAL,
                reviewer_id="agent-9",
                approver_id="admin-9",
            )
            assert approved.status == "approved"

            with pytest.raises(TenantAccessError):
                approve_pending_correction(
                    repo=repo,
                    tenant_id="tenant-beta",
                    correction_id=approved.id,
                    approver_id="admin-beta",
                )
