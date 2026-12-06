from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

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


def _make_session() -> Session:
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    return factory()


def _sample_classification(
    *,
    category: TicketCategory = TicketCategory.SHIPPING,
    order_id: str | None = "ORD-42",
) -> Classification:
    return Classification(
        category=category,
        priority=TicketPriority.NORMAL,
        confidence=0.91,
        order_id=order_id,
        language="en",
        needs_order_lookup=bool(order_id),
        needs_human_review=False,
        assumptions=[],
        source=ClassificationSource.LLM,
        fallback_reason=None,
        prompt_version="v1.0.0",
        model_version="claude-sonnet-4-5",
        schema_version="3.2.0",
        policy_version="pol-v1:abc123",
    )


class TestPersistenceAndTenantIsolation:
    def test_stores_and_retrieves_ticket_classification_correction_and_audit_log(self) -> None:
        with _make_session() as session:
            repo = PersistenceRepository(session)
            ticket = TicketIn(
                ticket_id="t-100",
                customer_id="cust-1",
                subject="Late shipment",
                body="Where is my order ORD-42?",
                order_id="ORD-42",
            )
            prep = preprocess_ticket(ticket)
            cls_obj = _sample_classification()

            _, cls_rec = repo.record_classification(
                tenant_id="tenant-alpha",
                ticket=ticket,
                preprocessed=prep,
                classification=cls_obj,
                latency_ms=42.5,
            )
            session.commit()

            fetched = repo.get_ticket_with_latest_classification(
                tenant_id="tenant-alpha",
                ticket_id="t-100",
            )
            assert fetched is not None
            t_rec, c_rec = fetched
            assert t_rec.ticket_id == "t-100"
            assert c_rec is not None
            assert c_rec.category == "shipping"
            assert c_rec.prompt_version == "v1.0.0"

            correction = repo.submit_correction(
                tenant_id="tenant-alpha",
                classification_id=cls_rec.id,
                corrected_category=TicketCategory.REFUND,
                corrected_priority=TicketPriority.HIGH,
                reviewer_id="agent-1",
                notes="Customer asked for refund on late order",
            )
            assert correction.status == "pending"

            approved = repo.approve_correction(
                tenant_id="tenant-alpha",
                correction_id=correction.id,
                approver_id="lead-1",
            )
            assert approved.status == "approved"
            assert approved.approved_by == "lead-1"

            logs = repo.list_audit_logs(tenant_id="tenant-alpha")
            event_types = [entry.event_type for entry in logs]
            assert event_types == [
                "classification.recorded",
                "correction.submitted",
                "correction.approved",
            ]
            assert [entry.sequence_no for entry in logs] == [1, 2, 3]

    def test_strict_tenant_isolation_blocks_cross_tenant_reads_and_corrections(self) -> None:
        with _make_session() as session:
            repo = PersistenceRepository(session)
            ticket = TicketIn(ticket_id="t-shared-id", body="Account question")
            prep = preprocess_ticket(ticket)
            _, alpha_cls = repo.record_classification(
                tenant_id="tenant-alpha",
                ticket=ticket,
                preprocessed=prep,
                classification=_sample_classification(
                    category=TicketCategory.ACCOUNT, order_id=None
                ),
            )
            session.commit()

            # Tenant beta cannot see tenant alpha's ticket or audit log
            assert (
                repo.get_ticket_with_latest_classification(
                    tenant_id="tenant-beta", ticket_id="t-shared-id"
                )
                is None
            )
            assert repo.list_tickets_for_tenant(tenant_id="tenant-beta") == []
            assert repo.list_audit_logs(tenant_id="tenant-beta") == []

            # Tenant beta cannot submit a correction against tenant alpha's classification
            with pytest.raises(TenantAccessError):
                repo.submit_correction(
                    tenant_id="tenant-beta",
                    classification_id=alpha_cls.id,
                    corrected_category=TicketCategory.BILLING,
                    corrected_priority=TicketPriority.LOW,
                    reviewer_id="intruder",
                )
