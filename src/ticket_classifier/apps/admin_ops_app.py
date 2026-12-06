from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Protocol

from ticket_classifier.correction_memory import CorrectionMemoryStore
from ticket_classifier.db.repository import PersistenceRepository
from ticket_classifier.memory_stores import CustomerMemoryStore, ThreadMemoryStore


@dataclass
class TenantRuntimeConfig:
    """Tenant-scoped retention and operational settings."""

    tenant_id: str
    thread_ttl_s: float = 1800.0
    customer_ttl_s: float = 86400.0
    retention_days: int = 90
    memory_max_tokens: int = 256
    llm_timeout_ms: float = 1200.0


@dataclass
class TenantUserAssignment:
    """User role membership scoped to a tenant."""

    tenant_id: str
    user_id: str
    role: str
    active: bool = True


@dataclass
class DeleteOnRequestReport:
    """Result of executing a tenant-scoped delete-on-request across memory stores."""

    tenant_id: str
    actor_id: str
    thread_id: str | None
    customer_id: str | None
    deleted_thread_items: int
    deleted_customer_items: int
    deleted_correction_items: int
    audit_sequence_no: int

    @property
    def total_deleted(self) -> int:
        return (
            self.deleted_thread_items + self.deleted_customer_items + self.deleted_correction_items
        )


@dataclass
class AdminOpsStore:
    """In-memory / session state backing tenant configs and user role assignments."""

    configs: dict[str, TenantRuntimeConfig] = field(default_factory=dict)
    users_by_tenant: dict[str, dict[str, TenantUserAssignment]] = field(default_factory=dict)

    def get_config(self, tenant_id: str) -> TenantRuntimeConfig:
        clean_tenant = (tenant_id or "").strip() or "tenant-default"
        cfg = self.configs.get(clean_tenant)
        if cfg is None:
            cfg = TenantRuntimeConfig(tenant_id=clean_tenant)
            self.configs[clean_tenant] = cfg
        return cfg

    def list_users(self, tenant_id: str) -> list[TenantUserAssignment]:
        clean_tenant = (tenant_id or "").strip()
        if not clean_tenant:
            return []
        bucket = self.users_by_tenant.get(clean_tenant, {})
        return sorted(bucket.values(), key=lambda u: u.user_id)


