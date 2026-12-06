from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from ticket_classifier.cache import (
    CacheKeyComponents,
    ClassificationCacheService,
    InMemoryCompositeCache,
)
from ticket_classifier.correction_memory import CorrectionMemoryStore
from ticket_classifier.db.models import Base
from ticket_classifier.db.repository import PersistenceRepository
from ticket_classifier.memory_stores import CustomerMemoryStore, ThreadMemoryStore
from ticket_classifier.preprocess.pipeline import preprocess_ticket
from ticket_classifier.retention_erasure import RetentionAndErasureService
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


def _sample_cls(cat: TicketCategory = TicketCategory.BILLING) -> Classification:
    return Classification(
        category=cat,
        priority=TicketPriority.NORMAL,
        confidence=0.9,
        order_id=None,
        language="en",
        needs_order_lookup=False,
        needs_human_review=False,
        assumptions=[],
        source=ClassificationSource.LLM,
        fallback_reason=None,
        prompt_version="v1.0.0",
        model_version="claude-sonnet-4-5",
        schema_version="3.2.0",
        policy_version="pol-v1:1234",
    )


class TestRetentionJobsAndEndToEndErasure:
    def test_retention_job_prunes_expired_records_and_keeps_recent_ones(self) -> None:
        with _session() as session:
            repo = PersistenceRepository(session)
            cache_svc = ClassificationCacheService(InMemoryCompositeCache(default_ttl_s=600.0))
            t_store = ThreadMemoryStore()
            c_store = CustomerMemoryStore()
            cor_store = CorrectionMemoryStore()

            old_ticket = TicketIn(ticket_id="t-old", body="Old ticket")
            new_ticket = TicketIn(ticket_id="t-new", body="Recent ticket")

            old_t_rec, _ = repo.record_classification(
                tenant_id="tenant-a",
                ticket=old_ticket,
                preprocessed=preprocess_ticket(old_ticket),
                classification=_sample_cls(),
            )
            new_t_rec, _ = repo.record_classification(
                tenant_id="tenant-a",
                ticket=new_ticket,
                preprocessed=preprocess_ticket(new_ticket),
                classification=_sample_cls(),
            )

            now = datetime.now(UTC)
            old_t_rec.created_at = now - timedelta(days=120)
            new_t_rec.created_at = now - timedelta(days=5)
            session.flush()

            svc = RetentionAndErasureService(
                session=session,
                cache_service=cache_svc,
                thread_store=t_store,
                customer_store=c_store,
                correction_store=cor_store,
            )
            report = svc.run_retention_job(
                tenant_id="tenant-a",
                retention_days=90,
                now_utc=now,
            )
            assert report.deleted_tickets == 1
            assert report.deleted_classifications == 1
            assert (
                repo.get_ticket_with_latest_classification(tenant_id="tenant-a", ticket_id="t-old")
                is None
            )
            assert (
                repo.get_ticket_with_latest_classification(tenant_id="tenant-a", ticket_id="t-new")
                is not None
            )

    def test_e2e_delete_on_request_cleans_db_cache_and_memory_without_touching_other_tenants(
        self,
    ) -> None:
        with _session() as session:
            repo = PersistenceRepository(session)
            cache_svc = ClassificationCacheService(InMemoryCompositeCache(default_ttl_s=600.0))
            t_store = ThreadMemoryStore()
            c_store = CustomerMemoryStore()
            cor_store = CorrectionMemoryStore()

            target_ticket = TicketIn(
                ticket_id="t-erasure-1",
                customer_id="cust-erasure-1",
                body="Delete my personal ticket data",
            )
            other_tenant_ticket = TicketIn(
                ticket_id="t-erasure-1",
                customer_id="cust-erasure-1",
                body="Other tenant ticket with same IDs",
            )

            _, cls_a = repo.record_classification(
                tenant_id="tenant-alpha",
                ticket=target_ticket,
                preprocessed=preprocess_ticket(target_ticket),
                classification=_sample_cls(TicketCategory.ACCOUNT),
            )
            repo.record_classification(
                tenant_id="tenant-beta",
                ticket=other_tenant_ticket,
                preprocessed=preprocess_ticket(other_tenant_ticket),
                classification=_sample_cls(TicketCategory.BILLING),
            )

            cache_svc.store(
                CacheKeyComponents(
                    tenant_id="tenant-alpha",
                    preprocessed_text=target_ticket.body,
                    prompt_hash="v1.0.0",
                    rules_version="rules-v1",
                    schema_version="3.2.0",
                    memory_hash="none",
                ),
                _sample_cls(TicketCategory.ACCOUNT),
            )
            t_store.put_turn(
                tenant_id="tenant-alpha", thread_id="th-erasure-1", content="Private turn"
            )
            c_store.upsert_fact(
                tenant_id="tenant-alpha",
                customer_id="cust-erasure-1",
                fact_key="email",
                content="user@example.com",
            )
            t_store.put_turn(tenant_id="tenant-beta", thread_id="th-erasure-1", content="Beta turn")

            svc = RetentionAndErasureService(
                session=session,
                cache_service=cache_svc,
                thread_store=t_store,
                customer_store=c_store,
                correction_store=cor_store,
            )
            ver = svc.delete_and_verify(
                tenant_id="tenant-alpha",
                actor_id="dpo-1",
                ticket_id="t-erasure-1",
                customer_id="cust-erasure-1",
                thread_id="th-erasure-1",
                reason="gdpr_article_17",
            )

            assert ver.verified_all_stores_clean is True
            assert ver.db_tickets_deleted == 1
            assert ver.db_classifications_deleted == 1
            assert ver.thread_items_deleted == 1
            assert ver.customer_items_deleted == 1
            assert cls_a.id is not None

            assert (
                repo.get_ticket_with_latest_classification(
                    tenant_id="tenant-alpha", ticket_id="t-erasure-1"
                )
                is None
            )
            assert t_store.get_turns(tenant_id="tenant-alpha", thread_id="th-erasure-1") == []
            assert c_store.get_facts(tenant_id="tenant-alpha", customer_id="cust-erasure-1") == []

            # Tenant beta data remains intact
            assert (
                repo.get_ticket_with_latest_classification(
                    tenant_id="tenant-beta", ticket_id="t-erasure-1"
                )
                is not None
            )
            assert t_store.get_turns(tenant_id="tenant-beta", thread_id="th-erasure-1") == [
                "Beta turn"
            ]

            logs = repo.list_audit_logs(tenant_id="tenant-alpha")
            assert any(entry.event_type == "erasure.verified" for entry in logs)
