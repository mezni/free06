from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from ticket_classifier.apps.admin_ops_app import AdminOpsController
from ticket_classifier.correction_memory import CorrectionMemoryStore
from ticket_classifier.db.models import Base
from ticket_classifier.db.repository import PersistenceRepository
from ticket_classifier.memory_stores import CustomerMemoryStore, ThreadMemoryStore
from ticket_classifier.schemas import TicketCategory, TicketPriority


def _session() -> Session:
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    return factory()


class TestAdminOpsMemoryConfigAndUsers:
    def test_delete_on_request_removes_memory_and_appears_in_audit_log(self) -> None:
        with _session() as session:
            repo = PersistenceRepository(session)
            t_store = ThreadMemoryStore()
            c_store = CustomerMemoryStore()
            cor_store = CorrectionMemoryStore()
            ctrl = AdminOpsController(
                repo=repo,
                thread_store=t_store,
                customer_store=c_store,
                correction_store=cor_store,
            )

            t_store.put_turn(
                tenant_id="tenant-alpha",
                thread_id="th-99",
                content="Sensitive conversation turn",
            )
            c_store.upsert_fact(
                tenant_id="tenant-alpha",
                customer_id="cust-99",
                fact_key="plan",
                content="Business Pro",
            )
            cor_store.record_approved_correction(
                tenant_id="tenant-alpha",
                correction_id="cor-99",
                ticket_excerpt="billing invoice issue",
                category=TicketCategory.BILLING,
                priority=TicketPriority.HIGH,
                status="approved",
            )

            report = ctrl.delete_on_request(
                tenant_id="tenant-alpha",
                actor_id="admin-dpo",
                thread_id="th-99",
                customer_id="cust-99",
                reason="gdpr_erasure_request",
            )
            assert report.deleted_thread_items == 1
            assert report.deleted_customer_items == 1
            assert t_store.get_turns(tenant_id="tenant-alpha", thread_id="th-99") == []
            assert c_store.get_facts(tenant_id="tenant-alpha", customer_id="cust-99") == []

            logs = repo.list_audit_logs(tenant_id="tenant-alpha")
            assert any(log.event_type == "delete_on_request.executed" for log in logs)
            del_log = next(log for log in logs if log.event_type == "delete_on_request.executed")
            assert del_log.actor_id == "admin-dpo"
            assert del_log.details["reason"] == "gdpr_erasure_request"
            assert del_log.details["customer_id"] == "cust-99"

    def test_config_and_user_role_updates_are_tenant_scoped_and_audited(self) -> None:
        with _session() as session:
            repo = PersistenceRepository(session)
            ctrl = AdminOpsController(
                repo=repo,
                thread_store=ThreadMemoryStore(),
                customer_store=CustomerMemoryStore(),
                correction_store=CorrectionMemoryStore(),
            )

            cfg = ctrl.update_retention_and_config(
                tenant_id="tenant-alpha",
                actor_id="admin-1",
                retention_days=30,
                thread_ttl_s=900.0,
                customer_ttl_s=43200.0,
                memory_max_tokens=128,
                llm_timeout_ms=1100.0,
            )
            assert cfg.retention_days == 30
            assert cfg.llm_timeout_ms == 1100.0

            role_rec = ctrl.assign_user_role(
                tenant_id="tenant-alpha",
                actor_id="admin-1",
                user_id="alice@tenant-alpha.io",
                role="reviewer",
            )
            assert role_rec.role == "reviewer"
            assert len(ctrl.ops_store.list_users("tenant-alpha")) == 1
            assert ctrl.ops_store.list_users("tenant-beta") == []

            with pytest.raises(ValueError):
                ctrl.assign_user_role(
                    tenant_id="tenant-alpha",
                    actor_id="admin-1",
                    user_id="bob@tenant-alpha.io",
                    role="super_god_mode",
                )

            logs = repo.list_audit_logs(tenant_id="tenant-alpha")
            assert [log.event_type for log in logs] == [
                "config.updated",
                "user.role_assigned",
            ]