class AdminOpsController:
    """
    Executes memory/retention actions, runtime config updates, user role changes,
    and delete-on-request operations while writing tenant-scoped audit logs.
    """

    def __init__(
        self,
        *,
        repo: PersistenceRepository,
        thread_store: ThreadMemoryStore,
        customer_store: CustomerMemoryStore,
        correction_store: CorrectionMemoryStore,
        ops_store: AdminOpsStore | None = None,
    ) -> None:
        self._repo = repo
        self._thread_store = thread_store
        self._customer_store = customer_store
        self._correction_store = correction_store
        self._ops_store = ops_store or AdminOpsStore()

    @property
    def ops_store(self) -> AdminOpsStore:
        return self._ops_store

    def delete_on_request(
        self,
        *,
        tenant_id: str,
        actor_id: str,
        thread_id: str | None = None,
        customer_id: str | None = None,
        purge_correction_memory: bool = False,
        reason: str = "user_deletion_request",
    ) -> DeleteOnRequestReport:
        clean_tenant = (tenant_id or "").strip()
        if not clean_tenant:
            raise ValueError("tenant_id must be non-empty.")

        deleted_threads = 0
        deleted_customers = 0
        deleted_corrections = 0

        if thread_id and thread_id.strip():
            deleted_threads = self._thread_store.delete_thread(
                tenant_id=clean_tenant,
                thread_id=thread_id.strip(),
            )

        if customer_id and customer_id.strip():
            deleted_customers = self._customer_store.delete_customer(
                tenant_id=clean_tenant,
                customer_id=customer_id.strip(),
            )

        if purge_correction_memory and (not thread_id and not customer_id):
            deleted_corrections = self._correction_store.delete_tenant_corrections(
                tenant_id=clean_tenant
            )

        audit_entry = self._repo.append_audit_log(
            tenant_id=clean_tenant,
            actor_id=actor_id,
            event_type="delete_on_request.executed",
            entity_type="memory_scope",
            entity_id=customer_id or thread_id or clean_tenant,
            details={
                "reason": reason,
                "thread_id": thread_id,
                "customer_id": customer_id,
                "deleted_thread_items": deleted_threads,
                "deleted_customer_items": deleted_customers,
                "deleted_correction_items": deleted_corrections,
            },
        )

        return DeleteOnRequestReport(
            tenant_id=clean_tenant,
            actor_id=actor_id,
            thread_id=thread_id,
            customer_id=customer_id,
            deleted_thread_items=deleted_threads,
            deleted_customer_items=deleted_customers,
            deleted_correction_items=deleted_corrections,
            audit_sequence_no=audit_entry.sequence_no,
        )

    def update_retention_and_config(
        self,
        *,
        tenant_id: str,
        actor_id: str,
        retention_days: int,
        thread_ttl_s: float,
        customer_ttl_s: float,
        memory_max_tokens: int,
        llm_timeout_ms: float,
    ) -> TenantRuntimeConfig:
        clean_tenant = (tenant_id or "").strip()
        if not clean_tenant:
            raise ValueError("tenant_id must be non-empty.")
        if retention_days < 1 or retention_days > 3650:
            raise ValueError("retention_days must be between 1 and 3650.")
        if llm_timeout_ms <= 0 or llm_timeout_ms > 1800.0:
            raise ValueError("llm_timeout_ms must be within (0, 1800.0].")

        cfg = TenantRuntimeConfig(
            tenant_id=clean_tenant,
            thread_ttl_s=float(thread_ttl_s),
            customer_ttl_s=float(customer_ttl_s),
            retention_days=int(retention_days),
            memory_max_tokens=int(memory_max_tokens),
            llm_timeout_ms=float(llm_timeout_ms),
        )
        self._ops_store.configs[clean_tenant] = cfg

        self._repo.append_audit_log(
            tenant_id=clean_tenant,
            actor_id=actor_id,
            event_type="config.updated",
            entity_type="tenant_config",
            entity_id=clean_tenant,
            details={
                "retention_days": cfg.retention_days,
                "thread_ttl_s": cfg.thread_ttl_s,
                "customer_ttl_s": cfg.customer_ttl_s,
                "memory_max_tokens": cfg.memory_max_tokens,
                "llm_timeout_ms": cfg.llm_timeout_ms,
            },
        )
        return cfg

    def assign_user_role(
        self,
        *,
        tenant_id: str,
        actor_id: str,
        user_id: str,
        role: str,
        active: bool = True,
    ) -> TenantUserAssignment:
        clean_tenant = (tenant_id or "").strip()
        clean_user = (user_id or "").strip()
        clean_role = (role or "").strip().lower()
        if not clean_tenant or not clean_user or not clean_role:
            raise ValueError("tenant_id, user_id, and role must be non-empty.")
        if clean_role not in {"user", "reviewer", "admin", "platform_admin"}:
            raise ValueError(f"Unsupported role '{clean_role}'.")

        assignment = TenantUserAssignment(
            tenant_id=clean_tenant,
            user_id=clean_user,
            role=clean_role,
            active=active,
        )
        bucket = self._ops_store.users_by_tenant.setdefault(clean_tenant, {})
        bucket[clean_user] = assignment

        self._repo.append_audit_log(
            tenant_id=clean_tenant,
            actor_id=actor_id,
            event_type="user.role_assigned",
            entity_type="tenant_user",
            entity_id=clean_user,
            details={
                "user_id": clean_user,
                "role": clean_role,
                "active": active,
            },
        )
        return assignment


class AdminOpsStreamlitLike(Protocol):
    @property
    def session_state(self) -> dict[str, Any]: ...

    def title(self, body: str) -> None: ...

    def caption(self, body: str) -> None: ...

    def subheader(self, body: str) -> None: ...

    def markdown(self, body: str) -> None: ...

    def divider(self) -> None: ...

    def info(self, body: str) -> None: ...

    def warning(self, body: str) -> None: ...

    def error(self, body: str) -> None: ...

    def success(self, body: str) -> None: ...

    def text_input(self, label: str, value: str = "", key: str | None = None) -> str: ...

    def selectbox(
        self,
        label: str,
        options: list[str],
        index: int = 0,
        key: str | None = None,
    ) -> str: ...

    def button(self, label: str, key: str | None = None, disabled: bool = False) -> bool: ...


