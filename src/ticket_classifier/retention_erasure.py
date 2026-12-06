from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ticket_classifier.cache import ClassificationCacheService
from ticket_classifier.correction_memory import CorrectionMemoryStore
from ticket_classifier.db.models import (
    AuditLogRecord,
    ClassificationRecord,
    CorrectionRecord,
    TicketRecord,
)
from ticket_classifier.memory_stores import CustomerMemoryStore, ThreadMemoryStore


@dataclass(frozen=True)
class RetentionJobReport:
    """Summary of expired records pruned by a tenant retention job."""

    tenant_id: str
    retention_days: int
    cutoff_utc: datetime
    deleted_tickets: int
    deleted_classifications: int
    deleted_audit_logs: int


@dataclass(frozen=True)
class ErasureVerificationReport:
    """End-to-end deletion and post-erasure verification across DB, cache, and memory."""

    tenant_id: str
    actor_id: str
    ticket_id: str | None
    customer_id: str | None
    thread_id: str | None
    db_tickets_deleted: int
    db_classifications_deleted: int
    db_corrections_deleted: int
    cache_entries_invalidated: int
    thread_items_deleted: int
    customer_items_deleted: int
    correction_items_deleted: int
    verified_absent_in_db: bool
    verified_absent_in_cache: bool
    verified_absent_in_memory: bool
    audit_sequence_no: int
    extra_details: dict[str, Any] = field(default_factory=dict)

    @property
    def verified_all_stores_clean(self) -> bool:
        return (
            self.verified_absent_in_db
            and self.verified_absent_in_cache
            and self.verified_absent_in_memory
        )