def render_admin_ops_app(
    st: AdminOpsStreamlitLike,
    *,
    controller: AdminOpsController,
    actor_id: str = "admin-ops",
) -> None:
    """Render Admin Memory/Retention, Runtime Config, User Roles, and Delete-on-Request."""
    st.title("Admin Console — Memory, Retention, Config & Users")
    st.caption(
        "Execute delete-on-request with audit logging, tune retention/budgets, and manage roles."
    )

    default_tenant = os.getenv("DEFAULT_TENANT_ID", "tenant-default")
    tenant_id = (
        st.text_input("Tenant ID", value=default_tenant, key="ops_tenant_id").strip()
        or default_tenant
    )

    st.divider()
    st.subheader("Memory & Delete-on-Request")
    target_thread = st.text_input(
        "Thread ID to Delete (optional)", value="", key="ops_del_thread"
    ).strip()
    target_customer = st.text_input(
        "Customer ID to Delete (optional)", value="", key="ops_del_customer"
    ).strip()
    del_reason = st.text_input(
        "Deletion Reason", value="user_deletion_request", key="ops_del_reason"
    ).strip()

    if st.button("Execute Delete-on-Request", key="btn_delete_on_request"):
        try:
            report = controller.delete_on_request(
                tenant_id=tenant_id,
                actor_id=actor_id,
                thread_id=target_thread or None,
                customer_id=target_customer or None,
                reason=del_reason or "user_deletion_request",
            )
            st.success(
                f"Deleted {report.total_deleted} memory item(s) for tenant '{report.tenant_id}' "
                f"(audit #{report.audit_sequence_no})."
            )
        except ValueError as exc:
            st.error(str(exc))

    st.divider()
    st.subheader("Retention & Runtime Config")
    cfg = controller.ops_store.get_config(tenant_id)
    ret_days_raw = st.text_input(
        "Retention Days", value=str(cfg.retention_days), key="ops_retention_days"
    )
    llm_cap_raw = st.text_input(
        "LLM Timeout Cap (ms)", value=str(cfg.llm_timeout_ms), key="ops_llm_timeout_ms"
    )
    if st.button("Save Retention & Config", key="btn_save_config"):
        try:
            updated_cfg = controller.update_retention_and_config(
                tenant_id=tenant_id,
                actor_id=actor_id,
                retention_days=int(ret_days_raw),
                thread_ttl_s=cfg.thread_ttl_s,
                customer_ttl_s=cfg.customer_ttl_s,
                memory_max_tokens=cfg.memory_max_tokens,
                llm_timeout_ms=float(llm_cap_raw),
            )
            st.success(
                f"Updated config for '{updated_cfg.tenant_id}': "
                f"retention={updated_cfg.retention_days}d, llm_cap={updated_cfg.llm_timeout_ms}ms."
            )
        except ValueError as exc:
            st.error(str(exc))

    st.divider()
    st.subheader("Users & RBAC Roles")
    user_id_input = st.text_input("User Subject / ID", value="", key="ops_user_id").strip()
    role_choice = st.selectbox(
        "Role",
        options=["user", "reviewer", "admin", "platform_admin"],
        index=0,
        key="ops_user_role",
    )
    if st.button("Assign Role", key="btn_assign_role"):
        try:
            assigned = controller.assign_user_role(
                tenant_id=tenant_id,
                actor_id=actor_id,
                user_id=user_id_input,
                role=role_choice,
                active=True,
            )
            st.success(f"Assigned role '{assigned.role}' to '{assigned.user_id}'.")
        except ValueError as exc:
            st.error(str(exc))

    for u in controller.ops_store.list_users(tenant_id):
        st.markdown(f"* `{u.user_id}` — role `{u.role}` (active: `{u.active}`)")


def main() -> None:
    import streamlit as st  # type: ignore[import-not-found]
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from ticket_classifier.db.models import Base

    engine = create_engine(
        os.getenv("DATABASE_URL", "sqlite:///./ticket_classifier_dev.db"), future=True
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        repo = PersistenceRepository(session)
        ctrl = AdminOpsController(
            repo=repo,
            thread_store=ThreadMemoryStore(),
            customer_store=CustomerMemoryStore(),
            correction_store=CorrectionMemoryStore(),
        )
        render_admin_ops_app(st, controller=ctrl)  # type: ignore[arg-type]
        session.commit()


if __name__ == "__main__":
    main()