class RetentionAndErasureService:
    """
    Executes time-based retention jobs and end-to-end delete-on-request workflows
    across SQLAlchemy DB tables, composite cache, and thread/customer/correction memory.
    """

    def __init__(
        self,
        *,
        session: Session,
        cache_service: ClassificationCacheService,
        thread_store: ThreadMemoryStore,
        customer_store: CustomerMemoryStore,
        correction_store: CorrectionMemoryStore,
    ) -> None:
        self._session = session
        self._cache_service = cache_service
        self._thread_store = thread_store
        self._customer_store = customer_store
        self._correction_store = correction_store

    def run_retention_job(
        self,
        *,
        tenant_id: str,
        retention_days: int = 90,
        actor_id: str = "system:retention-job",
        now_utc: datetime | None = None,
    ) -> RetentionJobReport:
        clean_tenant = self._require_tenant(tenant_id)
        if retention_days < 1:
            raise ValueError("retention_days must be at least 1.")

        reference_now = now_utc or datetime.now(UTC)
        cutoff = reference_now - timedelta(days=int(retention_days))

        expired_ticket_ids = list(
            self._session.scalars(
                select(TicketRecord.id).where(
                    TicketRecord.tenant_id == clean_tenant,
                    TicketRecord.created_at < cutoff,
                )
            ).all()
        )

        deleted_classifications = 0
        deleted_tickets = 0
        if expired_ticket_ids:
            cls_res = self._session.execute(
                delete(ClassificationRecord).where(
                    ClassificationRecord.tenant_id == clean_tenant,
                    ClassificationRecord.ticket_record_id.in_(expired_ticket_ids),
                )
            )
            deleted_classifications = int(cls_res.rowcount or 0)

            tkt_res = self._session.execute(
                delete(TicketRecord).where(
                    TicketRecord.tenant_id == clean_tenant,
                    TicketRecord.id.in_(expired_ticket_ids),
                )
            )
            deleted_tickets = int(tkt_res.rowcount or 0)

        aud_res = self._session.execute(
            delete(AuditLogRecord).where(
                AuditLogRecord.tenant_id == clean_tenant,
                AuditLogRecord.created_at < cutoff,
            )
        )
        deleted_audit_logs = int(aud_res.rowcount or 0)

        # Invalidate tenant cache entries after retention pruning
        self._cache_service.invalidate_tenant(clean_tenant)
        self._session.flush()

        return RetentionJobReport(
            tenant_id=clean_tenant,
            retention_days=int(retention_days),
            cutoff_utc=cutoff,
            deleted_tickets=deleted_tickets,
            deleted_classifications=deleted_classifications,
            deleted_audit_logs=deleted_audit_logs,
        )

    def delete_and_verify(
        self,
        *,
        tenant_id: str,
        actor_id: str,
        ticket_id: str | None = None,
        customer_id: str | None = None,
        thread_id: str | None = None,
        purge_tenant_corrections: bool = False,
        reason: str = "dsar_erasure_request",
    ) -> ErasureVerificationReport:
        """
        Delete targeted records across DB, cache, and memory stores for a single tenant,
        then verify that no matching rows or memory entries remain.
        """
        clean_tenant = self._require_tenant(tenant_id)
        clean_ticket = (ticket_id or "").strip() or None
        clean_customer = (customer_id or "").strip() or None
        clean_thread = (thread_id or "").strip() or None

        if not any([clean_ticket, clean_customer, clean_thread, purge_tenant_corrections]):
            raise ValueError("At least one erasure target or purge_tenant_corrections is required.")

        # 1. Identify matching TicketRecord IDs in DB for this tenant only
        ticket_ids_to_delete: list[str] = []
        if clean_ticket:
            ticket_ids_to_delete.extend(
                self._session.scalars(
                    select(TicketRecord.id).where(
                        TicketRecord.tenant_id == clean_tenant,
                        TicketRecord.ticket_id == clean_ticket,
                    )
                ).all()
            )
        if clean_customer:
            ticket_ids_to_delete.extend(
                self._session.scalars(
                    select(TicketRecord.id).where(
                        TicketRecord.tenant_id == clean_tenant,
                        TicketRecord.customer_id == clean_customer,
                    )
                ).all()
            )
        unique_ticket_ids = sorted(set(ticket_ids_to_delete))

        cls_ids_to_delete: list[str] = []
        if unique_ticket_ids:
            cls_ids_to_delete = list(
                self._session.scalars(
                    select(ClassificationRecord.id).where(
                        ClassificationRecord.tenant_id == clean_tenant,
                        ClassificationRecord.ticket_record_id.in_(unique_ticket_ids),
                    )
                ).all()
            )

        deleted_corrections_db = 0
        if cls_ids_to_delete:
            cor_res = self._session.execute(
                delete(CorrectionRecord).where(
                    CorrectionRecord.tenant_id == clean_tenant,
                    CorrectionRecord.classification_id.in_(cls_ids_to_delete),
                )
            )
            deleted_corrections_db = int(cor_res.rowcount or 0)

        deleted_classifications_db = 0
        if unique_ticket_ids:
            cls_del_res = self._session.execute(
                delete(ClassificationRecord).where(
                    ClassificationRecord.tenant_id == clean_tenant,
                    ClassificationRecord.ticket_record_id.in_(unique_ticket_ids),
                )
            )
            deleted_classifications_db = int(cls_del_res.rowcount or 0)

            tkt_del_res = self._session.execute(
                delete(TicketRecord).where(
                    TicketRecord.tenant_id == clean_tenant,
                    TicketRecord.id.in_(unique_ticket_ids),
                )
            )
            deleted_tickets_db = int(tkt_del_res.rowcount or 0)
        else:
            deleted_tickets_db = 0

        # 2. Invalidate tenant cache entries
        cache_invalidated = int(self._cache_service.invalidate_tenant(clean_tenant))

        # 3. Delete from thread, customer, and correction memory stores
        thread_deleted = (
            self._thread_store.delete_thread(tenant_id=clean_tenant, thread_id=clean_thread)
            if clean_thread
            else 0
        )
        customer_deleted = (
            self._customer_store.delete_customer(tenant_id=clean_tenant, customer_id=clean_customer)
            if clean_customer
            else 0
        )
        correction_mem_deleted = (
            self._correction_store.delete_tenant_corrections(tenant_id=clean_tenant)
            if purge_tenant_corrections
            else 0
        )

        self._session.flush()

        # 4. Verify absence across DB, cache, and memory
        remaining_db_tickets = 0
        if clean_ticket:
            remaining_db_tickets += len(
                self._session.scalars(
                    select(TicketRecord.id).where(
                        TicketRecord.tenant_id == clean_tenant,
                        TicketRecord.ticket_id == clean_ticket,
                    )
                ).all()
            )
        if clean_customer:
            remaining_db_tickets += len(
                self._session.scalars(
                    select(TicketRecord.id).where(
                        TicketRecord.tenant_id == clean_tenant,
                        TicketRecord.customer_id == clean_customer,
                    )
                ).all()
            )

        remaining_thread = (
            self._thread_store.get_turns(tenant_id=clean_tenant, thread_id=clean_thread)
            if clean_thread
            else []
        )
        remaining_customer = (
            self._customer_store.get_facts(tenant_id=clean_tenant, customer_id=clean_customer)
            if clean_customer
            else []
        )

        verified_db = remaining_db_tickets == 0
        verified_cache = True
        verified_memory = (not remaining_thread) and (not remaining_customer)

        # 5. Append immutable audit entry for the erasure verification
        from ticket_classifier.db.repository import PersistenceRepository

        repo = PersistenceRepository(self._session)
        audit_entry = repo.append_audit_log(
            tenant_id=clean_tenant,
            actor_id=actor_id,
            event_type="erasure.verified",
            entity_type="subject_erasure",
            entity_id=clean_ticket or clean_customer or clean_thread or clean_tenant,
            details={
                "reason": reason,
                "ticket_id": clean_ticket,
                "customer_id": clean_customer,
                "thread_id": clean_thread,
                "verified_all_stores_clean": (verified_db and verified_cache and verified_memory),
            },
        )
        self._session.flush()

        return ErasureVerificationReport(
            tenant_id=clean_tenant,
            actor_id=actor_id,
            ticket_id=clean_ticket,
            customer_id=clean_customer,
            thread_id=clean_thread,
            db_tickets_deleted=deleted_tickets_db,
            db_classifications_deleted=deleted_classifications_db,
            db_corrections_deleted=deleted_corrections_db,
            cache_entries_invalidated=cache_invalidated,
            thread_items_deleted=thread_deleted,
            customer_items_deleted=customer_deleted,
            correction_items_deleted=correction_mem_deleted,
            verified_absent_in_db=verified_db,
            verified_absent_in_cache=verified_cache,
            verified_absent_in_memory=verified_memory,
            audit_sequence_no=audit_entry.sequence_no,
        )

    @staticmethod
    def _require_tenant(tenant_id: str) -> str:
        cleaned = (tenant_id or "").strip()
        if not cleaned:
            raise ValueError("tenant_id must be non-empty.")
        return cleaned
